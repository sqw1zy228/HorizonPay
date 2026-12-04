"""Поповнення та виведення. Гроші передаються в самій грі, банк веде заявки.

Поповнення: клієнт створює заявку, надсилає суму в грі на CASH_PAYEE, а скриншоти переказу — боту.
Адміністратор перевіряє та зараховує. Виведення: сума одразу списується з картки; адміністратор
надсилає її в грі на Roblox-акаунт клієнта й позначає виконаною або відхиляє (гроші повертаються).
"""
import json

from errors import BankError
from money import BANK_PARTY, check_key, eur

CASH_PAYEE = "sqw1zy_n7"        # на цей Roblox Username клієнти надсилають гроші
CASH_MIN = 100_000              # 1 000 €
CASH_DAY_MAX = 50_000_000       # 500 000 € за 24 години, окремо для поповнень і для виведень
CASH_HOURS = {"topup": 24, "withdraw": 48}  # скільки чекати за обіцянкою банку
OPEN_MAX = 3                    # незавершених заявок кожного виду одночасно
REQUESTS_PER_DAY = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS cash(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL, kind TEXT NOT NULL,
  amount INTEGER NOT NULL CHECK(amount>0), status TEXT NOT NULL DEFAULT 'pending', username TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, decided INTEGER, payment INTEGER,
  shots INTEGER NOT NULL DEFAULT 0, request_key TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS cash_request_key ON cash(tg_id, request_key);
CREATE INDEX IF NOT EXISTS cash_state_index ON cash(status, id);
"""


def row_id(value):
    return value if type(value) is int and 0 < value < 2**62 else 0


class Cash:
    """Домішка до Bank."""

    def cash_view(self, row):
        return {key: row[key] for key in ("id", "kind", "status", "amount", "username", "reason", "created",
                                          "decided", "payment", "shots")}

    def cash_left(self, tg_id, kind):
        used = self.one("SELECT coalesce(sum(amount),0) n FROM cash WHERE tg_id=? AND kind=? AND "
                        "status IN ('pending','done') AND created>?", tg_id, kind, self.now() - 86400)["n"]
        return max(0, CASH_DAY_MAX - used)

    def cash_state(self, tg_id):
        rows = self.q("SELECT * FROM cash WHERE tg_id=? ORDER BY status='pending' DESC, id DESC LIMIT 30", tg_id)
        return {"rules": {"payee": CASH_PAYEE, "min": CASH_MIN, "dayMax": CASH_DAY_MAX, "hours": CASH_HOURS,
                          "left": {kind: self.cash_left(tg_id, kind) for kind in CASH_HOURS}},
                "list": [self.cash_view(r) for r in rows]}

    def repeated_cash(self, tg_id, kind, key):
        """Повторний запит із тим самим ключем не створює другу заявку."""
        row = self.one("SELECT id, kind FROM cash WHERE tg_id=? AND request_key=?", tg_id, key)
        if row and row["kind"] != kind:
            raise BankError("request", "Некоректний запит.")
        return {"id": row["id"]} if row else None

    def check_cash(self, tg_id, kind, amount):
        if type(amount) is not int or amount < CASH_MIN or amount > 10**13 or amount % 100:
            raise BankError("amount", f"Мінімальна сума: {eur(CASH_MIN)}, без центів.")
        left = self.cash_left(tg_id, kind)
        if amount > left:
            raise BankError("limit", f"Денний ліміт {eur(CASH_DAY_MAX)}. Зараз доступно ще {eur(left)}.")
        count = lambda sql, *args: self.one("SELECT count(*) n FROM cash WHERE tg_id=? AND kind=? AND " + sql,
                                            tg_id, kind, *args)["n"]
        if count("status='pending'") >= OPEN_MAX:
            raise BankError("open", "У вас уже є кілька незавершених заявок. Дочекайтеся рішення.", 409)
        if count("created>?", self.now() - 86400) >= REQUESTS_PER_DAY:
            raise BankError("limit", "Забагато заявок. Спробуйте завтра.", 429)

    def new_cash(self, tg_id, kind, amount, key):
        acc = self.account(tg_id)
        number = self.db.execute(
            "INSERT INTO cash(tg_id,kind,amount,username,created,request_key) VALUES(?,?,?,?,?,?)",
            (tg_id, kind, amount, acc["roblox_username"], self.now(), key)).lastrowid
        self.notify(tg_id, kind + "_sent", cash=number, amount=amount)
        self.event(kind, tg_id, f"{'Поповнення' if kind == 'topup' else 'Виведення'} №{number}: {eur(amount)}, "
                                f"@{acc['roblox_username']}")
        return number

    def request_topup(self, tg_id, amount, key):
        check_key(key)
        with self.lock:
            same = self.repeated_cash(tg_id, "topup", key)
            if same:
                return same
            self.require_usable_card(tg_id)
            self.check_cash(tg_id, "topup", amount)
            with self.tx():
                return {"id": self.new_cash(tg_id, "topup", amount, key)}

    def request_withdraw(self, tg_id, amount, pin, key):
        check_key(key)
        with self.lock:
            self.settle()
            same = self.repeated_cash(tg_id, "withdraw", key)
            if same:
                return same
            self.require_usable_card(tg_id)
            self.check_cash(tg_id, "withdraw", amount)
            if self.card(tg_id)["balance"] < amount:
                raise BankError("funds", "Недостатньо коштів на картці.")
            self.verify_pin(tg_id, pin)  # поза транзакцією, щоб лічильник спроб зберігся
            with self.tx():
                self.debit(tg_id, amount)
                number = self.new_cash(tg_id, "withdraw", amount, key)
                username = self.account(tg_id)["roblox_username"]
                payment = self.db.execute(
                    "INSERT INTO payments(kind,sender,amount,note,sender_info,recipient_info,status,created) "
                    "VALUES('withdraw',?,?,?,?,?,'pending',?)",
                    (tg_id, amount, f"Заявка на виведення №{number}", json.dumps(self.party(tg_id), ensure_ascii=False),
                     json.dumps({"bank": True, "nickname": f"Roblox @{username}"}), self.now())).lastrowid
                self.q("UPDATE cash SET payment=? WHERE id=?", payment, number)
        return {"id": number}

    def cancel_topup(self, tg_id, number):
        with self.tx():
            row = self.one("SELECT * FROM cash WHERE id=? AND tg_id=? AND kind='topup'", row_id(number), tg_id)
            if not row:
                raise BankError("not_found", "Заявку не знайдено.", 404)
            if row["status"] != "pending":
                raise BankError("decided", "Заявку вже розглянуто.", 409)
            if row["shots"]:
                raise BankError("shots", "Скриншот уже отримано, заявку розглядає банк.", 409)
            self.q("UPDATE cash SET status='cancelled', decided=? WHERE id=?", self.now(), row["id"])

    # ---------- бот ----------
    def pending_topup(self, tg_id):
        """Заявка, до якої належить новий скриншот: спершу та, що ще без жодного."""
        row = self.one("SELECT * FROM cash WHERE tg_id=? AND kind='topup' AND status='pending' "
                       "ORDER BY shots>0, id DESC LIMIT 1", tg_id)
        return self.cash_view(row) if row else None

    def add_shot(self, number):
        """Перший скриншот ще й сповіщає клієнта в застосунку, щоб екран заявки оновився."""
        with self.tx():
            row = self.one("SELECT * FROM cash WHERE id=?", number)
            self.q("UPDATE cash SET shots=shots+1 WHERE id=?", number)
            if row and not row["shots"]:
                self.notify(row["tg_id"], "topup_shot", cash=number, amount=row["amount"])

    # ---------- адміністратор ----------
    def cash_totals(self, tg_id):
        total = lambda kind: self.one("SELECT coalesce(sum(amount),0) n FROM cash WHERE tg_id=? AND kind=? AND "
                                      "status='done'", tg_id, kind)["n"]
        return {"in": total("topup"), "out": total("withdraw")}

    def staff_cash(self):
        self.settle()
        wrap = lambda r: {**self.cash_view(r), "client": self.client(r["tg_id"])}
        return {"payee": CASH_PAYEE,
                "pending": [wrap(r) for r in self.q("SELECT * FROM cash WHERE status='pending' ORDER BY id")],
                "history": [wrap(r) for r in self.q("SELECT * FROM cash WHERE status<>'pending' "
                                                    "ORDER BY decided DESC, id DESC LIMIT 30")]}

    def staff_cash_decide(self, staff, number, approve, reason):
        if type(approve) is not bool:
            raise BankError("request", "Некоректний запит.")
        with self.tx():
            row = self.one("SELECT * FROM cash WHERE id=? AND status='pending'", row_id(number))
            if not row:
                raise BankError("decided", "Заявку вже розглянуто.", 409)
            tg_id, kind, amount, payment = row["tg_id"], row["kind"], row["amount"], row["payment"]
            why = "" if approve else reason
            if kind == "topup" and approve:
                self.credit(tg_id, amount)
                payment = self.db.execute(
                    "INSERT INTO payments(kind,recipient,amount,note,sender_info,recipient_info,status,created) "
                    "VALUES('topup',?,?,?,?,?,'done',?)",
                    (tg_id, amount, f"Заявка на поповнення №{row['id']}", json.dumps(BANK_PARTY),
                     json.dumps(self.party(tg_id), ensure_ascii=False), self.now())).lastrowid
                self.notify(tg_id, "topup_approved", cash=row["id"], amount=amount, payment=payment)
            elif kind == "topup":
                self.notify(tg_id, "topup_rejected", cash=row["id"], amount=amount, reason=why)
            elif approve:
                self.q("UPDATE payments SET status='done' WHERE id=?", payment)
                self.notify(tg_id, "withdraw_done", cash=row["id"], amount=amount, payment=payment,
                            username=row["username"])
            else:
                self.q("UPDATE payments SET status='cancelled' WHERE id=?", payment)
                self.credit(tg_id, amount)
                self.notify(tg_id, "withdraw_rejected", cash=row["id"], amount=amount, reason=why)
            self.q("UPDATE cash SET status=?, reason=?, decided=?, payment=? WHERE id=?",
                   "done" if approve else "rejected", why, self.now(), payment, row["id"])
            word = {("topup", True): "Зараховано поповнення", ("topup", False): "Відхилено поповнення",
                    ("withdraw", True): "Виконано виведення", ("withdraw", False): "Відхилено виведення"}[kind, approve]
            self.staff_log(staff, f"{word} №{row['id']}: {eur(amount)}, @{row['username']}")
