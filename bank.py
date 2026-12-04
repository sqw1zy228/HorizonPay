"""База даних і правила банку: акаунти, PIN, картки."""
import calendar, hashlib, hmac, json, re, secrets, sqlite3, threading, time
from contextlib import contextmanager
from datetime import datetime, timezone

import cash, desk, gate, market, money, settings, staff
from errors import BankError

CARD_PREFIX = "0380"
CARD_MONTHS = 3
SESSION_TTL = 15 * 60
PENDING_TTL = 60 * 60
RESET_TTL = 10 * 60
MAX_FAILS = 5
# «Як до вас звертатися?»: 2-30 символів, хоча б одна літера чи цифра
NAME_RE = re.compile(r"(?=.*[^\W_])[\w .'’ʼ-]{2,30}")
NEW_CARD_COLUMNS = (("admin_blocked", "INTEGER NOT NULL DEFAULT 0"), ("block_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("expiry_noted", "INTEGER NOT NULL DEFAULT 0"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  tg_id INTEGER PRIMARY KEY, tg_name TEXT, tg_username TEXT,
  roblox_id TEXT UNIQUE NOT NULL, roblox_username TEXT, roblox_display TEXT, roblox_avatar TEXT,
  nickname TEXT NOT NULL, nick_key TEXT UNIQUE NOT NULL,
  pin_hash TEXT NOT NULL, pin_fails INTEGER DEFAULT 0, created_at INTEGER);
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL, category TEXT, title TEXT, body TEXT,
  created INTEGER, status TEXT DEFAULT 'new');
CREATE TABLE IF NOT EXISTS cards(
  tg_id INTEGER PRIMARY KEY REFERENCES accounts(tg_id) ON DELETE CASCADE,
  number TEXT UNIQUE NOT NULL, cvv TEXT NOT NULL, expires_at INTEGER NOT NULL,
  balance INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS pending(
  state TEXT PRIMARY KEY, tg_id INTEGER, tg_label TEXT, verifier TEXT, created INTEGER,
  profile TEXT, confirm_token TEXT, confirmed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, tg_id INTEGER, expires INTEGER);
CREATE TABLE IF NOT EXISTS relay(msg_id INTEGER, chat_id INTEGER, user_id INTEGER,
  PRIMARY KEY(chat_id, msg_id));
"""


def hash_secret(value):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(value.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ":" + digest.hex()


def check_secret(value, stored):
    salt, digest = stored.split(":")
    got = hashlib.scrypt(value.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(got.hex(), digest)


def add_months(ts, months):
    d = datetime.fromtimestamp(ts, timezone.utc)
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return int(d.replace(year=year, month=month, day=day).timestamp())


def luhn_digit(body):
    total = 0
    for i, ch in enumerate(reversed(body)):
        n = int(ch) * (2 if i % 2 == 0 else 1)
        total += n - 9 if n > 9 else n
    return str((10 - total % 10) % 10)


def new_card_number():
    body = CARD_PREFIX + "".join(secrets.choice("0123456789") for _ in range(11))
    return body + luhn_digit(body)


def new_cvv():
    return f"{secrets.randbelow(1000):03d}"


class Bank(money.Money, market.Market, settings.Settings, desk.Desk, staff.Staff, cash.Cash):
    def __init__(self, path, clock=time.time):
        self.clock = clock
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA + money.SCHEMA + market.SCHEMA + settings.SCHEMA + desk.SCHEMA +
                              staff.SCHEMA + gate.SCHEMA + cash.SCHEMA)
        self.upgrade()
        self.renumber_old_cards()
        self.list_assets()

    @contextmanager
    def tx(self):
        """Атомарна зміна: або виконується все, або нічого."""
        with self.lock:
            if self.db.in_transaction:  # вкладений виклик входить у вже відкриту транзакцію
                yield
                return
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def upgrade(self):
        """Додає нові колонки в базу, створену попередньою версією."""
        wanted = {"loans": (("status", "TEXT NOT NULL DEFAULT 'active'"), ("reason", "TEXT NOT NULL DEFAULT ''")),
                  "cards": settings.CARD_COLUMNS + NEW_CARD_COLUMNS}
        for table, columns in wanted.items():
            have = [c["name"] for c in self.q(f"PRAGMA table_info({table})")]
            for name, kind in columns:
                if name not in have:
                    self.q(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    @staticmethod
    def hash_pin(pin):
        return hash_secret(pin)

    def renumber_old_cards(self):
        """Картки, випущені зі старим початком номера, отримують новий."""
        for row in self.q("SELECT tg_id FROM cards WHERE substr(number,1,4)<>?", CARD_PREFIX):
            self.q("UPDATE cards SET number=? WHERE tg_id=?", self.free_number(), row["tg_id"])

    def free_number(self):
        while True:
            number = new_card_number()
            if not self.one("SELECT 1 FROM cards WHERE number=?", number):
                return number

    def now(self):
        return int(self.clock())

    def q(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql, *args):
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def account(self, tg_id):
        return self.one("SELECT * FROM accounts WHERE tg_id=?", tg_id)

    def card(self, tg_id):
        return self.one("SELECT * FROM cards WHERE tg_id=?", tg_id)

    # ---------- прив'язка Roblox ----------
    def start_link(self, tg_id, tg_label):
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        with self.lock:
            self.q("DELETE FROM pending WHERE tg_id=? OR created<?", tg_id, self.now() - PENDING_TTL)
            self.q("INSERT INTO pending(state,tg_id,tg_label,verifier,created) VALUES(?,?,?,?,?)",
                   state, tg_id, tg_label, verifier, self.now())
        return state, verifier

    def pending(self, state):
        return self.one("SELECT * FROM pending WHERE state=? AND created>=?", state, self.now() - PENDING_TTL)

    def save_profile(self, state, profile):
        token = secrets.token_urlsafe(24)
        self.q("UPDATE pending SET profile=?, confirm_token=?, confirmed=0 WHERE state=?",
               json.dumps(profile, ensure_ascii=False), token, state)
        return token

    def confirm_link(self, state, token):
        row = self.pending(state)
        if not row or not row["confirm_token"] or not hmac.compare_digest(row["confirm_token"].encode(), token.encode()):
            raise BankError("link", "Посилання застаріло. Почніть вхід у застосунку ще раз.")
        self.q("UPDATE pending SET confirmed=1, created=? WHERE state=?", self.now(), state)

    def linked_profile(self, tg_id):
        row = self.one("SELECT profile FROM pending WHERE tg_id=? AND confirmed=1 AND created>=?",
                       tg_id, self.now() - PENDING_TTL)
        return json.loads(row["profile"]) if row else None

    # ---------- реєстрація та вхід ----------
    @staticmethod
    def check_pin_format(pin):
        if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{4}", pin):
            raise BankError("pin_format", "PIN-код має складатися з 4 цифр.")

    @staticmethod
    def clean_name(name):
        """Порожнє значення дозволене: тоді показуємо нікнейм Roblox."""
        if isinstance(name, str):
            name = " ".join(name.split())
            if not name or NAME_RE.fullmatch(name):
                return name
        raise BankError("nickname", "Ім'я: 2–30 символів, літери, цифри, пробіл, дефіс або апостроф.")

    @staticmethod
    def shown_name(acc):
        return acc["nickname"] or acc["roblox_display"]

    def register(self, user, nickname, pin):
        tg_id = user["id"]
        with self.lock:
            if self.account(tg_id):
                raise BankError("exists", "Ви вже зареєстровані.")
            profile = self.linked_profile(tg_id)
            if not profile:
                raise BankError("no_roblox", "Спочатку увійдіть через Roblox.")
            nickname = self.clean_name(nickname)
            self.check_pin_format(pin)
            if self.one("SELECT 1 FROM accounts WHERE roblox_id=?", profile["id"]):
                raise BankError("roblox_taken", "Цей Roblox-акаунт уже має рахунок у банку.")
            with self.tx():
                self.db.execute(
                    "INSERT INTO accounts(tg_id,tg_name,tg_username,roblox_id,roblox_username,roblox_display,"
                    "roblox_avatar,nickname,nick_key,pin_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (tg_id, user.get("first_name", ""), user.get("username", ""), profile["id"],
                     profile["username"], profile["display"], profile["avatar"], nickname, f"#{tg_id}",
                     hash_secret(pin), self.now()))
                self.db.execute("INSERT INTO cards(tg_id,number,cvv,expires_at) VALUES(?,?,?,?)",
                                (tg_id, self.free_number(), new_cvv(), add_months(self.now(), CARD_MONTHS)))
                self.db.execute("DELETE FROM pending WHERE tg_id=?", (tg_id,))
                self.notify(tg_id, "welcome")
        return self.new_session(tg_id)

    def change_nickname(self, tg_id, nickname):
        with self.lock:
            self.q("UPDATE accounts SET nickname=? WHERE tg_id=?", self.clean_name(nickname), tg_id)

    def new_session(self, tg_id):
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.q("DELETE FROM sessions WHERE tg_id=? OR expires<?", tg_id, self.now())
            self.q("INSERT INTO sessions VALUES(?,?,?)",
                   hashlib.sha256(token.encode()).hexdigest(), tg_id, self.now() + SESSION_TTL)
        return token

    def require_session(self, tg_id, token, extend=True):
        key = hashlib.sha256((token or "").encode()).hexdigest()
        with self.lock:
            if not self.one("SELECT 1 FROM sessions WHERE token_hash=? AND tg_id=? AND expires>=?",
                            key, tg_id, self.now()):
                raise BankError("session", "Введіть PIN-код ще раз.", 401)
            if extend:
                self.q("UPDATE sessions SET expires=? WHERE token_hash=?", self.now() + SESSION_TTL, key)

    def logout(self, tg_id):
        self.q("DELETE FROM sessions WHERE tg_id=?", tg_id)

    def verify_pin(self, tg_id, pin):
        self.check_pin_format(pin)
        with self.lock:
            acc = self.account(tg_id)
            if not acc:
                raise BankError("unknown", "Акаунт не знайдено.", 404)
            if acc["pin_fails"] >= MAX_FAILS:
                raise BankError("pin_blocked", "PIN-код заблоковано. Підтвердіть вхід через Roblox.", 403)
            if not check_secret(pin, acc["pin_hash"]):
                fails = acc["pin_fails"] + 1
                self.q("UPDATE accounts SET pin_fails=? WHERE tg_id=?", fails, tg_id)
                if fails >= MAX_FAILS:
                    self.logout(tg_id)
                    raise BankError("pin_blocked", "PIN-код заблоковано. Підтвердіть вхід через Roblox.", 403)
                raise BankError("pin_wrong", f"Невірний PIN-код. Залишилось спроб: {MAX_FAILS - fails}.", 403)
            self.q("UPDATE accounts SET pin_fails=0 WHERE tg_id=?", tg_id)

    def login(self, tg_id, pin):
        with self.lock:
            self.verify_pin(tg_id, pin)
            return self.new_session(tg_id)

    def reset_ready(self, tg_id):
        """Чи підтвердив власник той самий Roblox-акаунт протягом останніх 10 хвилин."""
        acc = self.account(tg_id)
        row = self.one("SELECT profile FROM pending WHERE tg_id=? AND confirmed=1 AND created>=?",
                       tg_id, self.now() - RESET_TTL)
        if not acc or not row:
            return None
        profile = json.loads(row["profile"])
        return profile if profile["id"] == acc["roblox_id"] else None

    def reset_pin(self, tg_id, pin):
        self.check_pin_format(pin)
        with self.lock:
            profile = self.reset_ready(tg_id)
            if not profile:
                raise BankError("no_roblox", "Спочатку підтвердіть вхід через Roblox.", 403)
            self.q("UPDATE accounts SET pin_hash=?, pin_fails=0, roblox_username=?, roblox_display=?, roblox_avatar=? "
                   "WHERE tg_id=?", hash_secret(pin), profile["username"], profile["display"], profile["avatar"], tg_id)
            self.q("DELETE FROM pending WHERE tg_id=?", tg_id)
            return self.new_session(tg_id)

    # ---------- картка ----------
    def expired(self, card):
        return self.now() >= card["expires_at"]

    def view(self, tg_id):
        self.settle()
        self.check_expiry(tg_id)
        acc, card = self.account(tg_id), self.card(tg_id)
        expired = self.expired(card)
        off = expired or bool(card["blocked"] or card["admin_blocked"])
        d = datetime.fromtimestamp(card["expires_at"], timezone.utc)
        cvv, cvv_until = self.cvv(card)
        return {
            "settings": self.settings(tg_id),
            "operations": self.operations(tg_id),
            "loans": self.loans(tg_id),
            "cash": self.cash_state(tg_id),
            "nickname": acc["nickname"],
            "name": self.shown_name(acc),
            "notices": self.notices(tg_id),
            "roblox": {"id": acc["roblox_id"], "username": acc["roblox_username"],
                       "display": acc["roblox_display"], "avatar": acc["roblox_avatar"]},
            "card": {"number": card["number"], "balance": card["balance"], "expired": expired,
                     "expiry": d.strftime("%m/%y"), "expiryFull": d.strftime("%d.%m.%Y"),
                     "cvv": None if off else cvv, "cvvMode": card["cvv_mode"],
                     "cvvLeft": None if off or not cvv_until else cvv_until - self.now(),
                     "blocked": bool(card["blocked"]), "bankBlocked": bool(card["admin_blocked"]),
                     "blockReason": card["block_reason"],
                     "request": self.last_reactivation(tg_id, card) if expired else None},
        }

    def find_accounts(self, query):
        """Пошук для співробітника: Telegram ID, повний номер картки або останні 4 цифри."""
        digits = re.sub(r"\s", "", query)
        if not digits.isdigit():
            return []
        if len(digits) == 4:
            rows = self.q("SELECT tg_id FROM cards WHERE substr(number,-4)=?", digits)
        elif len(digits) == 16:
            rows = self.q("SELECT tg_id FROM cards WHERE number=?", digits)
        else:
            rows = self.q("SELECT tg_id FROM cards WHERE tg_id=?", int(digits)) if len(digits) < 19 else []
        return [r["tg_id"] for r in rows]

    def renew_card(self, tg_id):
        """Той самий номер і баланс, новий CVV та ще 3 місяці. Повертає нову дату."""
        card = self.card(tg_id)
        until = card["expires_at"]
        if self.expired(card):
            until = add_months(self.now(), CARD_MONTHS)
            self.q("UPDATE cards SET cvv=?, cvv_seed=?, expires_at=? WHERE tg_id=?",
                   new_cvv(), secrets.token_hex(32), until, tg_id)
        return until

    def delete_account(self, tg_id):
        """Видалення даних на запит. Квитанції інших людей лишаються, але без даних видаленого."""
        with self.lock:
            self.settle()
            if not self.account(tg_id):
                return False
            loan = self.active_loan(tg_id)
            if loan and loan["status"] == "active":
                raise BankError("active_loan", "Акаунт має активний кредит. Видалити його не можна.", 409)
            if self.one("SELECT 1 FROM cash WHERE tg_id=? AND kind='withdraw' AND status='pending'", tg_id):
                raise BankError("withdraw", "Акаунт має незавершене виведення. Видалити його не можна.", 409)
            with self.tx():
                for p in self.q("SELECT * FROM payments WHERE status='pending' AND recipient=?", tg_id):
                    self.credit(p["sender"], p["amount"])
                    self.q("UPDATE payments SET status='cancelled' WHERE id=?", p["id"])
                gone = json.dumps({"nickname": "Видалений акаунт"}, ensure_ascii=False)
                self.q("UPDATE payments SET sender_info=? WHERE sender=?", gone, tg_id)
                self.q("UPDATE payments SET recipient_info=? WHERE recipient=?", gone, tg_id)
            with self.tx():
                for p in self.q("SELECT * FROM payments WHERE status='pending' AND sender=?", tg_id):
                    self.credit(p["recipient"], p["amount"])
                    self.q("UPDATE payments SET status='done' WHERE id=?", p["id"])
                self.q("UPDATE payments SET sender=NULL, request_key=NULL WHERE sender=?", tg_id)
                self.q("UPDATE payments SET recipient=NULL WHERE recipient=? AND status<>'pending'", tg_id)
                self.q("DELETE FROM replies WHERE ticket IN (SELECT id FROM tickets WHERE tg_id=?)", tg_id)
                for table in ("accounts", "sessions", "pending", "tickets", "loans", "loan_intro", "events", "settings",
                              "notices", "reactivations", "cash"):
                    self.q(f"DELETE FROM {table} WHERE tg_id=?", tg_id)
                self.q("DELETE FROM relay WHERE user_id=?", tg_id)
                self.q("DELETE FROM holdings WHERE tg_id=?", tg_id)
                self.q("UPDATE trades SET tg_id=NULL, request_key=NULL WHERE tg_id=?", tg_id)
        return True
