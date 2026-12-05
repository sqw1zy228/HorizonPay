"""Horizon Pay: вебсервер мініапу. Запуск: python3 server.py (потрібен Python 3.9+)."""
import base64, hashlib, hmac, html, json, os, sys, threading, time, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bank import MAX_FAILS, Bank, BankError
from bot import Bot
from gate import load_gate

ROOT = Path(__file__).resolve().parent
ROBLOX = "https://apis.roblox.com/oauth/v1"
INIT_DATA_TTL = 24 * 3600


def load_env(path=ROOT / ".env"):
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"'))


def check_init_data(init_data, bot_token, now=None):
    """Перевірка підпису Telegram: без неї будь-хто міг би видати себе за іншого."""
    fields = dict(urllib.parse.parse_qsl(init_data or "", keep_blank_values=True))
    received = fields.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    try:
        if not hmac.compare_digest(expected.encode(), received.encode()):
            raise ValueError
        if (now or time.time()) - int(fields["auth_date"]) > INIT_DATA_TTL:
            raise ValueError
        user = json.loads(fields["user"])
        int(user["id"])
    except (ValueError, KeyError, TypeError):
        raise BankError("telegram", "Відкрийте застосунок заново через Telegram.", 401) from None
    return user


def roblox_profile(cfg, code, verifier):
    """Обмінює код на токен і читає профіль. Токен ніде не зберігається."""
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
        "client_id": cfg["client_id"], "client_secret": cfg["client_secret"]}).encode()
    req = urllib.request.Request(ROBLOX + "/token", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=15) as res:
        token = json.load(res)["access_token"]
    req = urllib.request.Request(ROBLOX + "/userinfo", headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=15) as res:
        info = json.load(res)
    username = info.get("preferred_username") or str(info["sub"])
    return {"id": str(info["sub"]), "username": username,
            "display": info.get("nickname") or info.get("name") or username,
            "avatar": info.get("picture") or ""}


def authorize_url(cfg, state, verifier):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return ROBLOX + "/authorize?" + urllib.parse.urlencode({
        "client_id": cfg["client_id"], "redirect_uri": cfg["public_url"] + "/auth/roblox/callback",
        "scope": "openid profile", "response_type": "code", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account consent"})


def page(title, body):
    return f"""<!doctype html><html lang="uk"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · Horizon Pay</title>
<style>body{{margin:0;background:#000d2b;color:#fff;font:16px/1.6 system-ui,sans-serif}}
main{{max-width:460px;margin:0 auto;padding:40px 20px}}h1{{font-size:24px}}p,li{{color:#c3cde6}}
img{{width:96px;height:96px;border-radius:50%;background:#101c3f}}
button{{width:100%;padding:15px;border:0;border-radius:14px;background:#0b7dfe;color:#fff;font:700 16px system-ui}}</style>
<main>{body}</main></html>"""


PRIVACY = page("Конфіденційність", """<h1>Політика конфіденційності</h1>
<p>Horizon Pay — ігровий банк для RP. Це не фінансова установа.</p>
<p>Ми зберігаємо: Telegram ID, ім'я та юзернейм Telegram; Roblox ID, юзернейм, відображуване ім'я та аватар;
ім'я для звертання; PIN-код лише у вигляді хешу; дані ігрової картки, операції, заявки на поповнення та виведення, кредитні анкети, угоди на біржі, налаштування, сповіщення, заявки на переактивацію та звернення в підтримку.
Адміністрація банку бачить ці дані (крім PIN-коду), щоб розглядати заявки та звернення.
Отримувач і відправник переказу бачать у квитанції імена, юзернейми, Roblox ID одне одного та частину номера картки.
Пароль від Roblox ми не отримуємо.</p>
<p>Повідомлення та скриншоти, надіслані боту, бачить співробітник банку. Дані не продаються і не передаються стороннім.</p>
<p>Щоб видалити акаунт, напишіть боту.</p>""")
TERMS = page("Умови", """<h1>Умови користування</h1>
<p>Horizon Pay створений лише для рольової гри. Ігрові кошти не є грошима, не обмінюються на гроші чи Robux
і не мають реальної вартості.</p><p>Строк дії картки — 3 місяці. Для переактивації подається заявка в застосунку, її розглядає адміністрація банку.
Банк може заблокувати картку.
Один Roblox-акаунт може мати один рахунок.
Прив'язка Telegram і Roblox до рахунку постійна.</p>
<p>Поповнення та виведення: лише ігрова валюта Emergency Hamburg. Для поповнення гроші надсилаються в грі
на вказаний банком Roblox Username, а скриншоти переказу — боту; зарахування до 24 годин. Виведення надходить на
прив'язаний Roblox-акаунт до 48 годин; сума списується з картки одразу та повертається, якщо заявку відхилено.
Ліміт — 500 000 € за 24 години.</p>
<p>Біржа: активи вигадані, ціна змінюється від автоматичних ринкових угод та угод гравців, комісія 1%. Вкладені ігрові кошти можна втратити.</p>
<p>Кредити: одночасно лише один, видаються після схвалення адміністрацією. Суми, строки та відсотки вказані в застосунку. Якщо кредит не повернено вчасно,
банк може подати на гравця позов до суду в межах рольової гри.</p><p>Horizon Pay не пов'язаний із Roblox Corporation.</p>""")


def make_handler(bank, cfg, fetch_profile=roblox_profile, gate=None):
    def find(folder, name):  # файл у своїй папці, а якщо папки немає (плоске завантаження) - поруч із server.py
        return ROOT / folder / name if (ROOT / folder / name).exists() else ROOT / name
    index = find("web", "index.html").read_bytes()
    i18n = find("web", "i18n.js").read_bytes()
    # панель лежить поза web/: її код віддається тільки після входу
    panel = find("private", "panel.js").read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        timeout = 20

        def log_message(self, fmt, *args):
            pass  # не пишемо в лог коди авторизації

        def send(self, status, body, ctype="text/html; charset=utf-8"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def message_page(self, status, title, text):
            self.send(status, page(title, f"<h1>{title}</h1><p>{html.escape(text)}</p>"))

        def read_body(self):
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if not 0 <= size <= 16384:
                raise BankError("size", "Некоректний запит.", 413)
            return self.rfile.read(size).decode("utf-8", "replace")

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/":
                self.send(200, index)
            elif url.path == "/i18n.js":
                self.send(200, i18n, "text/javascript; charset=utf-8")
            elif url.path == "/privacy":
                self.send(200, PRIVACY)
            elif url.path == "/terms":
                self.send(200, TERMS)
            elif url.path == "/auth/roblox/callback":
                self.callback(dict(urllib.parse.parse_qsl(url.query)))
            else:
                self.message_page(404, "Не знайдено", "Такої сторінки немає.")

        def callback(self, query):
            row = bank.pending(query.get("state", ""))
            if not row or "code" not in query:
                return self.message_page(400, "Вхід не завершено", "Поверніться в Telegram і почніть вхід ще раз.")
            try:
                profile = fetch_profile(cfg, query["code"], row["verifier"])
            except Exception as e:
                print("roblox:", type(e).__name__, e)
                return self.message_page(502, "Roblox не відповів", "Поверніться в Telegram і спробуйте ще раз.")
            acc = bank.account(row["tg_id"])
            if acc and acc["roblox_id"] != profile["id"]:
                return self.message_page(403, "Інший акаунт",
                                         "Увійдіть у той Roblox-акаунт, який прив'язаний до вашого рахунку.")
            token = bank.save_profile(row["state"], profile)
            e = html.escape
            avatar = f'<img src="{e(profile["avatar"])}" alt="">' if profile["avatar"] else ""
            question = "Відновити PIN-код?" if acc else "Прив'язати цей акаунт назавжди?"
            button = "Так, підтвердити" if acc else "Так, прив'язати"
            self.send(200, page("Підтвердження", f"""<h1>{question}</h1>{avatar}
<p>Roblox: <b>{e(profile["display"])}</b> (@{e(profile["username"])})<br>
Telegram: <b>{e(row["tg_label"])}</b></p>
<p>Якщо це не ваш Telegram, закрийте сторінку і нічого не натискайте.</p>
<form method="post" action="/auth/roblox/confirm">
<input type="hidden" name="state" value="{e(row['state'])}"><input type="hidden" name="token" value="{token}">
<button>{button}</button></form>"""))

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            try:
                raw = self.read_body()
                if path == "/auth/roblox/confirm":
                    form = dict(urllib.parse.parse_qsl(raw))
                    bank.confirm_link(form.get("state", ""), form.get("token", ""))
                    return self.message_page(200, "Roblox підтверджено",
                                             "Поверніться в Telegram, щоб продовжити.")
                if gate and path.startswith("/api/x/"):
                    result = self.staff(path[len("/api/x/"):], raw)
                else:
                    result = self.api(path, raw)
            except BankError as e:
                if path.startswith("/auth/"):
                    return self.message_page(e.status, "Помилка", e.message)
                return self.send(e.status, json.dumps({"error": e.code, "message": e.message}), "application/json")
            except Exception as e:
                print("server:", path, type(e).__name__, e)
                return self.send(500, json.dumps({"error": "server", "message": "Помилка сервера. Спробуйте ще раз."}),
                                 "application/json")
            self.send(200, json.dumps(result, ensure_ascii=False), "application/json; charset=utf-8")

        def identify(self, raw):
            user = check_init_data(self.headers.get("X-Telegram-Init-Data"), cfg["bot_token"])
            try:
                body = json.loads(raw or "{}")
                assert isinstance(body, dict)
            except (ValueError, AssertionError, RecursionError):
                raise BankError("json", "Некоректний запит.") from None
            return user, int(user["id"]), body

        def staff(self, step, raw):
            _, uid, body = self.identify(raw)
            if not gate.allowed(uid):  # чужим відповідаємо так само, як на неіснуючу адресу
                raise BankError("not_found", "Не знайдено.", 404)
            if step == "hello":
                return {"ok": True}
            if step == "open":
                return {"token": gate.open(uid, body.get("password")), "code": panel}
            if step in ("do", "watch", "close"):
                gate.require(uid, self.headers.get("X-Key"), extend=step == "do")
                if step == "close":
                    gate.close(uid)
                    return {"ok": True}
                if step == "watch":  # фонове оновлення лічильників не продовжує вхід
                    return bank.staff_summary()
                return bank.staff_action(uid, body.get("action"), body)
            raise BankError("not_found", "Не знайдено.", 404)

        def api(self, path, raw):
            user, uid, body = self.identify(raw)
            if path == "/api/state":
                acc = bank.account(uid)
                out = {"registered": bool(acc), "bot": cfg["bot_username"]}
                if acc:
                    out.update(nickname=acc["nickname"], name=bank.shown_name(acc), avatar=acc["roblox_avatar"],
                               settings=bank.settings(uid),
                               pinBlocked=acc["pin_fails"] >= MAX_FAILS,
                               resetReady=bool(bank.reset_ready(uid)))
                else:
                    out["roblox"] = bank.linked_profile(uid)
                return out
            if path == "/api/roblox/start":
                if not (cfg["client_id"] and cfg["client_secret"]):
                    raise BankError("setup", "Вхід через Roblox ще не налаштований.", 503)
                label = user.get("first_name", "")
                label += f" (@{user['username']})" if user.get("username") else f" (ID {uid})"
                state, verifier = bank.start_link(uid, label)
                return {"url": authorize_url(cfg, state, verifier)}
            if path == "/api/nickname":
                bank.clean_name(body.get("nickname"))
                return {"ok": True}
            if path == "/api/register":
                return {"session": bank.register(user, body.get("nickname"), body.get("pin"))}
            if path == "/api/login":
                return {"session": bank.login(uid, body.get("pin"))}
            if path == "/api/reset-pin":
                return {"session": bank.reset_pin(uid, body.get("pin"))}
            if path == "/api/account":
                bank.require_session(uid, self.headers.get("X-Session"))
                return {**bank.view(uid), "rates": cfg["rates"]}
            if path == "/api/poll":
                bank.require_session(uid, self.headers.get("X-Session"), extend=False)
                return bank.poll(uid)
            if path.startswith(("/api/profile/", "/api/transfer", "/api/loan/", "/api/market/", "/api/card/",
                                "/api/settings", "/api/notices/", "/api/support/",
                                "/api/cash/")):
                bank.require_session(uid, self.headers.get("X-Session"))
                if path == "/api/profile/nickname":
                    bank.change_nickname(uid, body.get("nickname"))
                elif path == "/api/transfer/find":
                    return bank.recipient_view(uid, body.get("to"))
                elif path == "/api/transfer/send":
                    return bank.transfer(uid, body.get("to"), body.get("robloxId"), body.get("amount"),
                                         body.get("note"), body.get("key"))
                elif path == "/api/transfer/cancel":
                    bank.cancel_transfer(uid, body.get("id"))
                elif path == "/api/loan/intro":
                    bank.see_loan_intro(uid)
                elif path == "/api/loan/take":
                    return bank.take_loan(uid, body)
                elif path == "/api/settings":
                    return bank.save_settings(uid, body.get("changes"))
                elif path == "/api/notices/read":
                    bank.read_notices(uid, body.get("upto"))
                elif path == "/api/support/list":
                    return {"tickets": bank.my_tickets(uid)}
                elif path == "/api/support/reply":
                    bank.reply_ticket(uid, body.get("ticket"), body.get("text"))
                elif path == "/api/cash/topup":
                    return bank.request_topup(uid, body.get("amount"), body.get("key"))
                elif path == "/api/cash/withdraw":
                    return bank.request_withdraw(uid, body.get("amount"), body.get("pin"), body.get("key"))
                elif path == "/api/cash/cancel":
                    bank.cancel_topup(uid, body.get("id"))
                elif path == "/api/card/reactivate":
                    bank.request_reactivation(uid)
                elif path == "/api/card/cvv-mode":
                    bank.set_cvv_mode(uid, body.get("mode"))
                elif path == "/api/card/block":
                    bank.set_blocked(uid, body.get("blocked"), body.get("pin"))
                elif path == "/api/profile/pin":
                    bank.change_pin(uid, body.get("old"), body.get("new"))
                elif path == "/api/loan/cancel":
                    bank.cancel_application(uid)
                elif path == "/api/market/list":
                    return bank.market(uid)
                elif path == "/api/market/asset":
                    return bank.asset_details(uid, body.get("symbol"), body.get("range"))
                elif path == "/api/market/quote":
                    return bank.trade_quote(body.get("symbol"), body.get("side"), body.get("value"))
                elif path == "/api/market/trade":
                    return bank.trade(uid, body.get("symbol"), body.get("side"), body.get("value"),
                                      body.get("minReceive"), body.get("key"))
                elif path == "/api/loan/pay":
                    bank.pay_loan(uid, body.get("amount"), body.get("key"))
                else:
                    raise BankError("not_found", "Не знайдено.", 404)
                return {"ok": True}
            if path == "/api/support":
                bank.require_session(uid, self.headers.get("X-Session"))
                return {"ticket": bank.create_ticket(uid, body.get("category"), body.get("title"), body.get("body"))}
            if path == "/api/logout":
                bank.require_session(uid, self.headers.get("X-Session"))
                bank.logout(uid)
                return {"ok": True}
            raise BankError("not_found", "Не знайдено.", 404)

    return Handler


def main():
    load_env()
    env = os.environ.get
    token, public_url = env("BOT_TOKEN", ""), env("PUBLIC_URL", "").rstrip("/")
    if not token or not public_url.startswith("https://"):
        sys.exit("Заповніть BOT_TOKEN і PUBLIC_URL (https://...) у файлі .env")
    cfg = {"bot_token": token, "public_url": public_url,
           "bot_username": env("BOT_USERNAME", "HorizonPayUH_bot").lstrip("@"),
           "client_id": env("ROBLOX_CLIENT_ID", ""), "client_secret": env("ROBLOX_CLIENT_SECRET", ""),
           "rates": {"USD": env("EUR_USD") or "1.1218", "UAH": env("EUR_UAH") or "50.9254"}}
    staff = env("STAFF_CHAT_ID", "")
    bank = Bank(env("DB_PATH") or str(ROOT / "horizon.db"))
    gate = load_gate(bank, env("PANEL_CONFIG") or ROOT / "panel.secret.json", env("ADMIN_IDS"), env("PANEL_HASH"))
    bot = Bot(bank, token, public_url, int(staff) if staff else None, admin_ids=gate.ids if gate else ())
    threading.Thread(target=bot.run, daemon=True).start()
    port = int(env("PORT") or 8080)
    if not cfg["client_id"]:
        print("Увага: Roblox ще не налаштований, реєстрація не працюватиме.")
    if not staff:
        print("STAFF_CHAT_ID порожній: скриншоти та повідомлення боту отримає в особисті власник панелі.")
    if not gate:
        print("Увага: адмін-панель вимкнена: немає panel.secret.json. Створіть його: python3 set_password.py або задайте PANEL_HASH")
    print(f"Horizon Pay працює на порту {port}")
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(bank, cfg, gate=gate)).serve_forever()


if __name__ == "__main__":
    main()
