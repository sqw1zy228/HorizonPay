"""Телеграм-бот: кнопка мініапу та повідомлення клієнтів співробітникам."""
import json, time, urllib.error, urllib.request

from errors import BankError
from money import eur


class Bot:
    def __init__(self, bank, token, public_url, staff_chat_id=None, api=None, admin_ids=()):
        self.bank, self.token, self.url = bank, token, public_url
        self.staff, self.admins = staff_chat_id, frozenset(admin_ids)
        self.api = api or self._api

    def _api(self, method, **params):
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as res:
                return json.load(res)["result"]
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method}: HTTP {e.code} {e.read().decode(errors='replace')[:200]}") from None

    def reviewers(self):
        """Куди пересилати: група співробітників, а без неї — особисті повідомлення адміністратора."""
        if self.staff is not None:
            return [self.staff]
        if self.admins:
            return sorted(self.admins)
        owner = self.bank.one("SELECT tg_id FROM gate_owner")
        return [owner["tg_id"]] if owner else []

    def say(self, chat_id, text, **extra):
        return self.api("sendMessage", chat_id=chat_id, text=text, **extra)

    def handle(self, update):
        msg = update.get("message")
        if not msg or "from" not in msg:
            return
        chat, text = msg["chat"], (msg.get("text") or "").strip()
        command, _, arg = text.partition(" ")
        command = command.split("@")[0] if command.startswith("/") else ""
        if command == "/id":
            self.say(chat["id"], f"ID цього чату: {chat['id']}")
        elif self.staff is not None and chat["id"] == self.staff:
            self.handle_staff(msg, command, arg.strip())
        elif chat["type"] == "private":
            if command == "/start":
                self.welcome(chat["id"])
            elif not command:
                # адміністратор без групи відповідає клієнту реплаєм у своєму чаті з ботом
                target = self.relay_target(msg, chat["id"]) if chat["id"] in self.reviewers() else None
                if target:
                    self.reply_to_client(msg, chat["id"], target)
                else:
                    self.forward_to_staff(msg)

    def relay_target(self, msg, chat_id):
        reply = msg.get("reply_to_message")
        if not reply:
            return None
        row = self.bank.one("SELECT user_id FROM relay WHERE chat_id=? AND msg_id=?", chat_id, reply["message_id"])
        return row["user_id"] if row else None

    def reply_to_client(self, msg, chat_id, target):
        try:
            self.api("copyMessage", chat_id=target, from_chat_id=chat_id, message_id=msg["message_id"])
            self.say(chat_id, "✓ Надіслано клієнту")
        except RuntimeError:
            self.say(chat_id, "Не вдалося надіслати. Можливо, клієнт заблокував бота.")

    def welcome(self, chat_id):
        self.say(chat_id,
                 "Вітаємо в Horizon Pay!\n\n"
                 "Натисніть кнопку нижче, щоб відкрити застосунок.",
                 reply_markup={"inline_keyboard": [[{"text": "Відкрити Horizon Pay",
                                                     "web_app": {"url": self.url}}]]})

    def forward_to_staff(self, msg):
        user, chat_id = msg["from"], msg["chat"]["id"]
        picture = bool(msg.get("photo")) or str(msg.get("document", {}).get("mime_type", "")).startswith("image/")
        request = self.bank.pending_topup(user["id"]) if picture else None
        card = self.bank.card(user["id"])
        if card:
            status = "строк дії закінчився" if self.bank.expired(card) else "активна"
            info = f"Картка •••• {card['number'][-4:]}: {status}"
        else:
            info = "Картки ще немає"
        name = user.get("first_name", "") + (f" (@{user['username']})" if user.get("username") else "")
        if request:
            title = (f"🧾 Скриншот до поповнення №{request['id']}: {eur(request['amount'])}\n"
                     f"Roblox: @{request['username']}\n"
                     "Перевірте переказ і відкрийте в панелі «Поповнення / виводи».\n")
        else:
            title = "📩 Звернення\n"
        delivered = 0
        for target in self.reviewers():
            try:
                head = self.say(target, f"{title}Від: {name}\nTelegram ID: {user['id']}\n{info}\n\nВідповідайте реплаєм.")
                copy = self.api("copyMessage", chat_id=target, from_chat_id=chat_id, message_id=msg["message_id"])
            except RuntimeError as e:
                print("bot: forward:", e)
                continue
            delivered += 1
            for sent in (head, copy):
                self.bank.q("INSERT OR REPLACE INTO relay VALUES(?,?,?)", sent["message_id"], target, user["id"])
        if not delivered:
            self.say(chat_id, "Повідомлення тимчасово не приймаються. Спробуйте пізніше.")
        elif request:
            self.bank.add_shot(request["id"])
            if not request["shots"]:  # на альбом із кількох фото відповідаємо один раз
                self.say(chat_id, f"✅ Скриншот отримано (заявка №{request['id']}, {eur(request['amount'])}). "
                                  "Очікуйте поповнення до 24 годин.")

    def handle_staff(self, msg, command, arg):
        target = self.relay_target(msg, self.staff)
        if command == "/delete":
            ids = self.bank.find_accounts(arg) if arg else ([target] if target else [])
            # видалення лише за точним Telegram ID або реплаєм
            if arg and (not arg.isdigit() or ids != [int(arg)]):
                ids = []
            if len(ids) != 1:
                self.say(self.staff, "Знайдено кілька карток, вкажіть Telegram ID." if len(ids) > 1 else
                         "Клієнта не знайдено. Зробіть реплай на звернення або вкажіть Telegram ID.")
                return
            try:
                ok = self.bank.delete_account(ids[0])
            except BankError as e:
                self.say(self.staff, e.message)
                return
            self.say(self.staff, "Акаунт видалено." if ok else "Акаунт не знайдено.")
        elif target and not command:
            self.reply_to_client(msg, self.staff, target)

    def run(self):
        offset = 0
        try:
            self.api("setChatMenuButton", menu_button={
                "type": "web_app", "text": "Horizon Pay", "web_app": {"url": self.url}})
        except Exception as e:
            print("bot: menu button:", e)
        while True:
            try:
                for update in self.api("getUpdates", offset=offset, timeout=30, allowed_updates=["message"]):
                    offset = update["update_id"] + 1
                    try:
                        self.handle(update)
                    except Exception as e:
                        print("bot: update failed:", type(e).__name__, e)
            except Exception as e:
                print("bot: polling:", type(e).__name__, e)
                time.sleep(5)
