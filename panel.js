// Виконується лише після успішного входу. ctx: {root, post, token, lock, exit}
// Увесь текст вставляється тільки як текст (без innerHTML), тож дані клієнтів не можуть виконати код.
"use strict";
const {root, post, token, lock, exit} = ctx;

const style = document.createElement("style");
style.textContent = `
main.p{max-width:520px;margin:0 auto;text-align:left;padding:calc(var(--tg-safe-area-inset-top,0px) + var(--tg-content-safe-area-inset-top,0px) + 14px) 14px 40px}
.p *{box-sizing:border-box}
.p h1{font-size:21px;margin:0}.p h2{font-size:16px;margin:20px 0 8px}
.p p{margin:0}
.p button,.p input,.p textarea{border:0;font:inherit}
.p button{color:#fff;font-weight:700}.p button:disabled{opacity:.5}
.p .muted{color:#8d97ad}.p .small{font-size:13px}
.p .head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:12px}
.p button{width:auto;margin:0;padding:11px 14px;border-radius:13px;font-size:14px;cursor:pointer;background:#1a2234;color:#fff}
.p button.main{background:#0b7dfe}.p button.good{background:#13804a}.p button.bad{background:#b3243a}
.p button.on{background:#0b7dfe}
.p .tabs{display:flex;flex-wrap:wrap;gap:7px;margin-bottom:14px}
.p .tabs button{display:flex;align-items:center;gap:7px}
.p .count{background:#ff5d6c;color:#fff;border-radius:10px;font-size:11.5px;font-weight:800;padding:1px 7px}
.p input,.p textarea{width:100%;margin:0;padding:13px 14px;border:1px solid transparent;border-radius:13px;background:#1a2234;color:#fff;font:inherit;font-size:16px;text-align:left}
.p input:focus,.p textarea:focus{outline:0;border-color:#0b7dfe}
.p textarea{min-height:90px;resize:vertical}
.p form{display:flex;flex-direction:column;gap:9px}
.p .box{background:#101624;border-radius:18px;padding:14px;margin-bottom:10px;display:flex;flex-direction:column;gap:10px}
.p button.box{width:100%;text-align:left;gap:3px}
.p .line{display:flex;justify-content:space-between;gap:14px;padding:7px 0;border-bottom:1px solid #222c42;font-size:14px}
.p .line:last-child{border:0}
.p .line span{color:#8d97ad;flex:none}.p .line b{text-align:right;overflow-wrap:anywhere;min-width:0;user-select:text;-webkit-user-select:text}
.p .text{white-space:pre-wrap;color:inherit;overflow-wrap:anywhere;user-select:text;-webkit-user-select:text}
.p .wrap{overflow-wrap:anywhere}
.p .pair{display:flex;gap:9px}.p .pair button{flex:1}
.p .tag{display:inline-block;border-radius:8px;padding:2px 8px;font-size:12px;font-weight:700;background:#1a2234;margin-left:4px}
.p .tag.good{color:#3ddc84}.p .tag.warn{color:#ffb547}.p .tag.bad{color:#ff5d6c}
.p .msg{border-radius:15px;padding:10px 12px;background:#1a2234;max-width:88%;align-self:flex-start}
.p .msg.staff{background:#0b3f86;align-self:flex-end}
.p .thread{display:flex;flex-direction:column;gap:8px;margin-bottom:12px}
.p summary{cursor:pointer;color:#2a9dff;font-weight:700}
.p .big{font-size:25px;font-weight:800}
.p .error{color:#ff5d6c;font-weight:700;font-size:13.5px}
.p .veil{position:fixed;inset:0;background:#000b;display:grid;place-items:center;padding:18px;z-index:5}
.p .veil .box{color:#fff;width:100%;max-width:400px;margin:0;background:#141c2e}
.p .toast{position:fixed;left:14px;right:14px;bottom:18px;max-width:420px;margin:auto;background:#fff;color:#000d2b;border-radius:15px;padding:13px 16px;font-weight:700;z-index:6}
`;
root.before(style);
root.className = "p";

const TABS = [["money", "Видача коштів"], ["cash", "Поповнення / виводи"], ["support", "Підтримка"], ["loans", "Кредити"], ["cards", "Картки"],
              ["react", "Переактивація"], ["log", "Журнал"]];
const TICKETS = {new: "Нові", accepted: "Прийняті", closed: "Закриті"};
const CASH = {topup: "Поповнення", withdraw: "Виведення"};
let tab = "money", folder = "new", cashKind = "topup", opened = null, counts = {}, queries = {money: "", cards: ""};
let drawn = 0, dead = false, tabsBox, body;

// ---------- дрібниці ----------
function h(tag, cls, ...kids) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (tag === "button") node.type = "button";
  node.append(...kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false && k !== ""));
  return node;
}
const button = (label, cls, run) => { const b = h("button", cls, label); b.onclick = () => run(b); return b; };
const money = c => (c / 100).toLocaleString("uk-UA", {minimumFractionDigits: 2, maximumFractionDigits: 2}) + " €";
const when = t => new Date(t * 1000).toLocaleString("uk-UA", {day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit"});
const day = t => new Date(t * 1000).toLocaleDateString("uk-UA");
const line = (label, value) => h("div", "line", h("span", "", label), h("b", "", String(value)));
const tag = (text, kind) => h("span", "tag " + (kind || ""), text);
const empty = text => h("div", "box muted", text);
const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(18)), b => b.toString(16).padStart(2, "0")).join("");

function toast(text) {
  root.querySelectorAll(".toast").forEach(n => n.remove());
  const note = h("div", "toast", text);
  note.setAttribute("role", "status");
  root.append(note);
  setTimeout(() => note.remove(), 3500);
}

function ask(title, text, {yes = "Так", kind = "main", reason} = {}) {
  return new Promise(done => {
    const field = reason ? h("textarea") : null;
    if (field) { field.maxLength = 200; field.placeholder = reason; }
    const close = value => { veil.remove(); done(value); };
    const veil = h("div", "veil", h("div", "box", h("h2", "", title), h("p", "text", text), field,
      h("div", "pair", button("Скасувати", "", () => close(null)),
                       button(yes, kind, () => close({reason: field ? field.value.trim() : ""})))));
    veil.setAttribute("role", "dialog");
    root.append(veil);
  });
}

function quit(message) {
  if (dead) return;
  dead = true;
  clearInterval(timer);
  lock(message);
}

async function call(action, data) {
  try { return await post("do", {action, ...data}, token); }
  catch (e) {
    if (e.code === "session") quit(e.message);
    throw e;
  }
}

// кнопка вимкнена, поки триває дія; помилка показується повідомленням
async function busy(control, work) {
  control.disabled = true;
  try { await work(); }
  catch (e) { if (!dead) toast(e.message || "Немає з'єднання."); }
  finally { control.disabled = false; }
}

// ---------- клієнт ----------
function cardState(c) {
  const out = [];
  if (c.bankBlocked) out.push(tag("заблокована банком", "bad"));
  if (c.selfBlocked) out.push(tag("заблокована власником", "warn"));
  if (c.expired) out.push(tag("прострочена", "warn"));
  return out.length ? out : [tag("активна", "good")];
}

function clientLines(c) {
  const state = h("div", "line", h("span", "", "Стан картки"), h("b", "", cardState(c)));
  return h("div", "",
    line("Звертання", c.name || "не вказано"),
    line("Roblox", `${c.display} (@${c.username})`),
    line("Roblox ID", c.robloxId),
    line("Telegram", c.tgName + (c.tgUsername ? ` (@${c.tgUsername})` : "")),
    line("Telegram ID", c.tgId),
    line("Картка", c.card.replace(/(.{4})(?=.)/g, "$1 ")),
    line("Діє до", day(c.expires)),
    state,
    c.bankBlocked && c.blockReason ? line("Причина блокування", c.blockReason) : null,
    line("Баланс", money(c.balance)),
    line("У банку з", day(c.registered)),
    line("Кредитів отримано", c.loans.taken),
    line("З них прострочено", c.loans.late),
    line("Борг", money(c.loans.debt)),
    line("Усього поповнено", money(c.cash.in)),
    line("Усього виведено", money(c.cash.out)));
}

const folded = (title, ...kids) => h("details", "", h("summary", "", title), ...kids);

// пошук за юзернеймом або номером картки
function search(name, draw) {
  const field = h("input");
  field.placeholder = "Roblox username або номер картки";
  field.value = queries[name];
  field.autocomplete = "off";
  field.setAttribute("autocapitalize", "off");
  field.spellcheck = false;
  const found = h("div"), go = h("button", "main", "Знайти");
  go.type = "submit";
  const run = () => busy(go, async () => {
    queries[name] = field.value.trim();
    found.replaceChildren();
    if (!queries[name]) return;
    try {
      const r = await call("find", {query: queries[name]});
      found.replaceChildren(...r.clients.map(draw));
    } catch (e) { found.replaceChildren(empty(e.message)); }
  });
  const form = h("form", "box", field, go);
  form.onsubmit = e => { e.preventDefault(); run(); };
  field.oninput = () => found.replaceChildren();  // щоб дія не пішла не тому клієнту
  body.append(form, found);
  if (queries[name]) run();
}

// ---------- розділи ----------
function grantBox(c) {
  const box = h("div", "box"), sum = h("input"), note = h("input"), go = h("button", "main", "Видати кошти");
  sum.placeholder = "Сума, € (наприклад 500 або 99,50)"; sum.inputMode = "decimal"; sum.autocomplete = "off";
  note.placeholder = "Коментар (побачить клієнт, необов'язково)"; note.maxLength = 100;
  go.type = "submit";
  let key = null;
  sum.oninput = note.oninput = () => { key = null; };
  const form = h("form", "", sum, note, go);
  form.onsubmit = e => {
    e.preventDefault();
    busy(go, async () => {
      const m = /^(\d{1,9})(?:[.,](\d{1,2}))?$/.exec(sum.value.replace(/\s/g, ""));
      const cents = m ? Number(m[1]) * 100 + Number((m[2] || "").padEnd(2, "0")) : 0;
      if (!cents) throw new Error("Введіть суму, наприклад 500 або 99,50.");
      if (!await ask("Видати кошти?", `${money(cents)}\nОтримувач: ${c.display} (@${c.username})\nКартка •••• ${c.card.slice(-4)}`, {yes: "Видати", kind: "good"})) return;
      key = key || newKey();  // той самий ключ при повторі: гроші не видаються двічі
      const r = await call("grant", {tgId: c.tgId, robloxId: c.robloxId, amount: cents, note: note.value, key});
      toast(`Видано ${money(cents)}. Новий баланс: ${money(r.client.balance)}`);
      box.replaceWith(grantBox(r.client));
    });
  };
  box.append(clientLines(c), form);
  return box;
}

function blockBox(c) {
  const box = h("div", "box");
  const apply = (control, blocked) => busy(control, async () => {
    const answer = await ask(blocked ? "Заблокувати картку?" : "Розблокувати картку?", `${c.display} (@${c.username})\nКартка •••• ${c.card.slice(-4)}`,
      blocked ? {yes: "Заблокувати", kind: "bad", reason: "Причина (побачить клієнт, необов'язково)"} : {yes: "Розблокувати", kind: "good"});
    if (!answer) return;
    const r = await call("block", {tgId: c.tgId, blocked, reason: answer.reason});
    toast(blocked ? "Картку заблоковано." : "Картку розблоковано.");
    box.replaceWith(blockBox(r.client));
  });
  box.append(clientLines(c), h("div", "pair",
    c.bankBlocked ? null : button("Заблокувати", "bad", b => apply(b, true)),
    c.bankBlocked || c.selfBlocked ? button("Розблокувати", "good", b => apply(b, false)) : null));
  return box;
}

async function support(current) {
  if (opened) return ticket(current);
  const chips = h("div", "tabs", Object.entries(TICKETS).map(([key, label]) =>
    button(label, key === folder ? "on" : "", () => { folder = key; draw(); })));
  const r = await call("tickets", {status: folder});
  if (current !== drawn) return;
  body.replaceChildren(chips, ...(r.tickets.length ? r.tickets.map(t =>
    button([h("span", "muted small", `№${t.id} · ${t.category} · ${when(t.created)}`), h("b", "wrap", t.title),
            h("span", "small wrap", `${t.name} (@${t.username})`, t.waiting ? tag("чекає на відповідь", "warn") : null)],
           "box", () => { opened = t.id; draw(); })) : [empty("Тут порожньо.")]));
}

async function ticket(current, ready) {
  const r = ready || await call("ticket", {id: opened});
  if (current !== drawn) return;
  const t = r.ticket, c = r.client;
  const act = (control, action, data) => busy(control, async () => {
    const next = await call(action, {id: t.id, ...data});
    if (current === drawn) ticket(current, next);
    refreshCounts();
  });
  const message = (staff, text, time) => h("div", "msg" + (staff ? " staff" : ""),
    h("div", "muted small", `${staff ? "Банк" : c.display} · ${when(time)}`), h("div", "text", text));
  const actions = [];
  if (t.status !== "closed") {
    const field = h("textarea"), send = h("button", "main", "Відповісти");
    field.placeholder = "Ваша відповідь"; field.maxLength = 1000; send.type = "submit";
    const form = h("form", "box", field, send);
    form.onsubmit = e => { e.preventDefault(); if (field.value.trim()) act(send, "ticket_reply", {text: field.value}); };
    actions.push(form, h("div", "pair",
      t.status === "new" ? button("Прийняти", "good", b => act(b, "ticket_accept")) : null,
      button("Закрити звернення", "bad", async b => {
        if (await ask("Закрити звернення?", `№${t.id}: ${t.title}`, {yes: "Закрити", kind: "bad"})) act(b, "ticket_close");
      })));
  }
  const status = {new: ["нове", "warn"], accepted: ["прийняте", "good"], closed: ["закрите", ""]}[t.status];
  body.replaceChildren(
    h("div", "pair", button("‹ До списку", "", () => { opened = null; draw(); }), button("Оновити", "", () => draw())),
    h("h2", "wrap", `№${t.id} · ${t.title}`), h("p", "muted small", t.category, tag(...status)),
    h("div", "box", folded("Дані клієнта", clientLines(c))),
    h("div", "thread", message(false, t.body, t.created), t.replies.map(m => message(m.staff, m.text, m.created))),
    ...actions);
}

function decision(kind, item, title, text) {
  const act = (control, approve) => busy(control, async () => {
    const answer = await ask(approve ? `Схвалити ${title}?` : `Відхилити ${title}?`, text,
      approve ? {yes: "Схвалити", kind: "good"} : {yes: "Відхилити", kind: "bad", reason: "Причина (побачить клієнт, необов'язково)"});
    if (!answer) return;
    await call(kind, {id: item.id, approve, reason: answer.reason});
    toast(approve ? "Схвалено." : "Відхилено.");
    draw();
    refreshCounts();
  });
  return h("div", "pair", button("Відхилити", "bad", b => act(b, false)), button("Схвалити", "good", b => act(b, true)));
}

async function loans(current) {
  const r = await call("loans");
  if (current !== drawn) return;
  const pending = r.pending.map(l => {
    const c = l.client, d = l.details;
    return h("div", "box",
      h("div", "", h("div", "muted small", `Заявка №${l.id} · ${when(l.issued)}`), h("div", "big", money(l.amount)),
        h("div", "wrap", `${c.display} (@${c.username})`)),
      h("div", "", line("Строк", `${l.days} дн.`), line("Ставка", `${l.rate}%`), line("Відсотки", money(l.interest)),
        line("До повернення", money(l.total)), line("Персонаж", d.name), line("Робота", d.job),
        line("Дохід на місяць", money(d.income))),
      h("div", "", h("div", "muted small", "Мета кредиту"), h("div", "text", d.purpose)),
      folded("Усі дані клієнта", clientLines(c)),
      c.expired || c.bankBlocked || c.selfBlocked ? h("p", "error", "Картка неактивна: схвалити поки не вийде.") : null,
      decision("loan", l, "кредит", `${money(l.amount)} для ${c.display} (@${c.username}).\nПісля схвалення гроші одразу надійдуть на картку.`));
  });
  const history = r.history.map(l => h("div", "box",
    h("div", "wrap", h("b", "", `№${l.id} · ${money(l.amount)}`),
      l.status === "rejected" ? tag("відхилено", "bad") : l.closed ? tag("повернено", "good") : l.overdue ? tag("прострочено", "bad") : tag("видано", "warn")),
    h("div", "muted small wrap", `${l.client.display} (@${l.client.username})` +
      (l.status === "rejected" ? (l.reason ? ` · ${l.reason}` : "") : ` · борг ${money(l.left)} · до ${day(l.due)}`))));
  body.replaceChildren(...(pending.length ? pending : [empty("Нових заявок на кредит немає.")]),
    ...(history.length ? [h("h2", "", "Історія"), ...history] : []));
}

// поповнення та виведення
function cashDecision(x, payee) {
  const c = x.client, out = x.kind === "withdraw";
  const act = (control, approve) => busy(control, async () => {
    const answer = await ask(
      approve ? (out ? "Гроші вже надіслано?" : "Зарахувати на картку?") : `Відхилити ${out ? "виведення" : "поповнення"}?`,
      approve ? (out ? `Натискайте лише після того, як надіслали ${money(x.amount)} у грі на @${x.username}.`
                     : `Перевірте, що ${money(x.amount)} від @${x.username} справді прийшли на ${payee}. Після підтвердження гроші одразу з'являться на картці.`)
              : (out ? `${money(x.amount)} повернуться на картку @${c.username}.` : `${money(x.amount)} для @${c.username} не буде зараховано.`),
      approve ? {yes: out ? "Так, надіслано" : "Зарахувати", kind: "good"}
              : {yes: "Відхилити", kind: "bad", reason: "Причина (побачить клієнт, необов'язково)"});
    if (!answer) return;
    await call("cash_decide", {id: x.id, approve, reason: answer.reason});
    toast(approve ? (out ? "Виведення виконано." : "Гроші зараховано.") : "Відхилено.");
    draw();
    refreshCounts();
  });
  return h("div", "pair", button("Відхилити", "bad", b => act(b, false)),
    button(out ? "Гроші надіслано" : "Зарахувати", "good", b => act(b, true)));
}

function copyName(name) {
  return button("Скопіювати username", "", async () => {
    try { await navigator.clipboard.writeText(name); toast("Скопійовано"); }
    catch (e) { toast("Не вдалося скопіювати: " + name); }
  });
}

async function cashRequests(current) {
  const r = await call("cash");
  if (current !== drawn) return;
  const chips = h("div", "tabs", Object.entries(CASH).map(([key, label]) => {
    const n = r.pending.filter(x => x.kind === key).length;
    return button([label, n ? h("span", "count", String(n)) : null], key === cashKind ? "on" : "", () => { cashKind = key; draw(); });
  }));
  const pending = r.pending.filter(x => x.kind === cashKind).map(x => {
    const c = x.client, out = x.kind === "withdraw";
    return h("div", "box",
      h("div", "", h("div", "muted small", `Заявка №${x.id} · ${when(x.created)}`), h("div", "big", money(x.amount)),
        h("div", "wrap", `${c.display} (@${c.username})`)),
      h("div", "", out ? line("Надішліть у грі на", `@${x.username}`) : line("Клієнт надсилає на", r.payee),
        out ? line("Строк", `до ${when(x.created + 48 * 3600)}`) : line("Строк", `до ${when(x.created + 24 * 3600)}`),
        out ? line("Баланс після списання", money(c.balance)) : line("Скриншотів у боті", x.shots)),
      !out && !x.shots ? h("p", "error", "Скриншот переказу ще не надходив.") : null,
      c.loans.debt ? h("p", "error", `У клієнта борг за кредитом: ${money(c.loans.debt)}.`) : null,
      c.bankBlocked ? h("p", "error", "Картка клієнта заблокована банком.") : null,
      out ? copyName(x.username) : null,
      folded("Усі дані клієнта", clientLines(c)),
      cashDecision(x, r.payee));
  });
  const history = r.history.filter(x => x.kind === cashKind).map(x => h("div", "box",
    h("div", "wrap", h("b", "", `№${x.id} · ${money(x.amount)}`),
      x.status === "done" ? tag(x.kind === "topup" ? "зараховано" : "виконано", "good")
        : x.status === "rejected" ? tag("відхилено", "bad") : tag("скасовано клієнтом", "")),
    h("div", "muted small wrap", `${x.client.display} (@${x.client.username}) · ${when(x.decided)}` + (x.reason ? ` · ${x.reason}` : ""))));
  body.replaceChildren(chips, ...(pending.length ? pending : [empty(cashKind === "topup" ? "Нових заявок на поповнення немає." : "Нових заявок на виведення немає.")]),
    ...(history.length ? [h("h2", "", "Історія"), ...history] : []));
}

async function reactivations(current) {
  const r = await call("reactivations");
  if (current !== drawn) return;
  const pending = r.pending.map(x => {
    const c = x.client;
    return h("div", "box",
      h("div", "", h("div", "muted small", `Заявка №${x.id} · ${when(x.created)}`), h("b", "wrap", `${c.display} (@${c.username})`)),
      clientLines(c),
      decision("reactivation", x, "переактивацію", `${c.display} (@${c.username})\nКартка •••• ${c.card.slice(-4)}. Після схвалення вона діятиме ще 3 місяці з новим CVV.`));
  });
  const history = r.history.map(x => h("div", "box",
    h("div", "wrap", h("b", "", `№${x.id} · @${x.client.username}`),
      x.status === "approved" ? tag("переактивовано", "good") : tag("відмовлено", "bad")),
    h("div", "muted small wrap", when(x.decided) + (x.reason ? ` · ${x.reason}` : ""))));
  body.replaceChildren(...(pending.length ? pending : [empty("Заявок на переактивацію немає.")]),
    ...(history.length ? [h("h2", "", "Історія"), ...history] : []));
}

async function journal(current) {
  const r = await call("summary");
  if (current !== drawn) return;
  body.replaceChildren(h("div", "box", line("Клієнтів у банку", r.clients)), h("h2", "", "Останні дії"),
    h("div", "box", r.log.map(x => h("div", "", h("div", "muted small", when(x.created)), h("div", "text", x.text)))));
}

// ---------- каркас ----------
function badges() {
  const numbers = {cash: counts.cash, support: counts.tickets + counts.waiting, loans: counts.loans, react: counts.reactivations};
  tabsBox.replaceChildren(...TABS.map(([key, label]) =>
    button([label, numbers[key] ? h("span", "count", String(numbers[key])) : null], key === tab ? "on" : "",
           () => { tab = key; opened = null; draw(); })));
}

async function draw() {
  const current = ++drawn;
  badges();
  body.replaceChildren(h("p", "muted", "Завантаження…"));
  try {
    if (tab === "money" || tab === "cards") {
      body.replaceChildren();
      search(tab, tab === "money" ? grantBox : blockBox);
    } else {
      await {cash: cashRequests, support, loans, react: reactivations, log: journal}[tab](current);
    }
  } catch (e) {
    if (current === drawn && !dead) body.replaceChildren(empty(e.message || "Немає з'єднання."), button("Повторити", "main", draw));
  }
}

async function refreshCounts() {
  if (!root.isConnected) { dead = true; clearInterval(timer); }  // застосунок заблокувався
  if (dead) return;
  try {
    const next = await post("watch", {}, token);
    const changed = ["cash", "tickets", "waiting", "loans", "reactivations"].filter(k => next[k] !== counts[k]);
    const first = counts.tickets === undefined;
    counts = next;
    badges();
    // список оновлюємо сам, лише якщо власник нічого не вводить і не читає звернення
    const related = {cash: ["cash"], support: ["tickets", "waiting"], loans: ["loans"], react: ["reactivations"]}[tab] || [];
    const typing = root.querySelector(".veil") || [...root.querySelectorAll("textarea")].some(n => n.value) || root.querySelector("details[open]");
    if (!first && !opened && !typing && related.some(k => changed.includes(k))) draw();
  } catch (e) {
    if (e.code === "session") quit(e.message);
  }
}

tabsBox = h("div", "tabs");
body = h("div");
root.replaceChildren(
  h("div", "head", h("h1", "", "Керування банком"),
    button("Вийти", "", b => busy(b, async () => { await post("close", {}, token); dead = true; clearInterval(timer); exit(); }))),
  tabsBox, body);
counts = {};
const timer = setInterval(() => { if (!document.hidden) refreshCounts(); }, 8000);
draw();
refreshCounts();
