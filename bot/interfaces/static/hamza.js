// The Hamza desk. Everything shown comes from the running bot; text from the AI is only ever set as text.
const $ = (id) => document.getElementById(id);
let csrf = "";
let busy = false;
let shown = "";
let asking = false;
let stuck = false;

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v);
  }
  el.append(...children.filter((c) => c !== null && c !== undefined));
  return el;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(data.detail || "That did not work."), { status: res.status });
  return data;
}

const num = (v, digits = 2) => Number(v).toLocaleString("en-US", { maximumFractionDigits: digits });
const price = (v) => num(v, Math.abs(Number(v)) < 10 ? 5 : 2);
function signed(v, currency) {
  if (v === null || v === undefined) return "not priced";
  const n = Number(v);
  const amount = Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `${n < 0 ? "−" : "+"}${amount} ${currency}`;
}

const when = (at) => new Date(at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
const symbol = (key) => key.split(":").pop();
const empty = (title, text, ...extra) => h("div", { class: "empty" }, h("strong", {}, title), h("span", {}, text), ...extra);

// redraw a list only when it changed, so it does not jump while being read
const drawn = new Map();
function fill(id, data, build) {
  const key = JSON.stringify(data);
  if (drawn.get(id) === key) return;
  drawn.set(id, key);
  $(id).replaceChildren(...build());
}

function code() {
  return h("input", {
    class: "code", type: "text", inputmode: "numeric", autocomplete: "one-time-code",
    maxlength: "6", placeholder: "6-digit code", "aria-label": "Authenticator code",
  });
}

async function act(path, body) {
  if (busy) return;
  busy = true;
  $("error").textContent = "";
  try { await api(path, body); } catch (e) { $("error").textContent = e.message; }
  busy = false;
  shown = "";
  refresh();
}

// The big switch. OFF goes through even while another request is running.
async function turnOff() {
  $("error").textContent = "";
  try { await api("/api/hamza/off", {}); } catch (e) { $("error").textContent = `${e.message} Use Kill now.`; }
  shown = "";
  refresh();
}

// A real-money trade that only a person can send.
function approval(t) {
  const field = code();
  const level = (name, value) => h("div", {}, h("dt", {}, name), h("dd", {}, value));
  const answer = (path, body) => act(path, { id: t.id, ...body() });
  return h("div", { class: "approval", role: "group", "aria-label": "Trade waiting for your approval" },
    h("h2", {}, "Waiting for your approval"),
    h("p", { class: "order" }, `${t.side === "buy" ? "Buy" : "Sell"} ${num(t.quantity, 8)} ${symbol(t.instrument)}`),
    h("dl", { class: "levels" }, level("Entry", price(t.entry)), level("Stop", price(t.stop)),
      level("Target", price(t.target)), level(`At risk ${t.currency}`, num(t.risk))),
    h("p", {}, t.reason),
    h("p", { class: "fine" }, `Real money. From ${t.model}. Expires at ${when(t.expires_at)}.`),
    field,
    h("div", { class: "answer" },
      h("button", { type: "button", class: "skip", onclick: () => answer("/api/hamza/skip", () => ({})) }, "Skip"),
      h("button", { type: "button", class: "send", onclick: () => answer("/api/hamza/approve", () => ({ code: field.value })) }, "Approve")));
}

function panel(d) {
  const live = d.mode === "live";
  const state = d.blocked ? "blocked" : d.on ? "on" : d.needs_arming ? "arm" : "off";
  const key = `${state}:${d.mode}:${d.blocked}:${d.brain}:${d.waiting?.id}`;
  if (shown === key) return;  // keep a half-typed code on screen
  shown = key;
  const money = live ? "real money" : "practice money";
  const asks = live && d.live_approval === "each_trade";  // each real-money trade waits for a person
  const rules = `Stops for the day at a ${d.daily_loss_limit_pct}% loss or after ${d.max_losses_in_a_row} losses in a row. The Risk Engine can veto any trade.`;
  // one control for both states: the lit side is where the desk is now
  const side = (name, lit, press) => h("button", { type: "button", class: `switch ${name.toLowerCase()}`, "aria-pressed": String(lit), onclick: press }, name);
  const field = state === "arm" ? code() : null;
  const pressOn = () => { if (d.on) return; if (field) act("/api/hamza/arm", { code: field.value }); else act("/api/hamza/on", {}); };
  const on = side("ON", d.on, pressOn);
  on.disabled = state === "blocked";
  const control = h("div", { class: "toggle", role: "group", "aria-label": "Auto trading" },
    side("OFF", !d.on, () => { if (d.on) turnOff(); }), on);
  const head = h("p", { class: "status" }, h("span", { class: d.on ? "lamp lit" : "lamp", "aria-hidden": "true" }),
    d.on ? "Auto trading is ON" : "Auto trading is OFF");
  const parts = [head, control];
  if (state === "blocked") {
    parts.push(h("p", { class: "muted" }, `It cannot be switched on: ${d.blocked}.`), h("a", { href: "/" }, "Open the main dashboard"));
  } else if (state === "on" && d.waiting) {
    parts.push(approval(d.waiting));
  } else if (state === "on") {
    const how = asks ? "and asking you before each real-money trade" : `and trading ${money} on its own`;
    parts.push(h("p", { class: "muted" }, `Looking at ${d.instruments.map(symbol).join(", ")} every ${d.every_minutes} minutes ${how}. ${rules}`),
      h("p", { class: "fine" }, "OFF stops new trades at once. Open positions keep their stops and targets."));
  } else if (state === "arm") {
    const lets = asks ? "ON lets the AI look for real-money trades. Each one waits here until you approve it."
      : "ON lets the AI trade real money without asking you each time.";
    parts.splice(1, 0, h("p", { class: "money" }, `${lets} ${rules} Open positions and price gaps can lose more than that.`), field);
    parts.push(h("p", { class: "fine" }, "Type your authenticator code, then press ON."));
  } else {
    const what = asks ? "the AI finds real-money trades and you approve each one" : `the AI trades ${money} on its own`;
    parts.push(h("p", { class: "muted" }, `When ON, ${what}. ${rules}`));
  }
  $("trade").replaceChildren(...parts);
}

function models(d) {
  fill("models", [d.brain, d.brains, d.on], () => d.brains.map((b) => {
    const picked = b.key === d.brain;
    const note = !b.available ? b.missing : picked ? b.model : d.on ? "Turn OFF to change" : b.model;
    const button = h("button", { type: "button", role: "radio", "aria-checked": String(picked) }, h("b", {}, b.label), h("small", {}, note));
    button.disabled = !b.available || (d.on && !picked);
    button.addEventListener("click", () => { if (!picked) act("/api/hamza/brain", { brain: b.key }); });
    return button;
  }));
}

function bar(id, part, whole) {
  const pct = whole > 0 ? Math.min(100, (part / whole) * 100) : 0;
  $(id).value = pct;
  $(id).classList.toggle("high", pct >= 80);
}

function money(id, value) {
  $(id).classList.toggle("loss", value !== null && Number(value) < 0);
}

function stats(d, pnl) {
  const equity = pnl.equity === null ? null : Number(pnl.equity);
  $("equity").textContent = equity === null ? "unavailable" : `${num(equity)}`;
  $("equity-sub").textContent = equity === null ? "The broker did not answer." : `${pnl.currency}${pnl.partial ? ", not every account answered" : ""}`;
  const total = d.open_pnl === null ? null : Number(pnl.realized_today) + Number(d.open_pnl);
  $("total").textContent = signed(total, d.currency);
  money("total", total);
  $("closed").textContent = `closed ${signed(pnl.realized_today, d.currency).replace(` ${d.currency}`, "")}`;
  $("open").textContent = `open ${signed(d.open_pnl, d.currency).replace(` ${d.currency}`, "")}`;

  const limit = Number(d.engine_daily_loss_pct);
  const start = d.day_start_equity === null ? null : Number(d.day_start_equity);
  if (start && equity !== null && !pnl.partial) {
    const lost = Math.max(0, ((start - equity) / start) * 100);
    $("risk").textContent = `${num(lost)}% of ${num(limit)}%`;
    bar("risk-bar", lost, limit);
    $("risk-sub").textContent = `Stops at ${num((start * limit) / 100)} ${d.currency} down`;
  } else {
    $("risk").textContent = `0 of ${num(limit)}%`;
    if (equity === null || pnl.partial) $("risk").textContent = "unavailable";
    bar("risk-bar", 0, limit);
    $("risk-sub").textContent = equity === null || pnl.partial ? "Needs every account's equity" : "No loss counted yet";
  }

  const u = d.usage;
  const free = u.kind === "requests";
  $("use-title").textContent = free ? "Free requests today" : "AI spend today";
  $("use").textContent = free ? `${u.used} of ~${u.limit}` : `$${Number(u.used).toFixed(2)} of $${num(u.limit)}`;
  bar("use-bar", Number(u.used), Number(u.limit));
  $("use-sub").textContent = !free ? "New looks stop at 80%"
    : u.refused ? "Used up. No new trades."
    : `${u.chat} chat, limit estimated`;
}

function positions(d) {
  fill("positions", d.positions, () => {
    if (!d.positions.length) return [empty("No open positions", "A position appears here as soon as an order fills, with its stop.")];
    const rows = d.positions.map((p) => h("tr", {},
      h("td", {}, symbol(p.instrument), h("small", {}, Number(p.quantity) > 0 ? "long" : "short")),
      h("td", {}, num(Math.abs(Number(p.quantity)), 8)),
      h("td", {}, price(p.avg_price)),
      h("td", {}, p.stop_price === null ? "none" : price(p.stop_price)),
      h("td", { class: p.pnl !== null && Number(p.pnl) < 0 ? "loss" : "" }, signed(p.pnl, d.currency).replace(` ${d.currency}`, ""))));
    return [h("table", {}, h("thead", {}, h("tr", {}, ...["Symbol", "Size", "Entry", "Stop", `Result ${d.currency}`].map((t) => h("th", { scope: "col" }, t)))), h("tbody", {}, ...rows))];
  });
}

function entry(f) {
  const t = f.trade;
  const title = t ? `${t.side === "buy" ? "Bought" : "Sold"} ${num(t.quantity, 8)} ${symbol(t.instrument)}` : f.who;
  const meta = h("div", { class: "meta" }, h("time", { class: "num" }, when(f.at)), h("b", {}, title),
    f.model ? h("span", { class: "model" }, f.model) : null);
  if (!t) return h("li", {}, meta, h("p", {}, f.model ? f.text.replace(` (${f.model})`, "") : f.text));
  const level = (name, value) => h("div", {}, h("dt", {}, name), h("dd", {}, value));
  return h("li", {}, meta,
    h("dl", { class: "levels" }, level("Entry", price(t.entry)), level("Stop", price(t.stop)), level("Target", price(t.target)), level(`At risk ${t.currency}`, num(t.risk))),
    h("p", {}, t.reason), h("p", { class: "fine" }, `Order ${t.outcome}.`));
}

function feed(d) {
  fill("feed", d.feed, () => d.feed.length ? d.feed.map(entry) : [h("li", {}, empty("No trades yet",
    "Every look, trade and veto shows here with the model that made it. The feed starts again when the bot restarts."))]);
}

const SUGGESTIONS = ["Why did you take the last trade?", "What would make you exit?", "What do you see in the market now?"];

function chat(d) {
  const model = d.brains.find((b) => b.key === d.brain);
  $("chat-note").textContent = d.usage.kind === "requests"
    ? "Chat cannot trade or change limits. On the free tier Google may read what you type, so leave out personal details."
    : "Chat cannot trade or change limits. Each answer costs a little of the daily AI budget.";
  if (asking) return;
  fill("chat", [d.chat, model.available], () => d.chat.length ? d.chat.map((m) => h("li", { class: m.who === "You" ? "you" : "" },
    m.model ? h("div", { class: "meta" }, h("time", { class: "num" }, when(m.at)), h("span", { class: "model" }, m.model)) : null,
    h("p", {}, m.text))) : [h("li", {}, empty("Ask about a trade", "The agent answers from the positions, the feed and current prices.",
      ...SUGGESTIONS.map((q) => h("button", { type: "button", onclick: () => ask(q) }, q))))]);
  $("chat").scrollTop = $("chat").scrollHeight;
}

async function ask(text) {
  if (asking || !text.trim()) return;
  asking = true;
  $("send").disabled = true;
  $("chat-error").textContent = "";
  drawn.delete("chat");
  $("chat").replaceChildren(h("li", { class: "you" }, h("p", {}, text)), h("li", { class: "muted" }, "Thinking…"));
  try {
    await api("/api/hamza/chat", { text });
    $("question").value = "";
  } catch (e) {
    $("chat-error").textContent = e.message;
    $("question").value = text;
  }
  asking = false;
  $("send").disabled = false;
  refresh();
}

function draw(d, pnl) {
  const stopped = d.kill_switch !== "armed";
  $("desk").classList.remove("loading");
  $("mode").textContent = stopped ? "Stopped" : d.mode === "paper" ? "Paper mode" : "Live mode";
  $("mode").classList.toggle("stopped", stopped);
  $("mode").classList.toggle("live", d.mode === "live");
  $("updated").textContent = when(new Date());
  $("disarm").hidden = !d.armed;
  $("foot").textContent = d.mode === "live"
    ? "Real money. You can lose it. Profit is never guaranteed."
    : "Practice money only. Profit is never guaranteed.";
  stats(d, pnl);
  panel(d);
  models(d);
  $("models-box").hidden = false;
  $("count").textContent = String(d.positions.length);
  positions(d);
  feed(d);
  chat(d);
}

// Sign-in, set-up and connection problems replace the switch; nothing old is left looking current.
function fail(title, text, ...extra) {
  shown = "";
  drawn.clear();
  $("desk").classList.add("loading");
  $("mode").textContent = title;
  $("updated").textContent = "";
  for (const id of ["equity", "total", "risk", "use"]) $(id).textContent = "…";
  for (const id of ["equity-sub", "closed", "open", "risk-sub", "use-sub"]) $(id).textContent = "";
  for (const id of ["risk-bar", "use-bar"]) $(id).value = 0;
  for (const id of ["positions", "feed", "chat"]) $(id).replaceChildren();
  $("models-box").hidden = true;
  $("trade").replaceChildren(empty(title, text, ...extra));
}

async function refresh() {
  if (stuck) return;  // a failed Kill stays on screen until the page is reloaded
  try {
    const session = await api("/api/session");
    if (!session.authenticated) throw Object.assign(new Error("Sign in first."), { status: 401 });
    csrf = session.csrf;
    const [desk, pnl] = await Promise.all([api("/api/hamza"), api("/api/pnl")]);
    draw(desk, pnl);
  } catch (e) {
    if (e.status === 429 && drawn.size) return;  // busy for a moment: keep the screen, the next round tries again
    if (e.status === 401) fail("Sign in first", "Sign in on the main dashboard, then come back here.", h("a", { href: "/" }, "Sign in"));
    else if (e.status === 501) fail("Not set up", "Choose the AI brain that will suggest trades.", h("a", { href: "/brain" }, "Choose your AI brain"));
    else fail("Not connected", e.status ? e.message : "The bot is not answering. Trying again every few seconds.");
  }
}

for (const tab of document.querySelectorAll("[role=tab]")) {
  tab.addEventListener("click", () => {
    for (const other of document.querySelectorAll("[role=tab]")) other.setAttribute("aria-selected", String(other === tab));
    for (const pane of document.querySelectorAll(".pane")) pane.classList.toggle("on", pane.id === tab.dataset.pane);
  });
}
$("ask").addEventListener("submit", (event) => { event.preventDefault(); ask($("question").value); });
$("disarm").addEventListener("click", async () => {
  try { await api("/api/hamza/disarm", {}); } catch (e) { $("error").textContent = `Could not turn it off. ${e.message} Use Kill.`; return; }
  refresh();
});
$("kill").addEventListener("click", () => $("sheet").showModal());
for (const choice of document.querySelectorAll("[data-kill]")) {
  choice.addEventListener("click", async () => {
    $("sheet").close();
    if (!choice.dataset.kill) return;
    try {
      await api("/api/kill", { scope: "all", action: choice.dataset.kill, reason: "Kill on the desk screen" });
    } catch (e) {
      fail("Kill did not go through", `${e.message} Use the main dashboard or \`bot kill\` now.`, h("a", { href: "/" }, "Open the main dashboard"));
      stuck = true;
      return;
    }
    stuck = false;
    shown = "";
    refresh();
  });
}
refresh();
setInterval(refresh, 4000);
