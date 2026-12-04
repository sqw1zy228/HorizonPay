"""Дії адміністратора. Викликаються лише після перевірки в gate.py."""
import json

from desk import clean_text
from errors import BankError
from money import BANK_PARTY, check_key, eur

GRANT_MAX = 1_000_000_000  # 10 000 000 € за одну видачу

SCHEMA = """
CREATE TABLE IF NOT EXISTS staff_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, staff INTEGER NOT NULL, text TEXT NOT NULL, created INTEGER NOT NULL);
"""


def number(value):
    """Ідентифікатор із запиту: лише звичайне ціле число."""
    return value if type(value) is int and 0 < value < 2**62 else 0


def optional(value):
    value = value.strip() if isinstance(value, str) else ""
    if len(value) > 200:
        raise BankError("reason", "Причина: до 200 символів.")
    return value


class Staff:
    """Домішка до Bank."""

    def staff_log(self, staff, text):
        self.q("INSERT INTO staff_log(staff,text,created) VALUES(?,?,?)", staff, text, self.now())

    def client(self, tg_id):
        """Усе про клієнта, крім PIN та CVV."""
        acc, card = self.account(tg_id), self.card(tg_id)
        loans = [self.loan_view(r) for r in self.q("SELECT * FROM loans WHERE tg_id=? ORDER BY id DESC", tg_id)]
        issued = [x for x in loans if x["status"] == "active"]
        return {"tgId": tg_id, "name": acc["nickname"], "tgName": acc["tg_name"], "tgUsername": acc["tg_username"],
                "robloxId": acc["roblox_id"], "username": acc["roblox_username"], "display": acc["roblox_display"],
                "registered": acc["created_at"], "card": card["number"], "balance": card["balance"],
                "expires": card["expires_at"], "expired": self.expired(card), "selfBlocked": bool(card["blocked"]),
                "bankBlocked": bool(card["admin_blocked"]), "blockReason": card["block_reason"],
                "cash": self.cash_totals(tg_id),
                "loans": {"taken": len(issued), "late": sum(x["overdue"] for x in issued),
                          "debt": sum(x["left"] for x in issued if x["closed"] is None)}}

    def staff_summary(self):
        self.settle()
        count = lambda sql: self.one(sql)[0]
        return {"tickets": count("SELECT count(*) FROM tickets WHERE status='new'"),
                "waiting": count("SELECT count(*) FROM tickets t WHERE status='accepted' AND "
                                 "(SELECT staff FROM replies WHERE ticket=t.id ORDER BY id DESC LIMIT 1)=0"),
                "loans": count("SELECT count(*) FROM loans WHERE status='pending'"),
                "reactivations": count("SELECT count(*) FROM reactivations WHERE status='pending'"),
                "cash": count("SELECT count(*) FROM cash WHERE status='pending'"),
                "clients": count("SELECT count(*) FROM accounts"),
                "log": [{"text": r["text"], "created": r["created"]}
                        for r in self.q("SELECT * FROM staff_log ORDER BY id DESC LIMIT 15")]}

    def staff_find(self, query):
        self.settle()
        query = query.strip() if isinstance(query, str) else ""
        digits = query.replace(" ", "")
        if digits.isdigit() and len(digits) == 16:
            rows = self.q("SELECT tg_id FROM cards WHERE number=?", digits)
        else:
            rows = self.q("SELECT tg_id FROM accounts WHERE lower(roblox_username)=?", query.lstrip("@").lower())
        if not rows:
            raise BankError("not_found", "Клієнта не знайдено.", 404)
        return [self.client(r["tg_id"]) for r in rows]

    def target(self, tg_id, roblox_id=None):
        acc = self.account(number(tg_id))
        if not acc or (roblox_id is not None and acc["roblox_id"] != roblox_id):
            raise BankError("not_found", "Клієнта не знайдено.", 404)
        return acc

    def staff_grant(self, staff, tg_id, roblox_id, amount, note, key):
        check_key(key)
        if type(amount) is not int or not 0 < amount <= GRANT_MAX:
            raise BankError("amount", f"Сума: від 0,01 € до {eur(GRANT_MAX)}.")
        note = note.strip() if isinstance(note, str) else ""
        if len(note) > 100:
            raise BankError("note", "Коментар: до 100 символів.")
        with self.lock:
            same = self.one("SELECT id FROM payments WHERE kind='grant' AND request_key=?", key)
            if same:  # повторний запит не видає гроші вдруге
                return {"id": same["id"], "client": self.client(tg_id)}
            acc = self.target(tg_id, roblox_id or "")
            with self.tx():
                self.credit(tg_id, amount)
                payment = self.db.execute(
                    "INSERT INTO payments(kind,recipient,amount,note,sender_info,recipient_info,status,created,request_key) "
                    "VALUES('grant',?,?,?,?,?,'done',?,?)",
                    (tg_id, amount, note, json.dumps(BANK_PARTY), json.dumps(self.party(tg_id), ensure_ascii=False),
                     self.now(), key)).lastrowid
                self.notify(tg_id, "grant", amount=amount, note=note, payment=payment)
                self.staff_log(staff, f"Видано {eur(amount)} → @{acc['roblox_username']}" + (f" ({note})" if note else ""))
        return {"id": payment, "client": self.client(tg_id)}

    def staff_block(self, staff, tg_id, blocked, reason):
        if type(blocked) is not bool:
            raise BankError("request", "Некоректний запит.")
        reason = optional(reason)
        with self.lock:
            acc = self.target(tg_id)
            card = self.card(tg_id)
            with self.tx():
                if blocked:
                    if card["admin_blocked"]:
                        raise BankError("same", "Картку вже заблоковано банком.", 409)
                    self.q("UPDATE cards SET admin_blocked=1, block_reason=? WHERE tg_id=?", reason, tg_id)
                    self.notify(tg_id, "card_blocked", reason=reason)
                else:
                    if not card["admin_blocked"] and not card["blocked"]:
                        raise BankError("same", "Картка не заблокована.", 409)
                    self.q("UPDATE cards SET admin_blocked=0, blocked=0, block_reason='' WHERE tg_id=?", tg_id)
                    self.notify(tg_id, "card_unblocked")
                self.staff_log(staff, ("Заблоковано" if blocked else "Розблоковано") +
                               f" картку @{acc['roblox_username']}" + (f" ({reason})" if blocked and reason else ""))
        return {"client": self.client(tg_id)}

    # ---------- підтримка ----------
    def staff_tickets(self, status):
        if status not in ("new", "accepted", "closed"):
            raise BankError("request", "Некоректний запит.")
        rows = self.q("SELECT * FROM tickets WHERE status=? ORDER BY id " + ("DESC" if status == "closed" else "ASC") +
                      " LIMIT 100", status)
        out = []
        for row in rows:
            acc = self.account(row["tg_id"])
            view = self.ticket_view(row)
            view.update(username=acc["roblox_username"], name=self.shown_name(acc),
                        waiting=bool(view["replies"]) and not view["replies"][-1]["staff"])
            out.append(view)
        return out

    def ticket_row(self, ticket):
        row = self.one("SELECT * FROM tickets WHERE id=?", number(ticket))
        if not row:
            raise BankError("not_found", "Звернення не знайдено.", 404)
        return row

    def staff_ticket(self, ticket):
        row = self.ticket_row(ticket)
        return {"ticket": self.ticket_view(row), "client": self.client(row["tg_id"])}

    def staff_ticket_action(self, staff, ticket, action, text=None):
        """accept - прийняти, reply - відповісти (нове звернення приймається саме), close - закрити."""
        if action == "reply":
            text = clean_text(text, 1, 1000, "body", "Повідомлення: від 1 до 1000 символів.")
        with self.tx():
            row = self.ticket_row(ticket)
            tid, tg_id = row["id"], row["tg_id"]
            if row["status"] == "closed":
                raise BankError("closed", "Звернення вже закрите.", 409)
            if action == "accept" and row["status"] != "new":
                raise BankError("same", "Звернення вже прийняте.", 409)
            if action in ("accept", "reply") and row["status"] == "new":
                self.q("UPDATE tickets SET status='accepted' WHERE id=?", tid)
                if action == "accept":
                    self.notify(tg_id, "ticket_accepted", ticket=tid, title=row["title"])
            if action == "reply":
                self.q("INSERT INTO replies(ticket,staff,text,created) VALUES(?,1,?,?)", tid, text, self.now())
                self.notify(tg_id, "ticket_reply", ticket=tid, title=row["title"], text=text)
            if action == "close":
                self.q("UPDATE tickets SET status='closed' WHERE id=?", tid)
                self.notify(tg_id, "ticket_closed", ticket=tid, title=row["title"])
            word = {"accept": "Прийнято", "reply": "Відповідь на", "close": "Закрито"}[action]
            self.staff_log(staff, f"{word} звернення №{tid}")
        return self.staff_ticket(tid)

    # ---------- кредити ----------
    def staff_loans(self):
        self.settle()
        wrap = lambda row: {**self.loan_view(row), "reason": row["reason"], "client": self.client(row["tg_id"])}
        return {"pending": [wrap(r) for r in self.q("SELECT * FROM loans WHERE status='pending' ORDER BY id")],
                "history": [wrap(r) for r in self.q("SELECT * FROM loans WHERE status IN ('active','rejected') "
                                                    "ORDER BY id DESC LIMIT 30")]}

    def staff_loan(self, staff, loan_id, approve, reason):
        if type(approve) is not bool:
            raise BankError("request", "Некоректний запит.")
        reason = optional(reason)
        with self.lock:
            self.decide_loan(number(loan_id), approve, reason)
            row = self.one("SELECT * FROM loans WHERE id=?", loan_id)
            acc = self.account(row["tg_id"])
            self.staff_log(staff, ("Схвалено" if approve else "Відхилено") +
                           f" кредит №{loan_id} на {eur(row['amount'])}, @{acc['roblox_username']}")

    # ---------- переактивація ----------
    def staff_reactivations(self):
        wrap = lambda r: {"id": r["id"], "status": r["status"], "reason": r["reason"], "created": r["created"],
                          "decided": r["decided"], "client": self.client(r["tg_id"])}
        return {"pending": [wrap(r) for r in self.q("SELECT * FROM reactivations WHERE status='pending' ORDER BY id")],
                "history": [wrap(r) for r in self.q("SELECT * FROM reactivations WHERE status<>'pending' "
                                                    "ORDER BY decided DESC, id DESC LIMIT 20")]}

    def staff_reactivation(self, staff, request, approve, reason):
        if type(approve) is not bool:
            raise BankError("request", "Некоректний запит.")
        reason = optional(reason)
        with self.tx():
            row = self.one("SELECT * FROM reactivations WHERE id=? AND status='pending'", number(request))
            if not row:
                raise BankError("decided", "Заявку вже розглянуто.", 409)
            tg_id = row["tg_id"]
            if approve:
                until = self.renew_card(tg_id)
                self.notify(tg_id, "react_approved", until=until)
            else:
                self.notify(tg_id, "react_rejected", reason=reason)
            self.q("UPDATE reactivations SET status=?, reason=?, decided=? WHERE id=?",
                   "approved" if approve else "rejected", "" if approve else reason, self.now(), row["id"])
            acc = self.account(tg_id)
            self.staff_log(staff, ("Переактивовано картку" if approve else "Відмовлено в переактивації картки") +
                           f" @{acc['roblox_username']}")

    # ---------- усі дії панелі ----------
    def staff_action(self, staff, action, body):
        get = body.get
        if action == "summary":
            return self.staff_summary()
        if action == "find":
            return {"clients": self.staff_find(get("query"))}
        if action == "grant":
            return self.staff_grant(staff, get("tgId"), get("robloxId"), get("amount"), get("note"), get("key"))
        if action == "block":
            return self.staff_block(staff, get("tgId"), get("blocked"), get("reason"))
        if action == "tickets":
            return {"tickets": self.staff_tickets(get("status"))}
        if action == "ticket":
            return self.staff_ticket(get("id"))
        if action in ("ticket_accept", "ticket_reply", "ticket_close"):
            return self.staff_ticket_action(staff, get("id"), action[7:], get("text"))
        if action == "loans":
            return self.staff_loans()
        if action == "loan":
            self.staff_loan(staff, get("id"), get("approve"), get("reason"))
            return self.staff_loans()
        if action == "cash":
            return self.staff_cash()
        if action == "cash_decide":
            self.staff_cash_decide(staff, get("id"), get("approve"), optional(get("reason")))
            return self.staff_cash()
        if action == "reactivations":
            return self.staff_reactivations()
        if action == "reactivation":
            self.staff_reactivation(staff, get("id"), get("approve"), get("reason"))
            return self.staff_reactivations()
        raise BankError("not_found", "Не знайдено.", 404)
