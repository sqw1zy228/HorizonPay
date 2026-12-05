"""Захист прихованої панелі: пароль (зберігається лише хеш) + Telegram ID власника."""
import hashlib, hmac, json, secrets
from pathlib import Path

from errors import BankError

SCRYPT_N = 2**15
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60
IDLE_SECONDS = 15 * 60
MAX_SECONDS = 2 * 60 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_sessions(
  token_hash TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, expires INTEGER NOT NULL, hard INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS gate_owner(slot INTEGER PRIMARY KEY CHECK(slot=1), tg_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS gate_fails(tg_id INTEGER PRIMARY KEY, fails INTEGER NOT NULL, locked_until INTEGER NOT NULL);
"""


def _digest(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=8, p=1, maxmem=2**27)


def make_hash(password):
    salt = secrets.token_bytes(24)
    return salt.hex() + ":" + _digest(password, salt).hex()


def check_hash(password, stored):
    salt, digest = stored.split(":")
    return hmac.compare_digest(_digest(password, bytes.fromhex(salt)).hex(), digest)


def write_config(path, password):
    """Записує тільки хеш пароля. Сам пароль нікуди не зберігається."""
    path = Path(path)
    data = {"hash": make_hash(password)}
    path.write_text(json.dumps(data, indent=1) + "\n")
    path.chmod(0o600)
    return data


class Gate:
    def __init__(self, bank, config, staff_ids=()):
        self.bank = bank
        self.hash = config["hash"]
        self.ids = frozenset(staff_ids)
        bank.db.executescript(SCHEMA)
        # після перезапуску (наприклад, зі зміненим паролем) усі входи скасовуються
        bank.q("DELETE FROM gate_sessions")

    def allowed(self, tg_id):
        """Список ADMIN_IDS, а якщо його немає - той, хто першим увійшов із паролем."""
        if self.ids:
            return tg_id in self.ids
        owner = self.bank.one("SELECT tg_id FROM gate_owner")
        return owner is None or owner["tg_id"] == tg_id

    def open(self, tg_id, password):
        bank = self.bank
        with bank.lock:
            if not self.allowed(tg_id):
                raise BankError("not_found", "Не знайдено.", 404)
            row = bank.one("SELECT * FROM gate_fails WHERE tg_id=?", tg_id)
            if row and row["locked_until"] > bank.now():
                raise BankError("locked", "Забагато спроб. Спробуйте через 15 хвилин.", 429)
            if not isinstance(password, str) or len(password) > 200 or not check_hash(password, self.hash):
                fails = (row["fails"] if row and not row["locked_until"] else 0) + 1
                locked = bank.now() + LOCK_SECONDS if fails >= MAX_FAILS else 0
                bank.q("INSERT OR REPLACE INTO gate_fails VALUES(?,?,?)", tg_id, fails, locked)
                bank.staff_log(tg_id, "Невдала спроба входу в панель")
                raise BankError("wrong", "Невірний пароль.", 403)
            token = secrets.token_urlsafe(32)
            if not self.ids:  # перший вдалий вхід закріплює власника
                bank.q("INSERT OR IGNORE INTO gate_owner VALUES(1,?)", tg_id)
            bank.q("DELETE FROM gate_fails WHERE tg_id=?", tg_id)
            bank.q("DELETE FROM gate_sessions WHERE tg_id=? OR expires<?", tg_id, bank.now())
            bank.q("INSERT INTO gate_sessions VALUES(?,?,?,?)", self._key(token), tg_id,
                   bank.now() + IDLE_SECONDS, bank.now() + MAX_SECONDS)
            bank.staff_log(tg_id, "Вхід у панель")
        return token

    @staticmethod
    def _key(token):
        return hashlib.sha256((token or "").encode()).hexdigest()

    def require(self, tg_id, token, extend=True):
        bank = self.bank
        with bank.lock:
            key, now = self._key(token), bank.now()
            if not bank.one("SELECT 1 FROM gate_sessions WHERE token_hash=? AND tg_id=? AND expires>=? AND hard>=?",
                            key, tg_id, now, now):
                raise BankError("session", "Увійдіть ще раз.", 401)
            if extend:
                bank.q("UPDATE gate_sessions SET expires=? WHERE token_hash=?", now + IDLE_SECONDS, key)

    def close(self, tg_id):
        self.bank.q("DELETE FROM gate_sessions WHERE tg_id=?", tg_id)


def load_gate(bank, config_path, ids_text, hash_text=""):
    """Повертає Gate або None, якщо панель не налаштована.
    Хеш пароля береться зі змінної PANEL_HASH, а якщо її немає - з файлу panel.secret.json."""
    ids = {int(x) for x in (ids_text or "").replace(" ", "").split(",") if x.isdigit()}
    hash_text = (hash_text or "").strip()
    if hash_text:
        salt, _, digest = hash_text.partition(":")
        bytes.fromhex(salt), bytes.fromhex(digest)  # одразу видно, якщо хеш вставлено криво
        return Gate(bank, {"hash": hash_text}, ids)
    path = Path(config_path)
    if not path.exists():
        return None
    return Gate(bank, json.loads(path.read_text()), ids)
