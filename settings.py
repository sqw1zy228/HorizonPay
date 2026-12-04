"""Налаштування клієнта, CVV, зміна PIN та блокування картки."""
import hashlib, hmac, json, secrets

from errors import BankError

CVV_PERIOD = 10 * 60
DEFAULTS = {"lang": "uk", "theme": "dark", "cents": True, "hideBalance": False, "haptics": True,
            "animations": True, "autoLock": 60}
CHOICES = {"lang": ("uk", "en"), "theme": ("dark", "light"), "autoLock": (0, 60, 300)}

SCHEMA = "CREATE TABLE IF NOT EXISTS settings(tg_id INTEGER PRIMARY KEY, data TEXT NOT NULL);"
CARD_COLUMNS = (("blocked", "INTEGER NOT NULL DEFAULT 0"), ("cvv_mode", "TEXT NOT NULL DEFAULT 'static'"),
                ("cvv_seed", "TEXT"))


def dynamic_cvv(seed, window):
    digest = hmac.new(bytes.fromhex(seed), str(window).encode(), hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 1000:03d}"


class Settings:
    """Домішка до Bank."""

    def settings(self, tg_id):
        row = self.one("SELECT data FROM settings WHERE tg_id=?", tg_id)
        return {**DEFAULTS, **(json.loads(row["data"]) if row else {})}

    def save_settings(self, tg_id, changes):
        if not isinstance(changes, dict) or not changes:
            raise BankError("request", "Некоректний запит.")
        for key, value in changes.items():
            if key not in DEFAULTS or type(value) is not type(DEFAULTS[key]) or value not in CHOICES.get(key, (True, False)):
                raise BankError("request", "Некоректний запит.")
        with self.lock:
            data = {**self.settings(tg_id), **changes}
            self.q("INSERT OR REPLACE INTO settings VALUES(?,?)", tg_id, json.dumps(data))
        return data

    def cvv(self, card):
        """Повертає (CVV, час наступної зміни або None)."""
        if card["cvv_mode"] != "dynamic":
            return card["cvv"], None
        window = self.now() // CVV_PERIOD
        return dynamic_cvv(card["cvv_seed"], window), (window + 1) * CVV_PERIOD

    def set_cvv_mode(self, tg_id, mode):
        if mode not in ("static", "dynamic"):
            raise BankError("request", "Некоректний запит.")
        with self.lock:
            seed = self.card(tg_id)["cvv_seed"] or secrets.token_hex(32)
            self.q("UPDATE cards SET cvv_mode=?, cvv_seed=? WHERE tg_id=?", mode, seed, tg_id)

    def set_blocked(self, tg_id, blocked, pin=None):
        """Заблокувати можна одразу, розблокувати лише з PIN-кодом."""
        if type(blocked) is not bool:
            raise BankError("request", "Некоректний запит.")
        with self.lock:
            if not blocked:
                self.verify_pin(tg_id, pin)
            self.q("UPDATE cards SET blocked=? WHERE tg_id=?", int(blocked), tg_id)

    def require_usable_card(self, tg_id):
        card = self.card(tg_id)
        if self.expired(card):
            raise BankError("expired", "Строк дії вашої картки закінчився.")
        if card["admin_blocked"]:
            raise BankError("blocked_bank", "Картку заблоковано банком. Напишіть у підтримку.")
        if card["blocked"]:
            raise BankError("blocked", "Картку заблоковано. Розблокуйте її в налаштуваннях.")

    def change_pin(self, tg_id, old, new):
        self.check_pin_format(new)
        with self.lock:
            self.verify_pin(tg_id, old)
            if old == new:
                raise BankError("pin_same", "Новий PIN-код має відрізнятися від старого.")
            self.q("UPDATE accounts SET pin_hash=? WHERE tg_id=?", self.hash_pin(new), tg_id)
