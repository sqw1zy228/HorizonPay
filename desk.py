"""Сповіщення, звернення в підтримку та заявки на переактивацію (сторона клієнта)."""
import json, sqlite3

from errors import BankError

TICKETS_PER_HOUR = 5
REPLIES_PER_HOUR = 20
REACTIVATIONS_PER_DAY = 3
CATEGORIES = ("Картка", "PIN-код і вхід", "Операції", "Кредити", "Біржа", "Roblox і Telegram", "Інше")

SCHEMA = """
CREATE TABLE IF NOT EXISTS notices(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL,
  created INTEGER NOT NULL, seen INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS notice_user ON notices(tg_id, id);
CREATE TABLE IF NOT EXISTS replies(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket INTEGER NOT NULL, staff INTEGER NOT NULL, text TEXT NOT NULL,
  created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reactivations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  reason TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL, decided INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS one_reactivation ON reactivations(tg_id) WHERE status='pending';
"""


def clean_text(value, low, high, code, message):
    value = value.strip() if isinstance(value, str) else ""
    if not low <= len(value) <= high:
        raise BankError(code, message)
    return value


class Desk:
    """Домішка до Bank."""

    # ---------- сповіщення ----------
    def notify(self, tg_id, kind, **data):
        self.q("INSERT INTO notices(tg_id,kind,data,created) VALUES(?,?,?,?)",
               tg_id, kind, json.dumps(data, ensure_ascii=False), self.now())

    def notices(self, tg_id):
        rows = self.q("SELECT * FROM notices WHERE tg_id=? ORDER BY id DESC LIMIT 60", tg_id)
        return {"list": [{"id": r["id"], "kind": r["kind"], "data": json.loads(r["data"]), "created": r["created"],
                          "seen": bool(r["seen"])} for r in rows],
                **self.notice_counts(tg_id)}

    def notice_counts(self, tg_id):
        row = self.one("SELECT coalesce(max(id),0) latest, coalesce(sum(seen=0),0) unread FROM notices WHERE tg_id=?", tg_id)
        return {"latest": row["latest"], "unread": row["unread"]}

    def read_notices(self, tg_id, upto):
        if type(upto) is not int or not 0 <= upto < 2**62:
            raise BankError("request", "Некоректний запит.")
        self.q("UPDATE notices SET seen=1 WHERE tg_id=? AND id<=?", tg_id, upto)

    def check_expiry(self, tg_id):
        """Один раз на кожен строк дії повідомляє, що картка стала неактивною."""
        with self.lock:
            card = self.card(tg_id)
            if card and self.expired(card) and card["expiry_noted"] != card["expires_at"]:
                with self.tx():
                    self.q("UPDATE cards SET expiry_noted=? WHERE tg_id=?", card["expires_at"], tg_id)
                    self.notify(tg_id, "card_expired")

    def poll(self, tg_id):
        """Легка перевірка, чи з'явилося щось нове."""
        self.settle()
        self.check_expiry(tg_id)
        return self.notice_counts(tg_id)

    # ---------- підтримка ----------
    def create_ticket(self, tg_id, category, title, body):
        if category not in CATEGORIES:
            raise BankError("category", "Оберіть категорію.")
        title = clean_text(title, 3, 80, "title", "Заголовок: від 3 до 80 символів.")
        body = clean_text(body, 10, 1000, "body", "Опис: від 10 до 1000 символів.")
        with self.lock:
            count = self.one("SELECT count(*) n FROM tickets WHERE tg_id=? AND created>?", tg_id, self.now() - 3600)["n"]
            if count >= TICKETS_PER_HOUR:
                raise BankError("limit", "Забагато звернень. Спробуйте пізніше.", 429)
            ticket = self.db.execute("INSERT INTO tickets(tg_id,category,title,body,created) VALUES(?,?,?,?,?)",
                                     (tg_id, category, title, body, self.now())).lastrowid
            self.event("ticket", tg_id, f"Звернення №{ticket} [{category}] {title}\n{body}")
            return ticket

    def ticket_view(self, row):
        replies = self.q("SELECT * FROM replies WHERE ticket=? ORDER BY id", row["id"])
        return {"id": row["id"], "category": row["category"], "title": row["title"], "body": row["body"],
                "status": row["status"], "created": row["created"],
                "replies": [{"staff": bool(r["staff"]), "text": r["text"], "created": r["created"]} for r in replies]}

    def my_tickets(self, tg_id):
        return [self.ticket_view(r) for r in self.q("SELECT * FROM tickets WHERE tg_id=? ORDER BY id DESC LIMIT 30", tg_id)]

    def reply_ticket(self, tg_id, ticket, text):
        text = clean_text(text, 1, 1000, "body", "Повідомлення: від 1 до 1000 символів.")
        with self.lock:
            row = self.one("SELECT * FROM tickets WHERE id=? AND tg_id=?", ticket if type(ticket) is int else 0, tg_id)
            if not row:
                raise BankError("not_found", "Звернення не знайдено.", 404)
            if row["status"] == "closed":
                raise BankError("closed", "Звернення вже закрите. Створіть нове.", 409)
            count = self.one("SELECT count(*) n FROM replies r JOIN tickets t ON t.id=r.ticket "
                             "WHERE t.tg_id=? AND r.staff=0 AND r.created>?", tg_id, self.now() - 3600)["n"]
            if count >= REPLIES_PER_HOUR:
                raise BankError("limit", "Забагато повідомлень. Спробуйте пізніше.", 429)
            self.q("INSERT INTO replies(ticket,staff,text,created) VALUES(?,0,?,?)", row["id"], text, self.now())

    # ---------- переактивація ----------
    def last_reactivation(self, tg_id, card):
        """Остання заявка, що стосується поточного (простроченого) строку дії."""
        row = self.one("SELECT * FROM reactivations WHERE tg_id=? AND (status='pending' OR created>=?) "
                       "ORDER BY id DESC LIMIT 1", tg_id, card["expires_at"])
        return {"status": row["status"], "reason": row["reason"], "created": row["created"]} if row else None

    def request_reactivation(self, tg_id):
        with self.lock:
            if not self.expired(self.card(tg_id)):
                raise BankError("active", "Ваша картка ще діє.", 409)
            count = self.one("SELECT count(*) n FROM reactivations WHERE tg_id=? AND created>?",
                             tg_id, self.now() - 86400)["n"]
            if self.one("SELECT 1 FROM reactivations WHERE tg_id=? AND status='pending'", tg_id):
                raise BankError("pending", "Заявку вже надіслано. Дочекайтеся рішення.", 409)
            if count >= REACTIVATIONS_PER_DAY:
                raise BankError("limit", "Забагато заявок. Спробуйте завтра.", 429)
            self.check_expiry(tg_id)
            with self.tx():
                try:
                    number = self.db.execute("INSERT INTO reactivations(tg_id,created) VALUES(?,?)",
                                             (tg_id, self.now())).lastrowid
                except sqlite3.IntegrityError:
                    raise BankError("pending", "Заявку вже надіслано. Дочекайтеся рішення.", 409) from None
                self.notify(tg_id, "react_sent")
                acc = self.account(tg_id)
                self.event("reactivation", tg_id, f"Заявка на переактивацію №{number}: @{acc['roblox_username']}")
