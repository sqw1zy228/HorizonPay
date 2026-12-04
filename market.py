"""Біржа. Ціну рухають угоди гравців, а без них вона потроху змінюється сама.

Кожен актив має пул: гроші R (центи) та одиниці U (мільйонні частки). Ціна = R / U, а добуток R*U
під час угоди не зменшується. Тому купити й одразу продати з прибутком неможливо.

Автоматичні угоди (tick_market) рухають пул тією самою кривою. Рух складається з двох частин:
повільного тренду та дрібних коливань NOISE. Коливання туди й назад менші за комісію купівлі й
продажу разом. TEMPER задає характер активу: чим більше число, тим неспокійніший.
Щоб не все росло чи падало разом, частина активів за добу завжди в плюсі, а частина в мінусі:
коли однієї сторони бракує, найближчі до нуля активи потроху зсуваються туди (mix_pull).
Від самих лише автоматичних угод ціна не відходить від стартової більш ніж приблизно втричі.
"""
import json, math, random

from errors import BankError

UNIT = 1_000_000        # 1 одиниця активу = мільйон часток
FEE_PERCENT = 1
MIN_TRADE = 100         # 1 €
DAY = 86400
RANGES = {"day": DAY, "week": 7 * DAY, "all": None}

STEP = (4, 10)           # секунди між автоматичними угодами одного активу
OLD_STEP = 600           # пропуски, старші за годину, заповнюються рідшими угодами
HISTORY = 7 * DAY        # скільки минулого малюємо для нового активу чи після простою
SWING = {"crypto": 0.0006, "stock": 0.0004}   # типова зміна тренду за 20 секунд
NOISE = {"crypto": 0.0045, "stock": 0.003}    # дрібні коливання навколо тренду
TEMPER = {"HZC": 1.0, "HAM": 1.5, "ELBE": 1.75, "KZK": 0.7, "PORT": 0.8, "TAXI": 1.4, "AUTO": 0.6, "MED": 1.1}
BOUND = math.log(3)      # межа тренду: втричі вгору чи вниз
MIX_ALL, MIX_KIND = 3, 1 # скільки активів щонайменше в плюсі та в мінусі: усього й серед крипти чи акцій
CLEAR = 0.004            # зміна за добу, від якої актив точно в плюсі чи мінусі (0,4%)
REACH = 0.012            # зсуваємо лише ті активи, що не далі 1,2% від нуля: великі рухи гравців не чіпаємо
PUSH = 2.0               # наскільки крок зсуву більший за звичайний
CHART_POINTS = 238
SPARK = 24               # точок на міні-графіку в списку (за добу)

# символ, назва, тип, стартова ціна в центах, ліквідність у центах (чим менша, тим різкіше рухається ціна)
ASSETS = (
    ("HZC", "Horizon Coin", "crypto", 1250, 25_000_000),
    ("HAM", "HamCoin", "crypto", 120, 10_000_000),
    ("ELBE", "Elbe Token", "crypto", 35, 6_000_000),
    ("KZK", "Kozak Coin", "crypto", 4800, 40_000_000),
    ("PORT", "Hamburg Port", "stock", 8500, 150_000_000),
    ("TAXI", "Taxi HH", "stock", 2240, 60_000_000),
    ("AUTO", "Auto Haus", "stock", 14000, 200_000_000),
    ("MED", "Elbe Medic", "stock", 5400, 100_000_000),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets(
  symbol TEXT PRIMARY KEY, name TEXT, kind TEXT, base_price REAL, cash INTEGER NOT NULL, units INTEGER NOT NULL,
  listed_at INTEGER);
CREATE TABLE IF NOT EXISTS holdings(
  tg_id INTEGER, symbol TEXT, units INTEGER NOT NULL CHECK(units>0), cost INTEGER NOT NULL, PRIMARY KEY(tg_id, symbol));
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, symbol TEXT NOT NULL, side TEXT NOT NULL, units INTEGER NOT NULL,
  amount INTEGER NOT NULL, fee INTEGER NOT NULL, price REAL NOT NULL, created INTEGER NOT NULL, request_key TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS trade_key ON trades(tg_id, request_key);
CREATE INDEX IF NOT EXISTS trade_symbol ON trades(symbol, id);
CREATE INDEX IF NOT EXISTS trade_time ON trades(symbol, created);
CREATE TABLE IF NOT EXISTS market_state(
  symbol TEXT PRIMARY KEY, next_at INTEGER NOT NULL, drift REAL NOT NULL, noise REAL NOT NULL);
"""


def ceil_div(a, b):
    return -(-a // b)


def price_of(cash, units):
    """Ціна однієї одиниці в євро."""
    return cash * UNIT / units / 100


def units_text(units):
    return f"{units / UNIT:,.6f}".rstrip("0").rstrip(".").replace(",", " ")


def noise_of(symbol, kind):
    return NOISE[kind] * TEMPER.get(symbol, 1.0)


def mix_pull(changes, kinds):
    """changes: зміна ціни за добу по кожному активу. Повертає {символ: +1 або -1}, кого куди зсунути."""
    pull = {}
    groups = [(list(changes), MIX_ALL)] + [([s for s in changes if kinds[s] == k], MIX_KIND)
                                          for k in sorted(set(kinds.values()))]
    for symbols, wanted in groups:
        for side in (-1, 1):
            have = sum(changes[s] * side >= CLEAR for s in symbols)
            near = sorted((s for s in symbols if -REACH <= changes[s] * side < CLEAR and s not in pull),
                          key=lambda s: -changes[s] * side)
            queued = sum(pull.get(s) == side for s in symbols if changes[s] * side < CLEAR)
            for s in near[:max(0, wanted - have - queued)]:
                pull[s] = side
    return pull


def quote(asset, side, value):
    """value: центи для купівлі, частки одиниць для продажу."""
    if type(value) is not int or not 0 < value <= 10**15:
        raise BankError("amount", "Введіть коректну кількість.")
    cash, units = asset["cash"], asset["units"]
    k = cash * units
    if side == "buy":
        if value < MIN_TRADE:
            raise BankError("amount", "Мінімальна купівля: 1 €.")
        fee = ceil_div(value * FEE_PERCENT, 100)
        new_cash = cash + value - fee
        new_units = ceil_div(k, new_cash)
        got = units - new_units
        amount = value
    elif side == "sell":
        new_units = units + value
        new_cash = ceil_div(k, new_units)
        gross = cash - new_cash
        fee = ceil_div(gross * FEE_PERCENT, 100)
        got = amount = gross - fee
    else:
        raise BankError("request", "Некоректний запит.")
    if got <= 0:
        raise BankError("amount", "Сума угоди замала.")
    return {"receive": got, "fee": fee, "amount": amount, "cash": new_cash, "units": new_units,
            "price": price_of(cash, units), "newPrice": price_of(new_cash, new_units)}


class Market:
    """Домішка до Bank."""

    live_market = True
    market_rng = random.Random()
    market_pruned = 0

    def tick_market(self):
        """Дописує автоматичні угоди, час яких настав. Викликається перед показом цін і перед угодою."""
        if not self.live_market:
            return
        with self.lock:
            now = self.now()
            states = {r["symbol"]: dict(r) for r in self.q("SELECT * FROM market_state")}
            if all(s[0] in states and states[s[0]]["next_at"] > now for s in ASSETS):
                return
            with self.tx():
                assets = {a["symbol"]: dict(a) for a in self.q("SELECT * FROM assets")}
                for symbol, *_ in ASSETS:
                    if symbol in states:
                        states[symbol]["next_at"] = max(states[symbol]["next_at"], now - HISTORY)
                    else:
                        states[symbol] = self.start_asset(assets[symbol], now)
                kinds, old = {s[0]: s[2] for s in ASSETS}, {}

                def day_ago(s, at):  # ціна добу тому з точністю до хвилини, без повторних запитів
                    key = (s, (at - DAY) // 60)
                    if key not in old:
                        old[key] = self.price_before(assets[s], key[1] * 60)
                    return old[key]
                while True:  # активи крокують по черзі в порядку часу, щоб бачити одне одного
                    symbol = min(kinds, key=lambda s: states[s]["next_at"])
                    at = states[symbol]["next_at"]
                    if at > now:
                        break
                    changes = {s: price_of(assets[s]["cash"], assets[s]["units"]) / day_ago(s, at) - 1 for s in kinds}
                    self.step_asset(assets[symbol], states[symbol], mix_pull(changes, kinds).get(symbol), now)
                for symbol in kinds:
                    a, s = assets[symbol], states[symbol]
                    self.q("UPDATE assets SET cash=?, units=? WHERE symbol=?", a["cash"], a["units"], symbol)
                    self.q("INSERT OR REPLACE INTO market_state VALUES(?,?,?,?)",
                           symbol, s["next_at"], s["drift"], s["noise"])
                if now - self.market_pruned >= 3600:
                    self.market_pruned = now
                    self.prune_trades(now - DAY - 3600, 600)
                    self.prune_trades(now - HISTORY - DAY, 3600)

    def start_asset(self, asset, now):
        at = now
        if not self.one("SELECT 1 FROM trades WHERE symbol=?", asset["symbol"]):  # новий актив: одразу з історією
            at = asset["listed_at"] = now - HISTORY
            self.q("UPDATE assets SET listed_at=? WHERE symbol=?", at, asset["symbol"])
        return {"next_at": at, "drift": 0.0, "noise": 0.0}

    def step_asset(self, asset, state, pull, now):
        """Одна автоматична угода. pull: +1 чи -1, якщо актив треба зсунути вгору чи вниз."""
        symbol, kind, rng = asset["symbol"], asset["kind"], self.market_rng
        at, cash, units = state["next_at"], asset["cash"], asset["units"]
        wait = OLD_STEP if now - at > 3600 else rng.randint(*STEP)
        size = rng.uniform(.2, 1.7) * SWING[kind] * TEMPER.get(symbol, 1.0) * math.sqrt(wait / 20)
        up = rng.random() < 1 / (1 + math.exp(size))  # середня ціна після угоди дорівнює ціні до неї
        if pull:
            up, size = pull > 0, size * PUSH
        if state["drift"] + size > BOUND:
            up = False
        elif state["drift"] - size < -BOUND:
            up = True
        if not up:
            size = -size
        wobble = rng.uniform(-1, 1) * noise_of(symbol, kind)
        move = size + wobble - state["noise"]  # коливання замінюється новим, а не накопичується
        new_cash = max(1, round(cash * math.exp(move / 2)))
        new_units = ceil_div(cash * units, new_cash)
        if new_cash != cash and new_units > 0:
            state["drift"] += size
            state["noise"] = wobble
            self.q("INSERT INTO trades(symbol,side,units,amount,fee,price,created) VALUES(?,?,?,?,?,?,?)",
                   symbol, "buy" if new_cash > cash else "sell", abs(new_units - units), abs(new_cash - cash), 0,
                   price_of(new_cash, new_units), at)
            asset["cash"], asset["units"] = new_cash, new_units
        state["next_at"] = at + wait

    def prune_trades(self, before, keep_one_per):
        """Старі автоматичні угоди проріджуються: одна на відрізок часу. Угоди гравців не чіпаємо."""
        self.q("DELETE FROM trades WHERE tg_id IS NULL AND created<? AND id NOT IN "
               "(SELECT max(id) FROM trades WHERE tg_id IS NULL AND created<? GROUP BY symbol, created/?)",
               before, before, keep_one_per)

    def list_assets(self):
        for symbol, name, kind, price, liquidity in ASSETS:
            self.q("INSERT OR IGNORE INTO assets VALUES(?,?,?,?,?,?,?)", symbol, name, kind, price / 100,
                   liquidity, liquidity * UNIT // price, self.now())

    def asset(self, symbol):
        row = self.one("SELECT * FROM assets WHERE symbol=?", symbol if isinstance(symbol, str) else "")
        if not row:
            raise BankError("asset", "Актив не знайдено.", 404)
        return row

    def price_before(self, asset, ts):
        row = self.one("SELECT price FROM trades WHERE symbol=? AND created<=? ORDER BY created DESC, id DESC LIMIT 1",
                       asset["symbol"], ts)
        return row["price"] if row else asset["base_price"]

    def chart(self, symbol, start, step):
        """Остання ціна кожного відрізка часу довжиною step після start."""
        return self.q("SELECT created, price, max(id) FROM trades WHERE symbol=? AND created>? "
                      "GROUP BY (created-?)/? ORDER BY created, 3", symbol, start, start, step)

    def summary(self, asset):
        price, since = price_of(asset["cash"], asset["units"]), self.now() - DAY
        spark = [self.price_before(asset, since + DAY * i // (SPARK - 1)) for i in range(SPARK - 1)] + [price]
        return {"symbol": asset["symbol"], "name": asset["name"], "kind": asset["kind"], "price": price,
                "change": (price / spark[0] - 1) * 100, "spark": spark}

    def holding_view(self, row, asset):
        value = round(row["units"] / UNIT * price_of(asset["cash"], asset["units"]) * 100)
        return {"units": row["units"], "cost": row["cost"], "value": value}

    def market(self, tg_id):
        self.tick_market()
        assets = {a["symbol"]: a for a in self.q("SELECT * FROM assets")}
        mine = {h["symbol"]: self.holding_view(h, assets[h["symbol"]])
                for h in self.q("SELECT * FROM holdings WHERE tg_id=?", tg_id)}
        return {"assets": [self.summary(assets[s[0]]) for s in ASSETS], "holdings": mine, "fee": FEE_PERCENT}

    def asset_details(self, tg_id, symbol, period):
        if period not in RANGES:
            raise BankError("request", "Некоректний запит.")
        self.tick_market()
        asset, now = self.asset(symbol), self.now()
        start = now - RANGES[period] if RANGES[period] else asset["listed_at"]
        start = max(start, asset["listed_at"])
        first, current = self.price_before(asset, start), price_of(asset["cash"], asset["units"])
        rows = self.chart(symbol, start, max(1, (now - start) // CHART_POINTS))
        points = [[start, first]] + [[r["created"], r["price"]] for r in rows] + [[now, current]]
        edge = self.one("SELECT min(price) low, max(price) high FROM trades WHERE symbol=? AND created>?", symbol, start)
        low = min(p for p in (first, current, edge["low"]) if p is not None)
        high = max(p for p in (first, current, edge["high"]) if p is not None)
        stats = self.one("SELECT count(*) n, coalesce(sum(amount),0) volume FROM trades WHERE symbol=? AND created>?",
                         symbol, now - DAY)
        holders = self.one("SELECT count(*) n, coalesce(sum(units),0) units FROM holdings WHERE symbol=?", symbol)
        last = self.q("SELECT side,units,amount,created FROM trades WHERE symbol=? ORDER BY id DESC LIMIT 8", symbol)
        mine = self.one("SELECT * FROM holdings WHERE tg_id=? AND symbol=?", tg_id, symbol)
        return {**self.summary(asset), "points": points, "low": low, "high": high, "volume": stats["volume"],
                "tradeCount": stats["n"], "holders": holders["n"], "held": holders["units"],
                "trades": [dict(t) for t in last], "mine": self.holding_view(mine, asset) if mine else None}

    def trade_quote(self, symbol, side, value):
        self.tick_market()
        q = quote(self.asset(symbol), side, value)
        return {k: q[k] for k in ("receive", "fee", "price", "newPrice")}

    def trade(self, tg_id, symbol, side, value, min_receive, key):
        if not isinstance(key, str) or not 8 <= len(key) <= 64 or type(min_receive) is not int:
            raise BankError("request", "Некоректний запит.")
        with self.lock:
            self.settle()
            same = self.one("SELECT units,amount FROM trades WHERE tg_id=? AND request_key=?", tg_id, key)
            if same:  # повторний запит не виконує угоду вдруге
                return dict(same)
            self.require_usable_card(tg_id)
            self.tick_market()
            with self.tx():
                asset = self.asset(symbol)
                q = quote(asset, side, value)
                if q["receive"] < min_receive:
                    raise BankError("price_moved", "Ціна змінилася. Перевірте новий розрахунок.", 409)
                holding = self.one("SELECT * FROM holdings WHERE tg_id=? AND symbol=?", tg_id, symbol)
                if side == "buy":
                    units, amount = q["receive"], value
                    self.debit(tg_id, amount)
                    self.q("INSERT INTO holdings VALUES(?,?,?,?) ON CONFLICT(tg_id,symbol) DO UPDATE SET "
                           "units=units+excluded.units, cost=cost+excluded.cost", tg_id, symbol, units, amount)
                else:
                    units, amount = value, q["receive"]
                    if not holding or holding["units"] < units:
                        raise BankError("units", "У вас немає стільки цього активу.")
                    if holding["units"] == units:
                        self.q("DELETE FROM holdings WHERE tg_id=? AND symbol=?", tg_id, symbol)
                    else:
                        self.q("UPDATE holdings SET units=units-?, cost=cost-? WHERE tg_id=? AND symbol=?",
                               units, holding["cost"] * units // holding["units"], tg_id, symbol)
                    self.credit(tg_id, amount)
                self.q("UPDATE assets SET cash=?, units=? WHERE symbol=?", q["cash"], q["units"], symbol)
                self.q("INSERT INTO trades(tg_id,symbol,side,units,amount,fee,price,created,request_key) "
                       "VALUES(?,?,?,?,?,?,?,?,?)", tg_id, symbol, side, units, amount, q["fee"], q["newPrice"],
                       self.now(), key)
                me = json.dumps(self.party(tg_id), ensure_ascii=False)
                exchange = json.dumps({"bank": True, "nickname": f"Біржа · {symbol}"}, ensure_ascii=False)
                note = f"{'Купівля' if side == 'buy' else 'Продаж'} {units_text(units)} {symbol}, комісія " \
                       f"{q['fee'] / 100:.2f} €"
                buying = side == "buy"
                self.q("INSERT INTO payments(kind,sender,recipient,amount,note,sender_info,recipient_info,status,created) "
                       "VALUES(?,?,?,?,?,?,?,'done',?)", "trade_" + side, tg_id if buying else None,
                       None if buying else tg_id, amount, note, me if buying else exchange,
                       exchange if buying else me, self.now())
        return {"units": units, "amount": amount}
