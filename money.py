"""Перекази та кредити. Валюта — євро, усі суми зберігаються в цілих центах."""
import json, sqlite3
from datetime import datetime, timezone

from errors import BankError

UNDO_SECONDS = 5
UNDO_GRACE = 3          # запас на затримку мережі
MIN_TRANSFER = 100      # 1 €
MIN_PAYMENT = 1_000     # 10 €
LOAN_MIN = 100_000      # 1 000 €
LOAN_MAX = 10_000_000   # 100 000 €
# (верхня межа суми, доступні строки в днях)
LOAN_TIERS = ((500_000, (7, 14)), (2_000_000, (7, 14, 30)),
              (5_000_000, (14, 30, 45)), (LOAN_MAX, (30, 45, 60)))
LOAN_RATES = {7: 3, 14: 5, 30: 8, 45: 10, 60: 12}  # % від суми за весь строк
BANK_PARTY = {"bank": True, "nickname": "Horizon Pay"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, sender INTEGER, recipient INTEGER,
  amount INTEGER NOT NULL CHECK(amount>0), note TEXT DEFAULT '', sender_info TEXT, recipient_info TEXT,
  status TEXT NOT NULL, created INTEGER NOT NULL, execute_at REAL, request_key TEXT, loan_id INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS payment_key ON payments(sender, request_key);
CREATE TABLE IF NOT EXISTS loans(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL, amount INTEGER NOT NULL, interest INTEGER NOT NULL,
  rate INTEGER NOT NULL, days INTEGER NOT NULL, paid INTEGER NOT NULL DEFAULT 0, issued_at INTEGER NOT NULL,
  due_at INTEGER NOT NULL, closed_at INTEGER, details TEXT, overdue_noted INTEGER DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active');
CREATE UNIQUE INDEX IF NOT EXISTS one_active_loan ON loans(tg_id) WHERE closed_at IS NULL;
CREATE TABLE IF NOT EXISTS loan_intro(tg_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, tg_id INTEGER, text TEXT, created INTEGER, sent_at INTEGER);
"""


def eur(cents):
    return f"{cents / 100:,.2f}".replace(",", " ") + " €"


def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m.%Y")


def check_amount(value, minimum):
    if type(value) is not int or value < minimum or value > 10**13:
        raise BankError("amount", f"Мінімальна сума: {eur(minimum)}.")


def check_key(key):
    if not isinstance(key, str) or not 8 <= len(key) <= 64:
        raise BankError("request", "Некоректний запит.")


def loan_terms(amount):
    for limit, days in LOAN_TIERS:
        if amount <= limit:
            return days
    return ()


class Money:
    """Домішка до Bank: потребує self.lock, self.q, self.one, self.tx, self.now, self.clock."""

    def event(self, kind, tg_id, text):
        """Черга повідомлень адміністратору. Бот надсилатиме їх після підключення."""
        self.q("INSERT INTO events(kind,tg_id,text,created) VALUES(?,?,?,?)", kind, tg_id, text, self.now())

    def party(self, tg_id):
        acc, card = self.account(tg_id), self.card(tg_id)
        return {"nickname": self.shown_name(acc), "username": acc["roblox_username"], "display": acc["roblox_display"],
                "robloxId": acc["roblox_id"], "card": f"{card['number'][:4]} •••• •••• {card['number'][-4:]}"}

    def credit(self, tg_id, amount):
        self.q("UPDATE cards SET balance=balance+? WHERE tg_id=?", amount, tg_id)

    def debit(self, tg_id, amount):
        with self.lock:
            changed = self.db.execute("UPDATE cards SET balance=balance-? WHERE tg_id=? AND balance>=?",
                                      (amount, tg_id, amount)).rowcount
        if not changed:
            raise BankError("funds", "Недостатньо коштів на картці.")

    def settle(self):
        """Зараховує перекази, час скасування яких минув, і фіксує прострочені кредити."""
        with self.tx():
            for p in self.q("SELECT * FROM payments WHERE status='pending' AND execute_at<=?", self.clock()):
                if self.card(p["recipient"]):
                    self.credit(p["recipient"], p["amount"])
                    self.q("UPDATE payments SET status='done' WHERE id=?", p["id"])
                    sender = json.loads(p["sender_info"])
                    self.notify(p["recipient"], "transfer_in", amount=p["amount"], payment=p["id"],
                                name=sender["nickname"], username=sender.get("username", ""))
                else:
                    self.credit(p["sender"], p["amount"])
                    self.q("UPDATE payments SET status='cancelled' WHERE id=?", p["id"])
            for loan in self.q("SELECT * FROM loans WHERE status='active' AND closed_at IS NULL AND overdue_noted=0 AND due_at<?", self.now()):
                acc = self.account(loan["tg_id"])
                self.event("loan_overdue", loan["tg_id"],
                           f"Кредит №{loan['id']} прострочено. {self.shown_name(acc)} (@{acc['roblox_username']}), "
                           f"борг {eur(loan['amount'] + loan['interest'] - loan['paid'])}, строк був до {stamp(loan['due_at'])}.")
                self.q("UPDATE loans SET overdue_noted=1 WHERE id=?", loan["id"])
                self.notify(loan["tg_id"], "loan_overdue", loan=loan["id"],
                            left=loan["amount"] + loan["interest"] - loan["paid"])

    # ---------- перекази ----------
    def find_recipient(self, tg_id, query):
        query = query.strip() if isinstance(query, str) else ""
        digits = query.replace(" ", "")
        if digits.isdigit() and len(digits) == 16:
            rows = self.q("SELECT tg_id FROM cards WHERE number=?", digits)
        else:
            rows = self.q("SELECT tg_id FROM accounts WHERE lower(roblox_username)=?", query.lstrip("@").lower())
        if len(rows) != 1:
            if rows:
                raise BankError("recipient", "Знайдено кілька акаунтів. Введіть номер картки.", 404)
            raise BankError("recipient", "Такої картки немає." if digits.isdigit() else
                            "Користувача з таким юзернеймом у банку немає.", 404)
        target = rows[0]["tg_id"]
        if target == tg_id:
            raise BankError("self", "Не можна переказати гроші самому собі.")
        card = self.card(target)
        if self.expired(card) or card["blocked"] or card["admin_blocked"]:
            raise BankError("recipient_expired", "Картка отримувача зараз неактивна.")
        return target

    def recipient_view(self, tg_id, query):
        target = self.find_recipient(tg_id, query)
        return {**self.party(target), "avatar": self.account(target)["roblox_avatar"]}

    def transfer(self, tg_id, query, roblox_id, amount, note, key):
        check_key(key)
        check_amount(amount, MIN_TRANSFER)
        note = note.strip() if isinstance(note, str) else ""
        if len(note) > 100:
            raise BankError("note", "Коментар: до 100 символів.")
        with self.lock:
            self.settle()
            same = self.one("SELECT id,status FROM payments WHERE sender=? AND request_key=?", tg_id, key)
            if same:  # повторний запит не списує гроші вдруге
                return {"id": same["id"], "undoSeconds": UNDO_SECONDS if same["status"] == "pending" else 0}
            self.require_usable_card(tg_id)
            target = self.find_recipient(tg_id, query)
            if self.account(target)["roblox_id"] != roblox_id:
                raise BankError("recipient_changed", "Дані отримувача змінилися. Знайдіть його ще раз.")
            with self.tx():
                self.debit(tg_id, amount)
                payment = self.db.execute(
                    "INSERT INTO payments(kind,sender,recipient,amount,note,sender_info,recipient_info,status,created,"
                    "execute_at,request_key) VALUES('transfer',?,?,?,?,?,?,'pending',?,?,?)",
                    (tg_id, target, amount, note, json.dumps(self.party(tg_id), ensure_ascii=False),
                     json.dumps(self.party(target), ensure_ascii=False), self.now(),
                     self.clock() + UNDO_SECONDS + UNDO_GRACE, key)).lastrowid
        return {"id": payment, "undoSeconds": UNDO_SECONDS}

    def cancel_transfer(self, tg_id, payment_id):
        with self.lock:
            self.settle()
            row = self.one("SELECT * FROM payments WHERE id=? AND sender=? AND kind='transfer'",
                           payment_id if type(payment_id) is int else 0, tg_id)
            if not row or row["status"] != "pending":
                raise BankError("late", "Скасувати цей переказ уже не можна.", 409)
            with self.tx():
                self.q("UPDATE payments SET status='cancelled' WHERE id=?", row["id"])
                self.credit(tg_id, row["amount"])

    def operations(self, tg_id):
        rows = self.q("SELECT * FROM payments WHERE sender=? OR (recipient=? AND status='done') "
                      "ORDER BY id DESC LIMIT 100", tg_id, tg_id)
        return [{"id": r["id"], "kind": r["kind"], "amount": -r["amount"] if r["sender"] == tg_id else r["amount"],
                 "status": r["status"], "note": r["note"], "loan": r["loan_id"], "created": r["created"],
                 "from": json.loads(r["sender_info"]), "to": json.loads(r["recipient_info"])} for r in rows]

    # ---------- кредити ----------
    def active_loan(self, tg_id):
        return self.one("SELECT * FROM loans WHERE tg_id=? AND closed_at IS NULL", tg_id)

    def loan_view(self, row):
        total = row["amount"] + row["interest"]
        issued = row["status"] == "active"
        return {"id": row["id"], "status": row["status"], "amount": row["amount"], "interest": row["interest"],
                "rate": row["rate"], "days": row["days"], "total": total, "paid": row["paid"],
                "left": total - row["paid"], "issued": row["issued_at"], "due": row["due_at"],
                "closed": row["closed_at"], "reason": row["reason"], "overdue": issued and (row["closed_at"] or self.now()) > row["due_at"],
                "details": json.loads(row["details"])}

    def loans(self, tg_id):
        return {"introSeen": bool(self.one("SELECT 1 FROM loan_intro WHERE tg_id=?", tg_id)),
                "list": [self.loan_view(r) for r in self.q("SELECT * FROM loans WHERE tg_id=? ORDER BY id DESC", tg_id)],
                "rules": {"min": LOAN_MIN, "max": LOAN_MAX, "minPayment": MIN_PAYMENT, "rates": LOAN_RATES,
                          "tiers": [{"upTo": limit, "days": list(days)} for limit, days in LOAN_TIERS]}}

    def see_loan_intro(self, tg_id):
        self.q("INSERT OR IGNORE INTO loan_intro VALUES(?)", tg_id)

    def take_loan(self, tg_id, data):
        amount, days = data.get("amount"), data.get("days")
        if type(amount) is not int or not LOAN_MIN <= amount <= LOAN_MAX or amount % 100:
            raise BankError("amount", f"Сума кредиту: від {eur(LOAN_MIN)} до {eur(LOAN_MAX)}, без центів.")
        if type(days) is not int or days not in loan_terms(amount):
            raise BankError("days", "Цей строк недоступний для обраної суми.")
        details = {}
        for field, low, high, label in (("name", 3, 60, "ім'я та прізвище персонажа"), ("job", 2, 60, "місце роботи"),
                                        ("purpose", 3, 200, "мету кредиту")):
            value = data.get(field).strip() if isinstance(data.get(field), str) else ""
            if not low <= len(value) <= high:
                raise BankError("details", f"Вкажіть {label} ({low}–{high} символів).")
            details[field] = value
        income = data.get("income")
        if type(income) is not int or not 0 <= income <= 10**11:
            raise BankError("details", "Вкажіть щомісячний дохід.")
        details["income"] = income
        if data.get("accept") is not True:
            raise BankError("accept", "Потрібно прийняти умови кредитування.")
        with self.lock:
            self.settle()
            self.require_usable_card(tg_id)
            current = self.active_loan(tg_id)
            if current:
                raise BankError("active_loan", "Ваша попередня заявка ще на розгляді." if current["status"] == "pending"
                                else "У вас уже є активний кредит.", 409)
            self.verify_pin(tg_id, data.get("pin"))  # поза транзакцією, щоб лічильник спроб зберігся
            rate = LOAN_RATES[days]
            interest, now = amount * rate // 100, self.now()
            with self.tx():
                try:
                    loan = self.db.execute(
                        "INSERT INTO loans(tg_id,amount,interest,rate,days,issued_at,due_at,details,status) "
                        "VALUES(?,?,?,?,?,?,0,?,'pending')",
                        (tg_id, amount, interest, rate, days, now, json.dumps(details, ensure_ascii=False))).lastrowid
                except sqlite3.IntegrityError:
                    raise BankError("active_loan", "У вас уже є заявка або активний кредит.", 409) from None
                me = self.party(tg_id)
                self.event("loan_requested", tg_id,
                           f"Заявка на кредит №{loan}: {eur(amount)} на {days} дн. під {rate}%. "
                           f"До повернення {eur(amount + interest)}.\n"
                           f"Клієнт: {me['nickname']} (@{me['username']}, Roblox ID {me['robloxId']}).\n"
                           f"Персонаж: {details['name']}. Робота: {details['job']}. Дохід: {eur(income)}.\n"
                           f"Мета: {details['purpose']}")
        return {"id": loan}

    def decide_loan(self, loan_id, approve, reason=""):
        """Викликати лише з боку адміністратора. Строк кредиту відлічується від моменту схвалення."""
        with self.tx():
            loan = self.one("SELECT * FROM loans WHERE id=? AND status='pending'", loan_id)
            if not loan:
                raise BankError("decided", "Такої заявки на розгляді немає.", 409)
            now, tg_id = self.now(), loan["tg_id"]
            if not approve:
                self.q("UPDATE loans SET status='rejected', closed_at=?, reason=? WHERE id=?", now, reason, loan_id)
                self.notify(tg_id, "loan_rejected", loan=loan_id, reason=reason)
                return
            card = self.card(tg_id)
            if self.expired(card) or card["blocked"] or card["admin_blocked"]:
                raise BankError("expired", "Картка клієнта неактивна або заблокована.", 409)
            self.q("UPDATE loans SET status='active', issued_at=?, due_at=? WHERE id=?",
                   now, now + loan["days"] * 86400, loan_id)
            self.credit(tg_id, loan["amount"])
            self.q("INSERT INTO payments(kind,recipient,amount,note,sender_info,recipient_info,status,created,loan_id) "
                   "VALUES('loan_issue',?,?,?,?,?,'done',?,?)", tg_id, loan["amount"], f"Кредит №{loan_id}",
                   json.dumps(BANK_PARTY), json.dumps(self.party(tg_id), ensure_ascii=False), now, loan_id)
            self.notify(tg_id, "loan_approved", loan=loan_id, amount=loan["amount"], due=now + loan["days"] * 86400)

    def cancel_application(self, tg_id):
        with self.tx():
            loan = self.active_loan(tg_id)
            if not loan or loan["status"] != "pending":
                raise BankError("decided", "Заявку вже розглянуто.", 409)
            self.q("UPDATE loans SET status='cancelled', closed_at=? WHERE id=?", self.now(), loan["id"])

    def pay_loan(self, tg_id, amount, key):
        check_key(key)
        with self.lock:
            self.settle()
            if self.one("SELECT 1 FROM payments WHERE sender=? AND request_key=?", tg_id, key):
                return
            loan = self.active_loan(tg_id)
            if not loan or loan["status"] != "active":
                raise BankError("no_loan", "Активного кредиту немає.", 409)
            left = loan["amount"] + loan["interest"] - loan["paid"]
            check_amount(amount, min(MIN_PAYMENT, left))
            if amount > left:
                raise BankError("amount", f"Залишок боргу: {eur(left)}.")
            with self.tx():
                self.debit(tg_id, amount)
                self.q("INSERT INTO payments(kind,sender,amount,note,sender_info,recipient_info,status,created,request_key,loan_id) "
                       "VALUES('loan_payment',?,?,?,?,?,'done',?,?,?)", tg_id, amount, f"Погашення кредиту №{loan['id']}",
                       json.dumps(self.party(tg_id), ensure_ascii=False), json.dumps(BANK_PARTY), self.now(), key, loan["id"])
                self.q("UPDATE loans SET paid=paid+?, closed_at=? WHERE id=?",
                       amount, self.now() if amount == left else None, loan["id"])
                if amount == left:
                    self.event("loan_closed", tg_id, f"Кредит №{loan['id']} закрито повністю.")
                    self.notify(tg_id, "loan_closed", loan=loan["id"])
