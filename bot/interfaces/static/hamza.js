// The Hamza desk. Everything shown comes from the running bot; text from the AI is only ever set as text.
const $ = (id) => document.getElementById(id);
let csrf = "";
let busy = false;
let shown = "";
let live = false;
// one field, kept across redraws so a half-typed code is not wiped
let codeField = null;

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

function code() {
  if (!codeField) {
    codeField = h("input", {
      class: "code", type: "text", inputmode: "numeric", autocomplete: "one-time-code",
      maxlength: "6", placeholder: "6-digit code", "aria-label": "Authenticator code",
    });
  }
  return codeField;
}
const typing = () => codeField && codeField.isConnected && (codeField.value || document.activeElement === codeField);

function arming(d) {
  if (shown === "arm") return;
  codeField = null;
  message("Live trading is off",
    `Arming lets you approve real-money trades until the day ends. The daily loss limit is ${d.daily_loss_limit_pct}%: it stops new trades, but open positions and price gaps can lose more.`,
    code(), h("button", { type: "button", class: "primary", onclick: arm }, "Arm live trading"));
  shown = "arm";
}

async function arm() {
  if (busy) return;
  busy = true;
  try { await api("/api/hamza/arm", { code: code().value }); } catch (e) { message("Not armed", e.message); setTimeout(() => { busy = false; refresh(); }, 4000); return; }
  codeField = null;
  busy = false;
  refresh();
}

function message(title, text, ...extra) {
  shown = "";
  $("trade").replaceChildren(h("div", { class: "empty" }, h("strong", {}, title), h("span", { class: "muted" }, text), ...extra));
}

function proposal(p) {
  if (shown === `${p.id}:${p.last}` || (shown.startsWith(`${p.id}:`) && typing())) return;
  if (!shown.startsWith(`${p.id}:`)) codeField = null;
  shown = `${p.id}:${p.last}`;
  const [entry, stop, target] = [p.entry, p.stop, p.target].map(Number);
  const at = (v) => Math.min(100, Math.max(0, ((v - stop) / (target - stop)) * 100));
  const risk = h("span", { class: "risk" });
  risk.style.width = `${at(entry)}%`;
  const now = p.last === null ? null : h("img", { class: "now", src: "/static/logo.svg", alt: "" });
  if (now) now.style.left = `${at(Number(p.last))}%`;
  const cell = (label, value, note) => h("div", {}, label, h("b", {}, price(value)), note || "");
  $("trade").replaceChildren(
    h("div", { class: "head" },
      h("span", { class: "sym" }, p.instrument.split(":").pop()),
      h("span", { class: "side" }, p.side === "buy" ? "Buy (long)" : "Sell (short)"),
      h("span", { class: "rr" }, `Reward ${num((target - entry) / (entry - stop), 1)} times the risk`)),
    h("p", { class: "reason" }, p.reason),
    h("div", { class: "ladder" }, now, h("div", { class: "bar" }, risk, h("span", { class: "reward" })),
      h("div", { class: "legend" }, cell("Stop", stop), cell("Entry", entry, p.last === null ? "" : `now ${price(p.last)}`), cell("Target", target))),
    h("p", { class: "verdict" }, h("b", {}, "✓ Risk Engine passed it. "),
      `Size ${num(p.quantity, 8)}. Loss at the stop about ${num(p.risk_at_stop)} ${p.currency}, more if the price gaps past it.`),
    live ? h("p", { class: "money" }, "Real money. Enter your authenticator code to send this one trade.", code()) : null,
    h("div", { class: "actions" },
      h("button", { type: "button", class: "skip", onclick: () => answer("skip", p.id) }, "Skip"),
      h("button", { type: "button", class: "approve", onclick: () => answer("approve", p.id) }, live ? "Approve live trade" : "Approve paper trade")));
}

async function answer(what, id) {
  if (busy) return;
  busy = true;
  for (const b of $("trade").querySelectorAll("button")) b.disabled = true;
  try {
    const body = { idea_id: id };
    if (what === "approve" && live) body.code = code().value;
    const result = await api(`/api/hamza/${what}`, body);
    message(what === "approve" ? (live ? "Sent to your broker" : "Sent to paper") : "Skipped", what === "approve" ? result.summary : "Nothing was opened.");
  } catch (e) {
    message("Not sent", e.message);
  }
  codeField = null;
  // keep the answer on screen for a moment before the next refresh replaces it
  setTimeout(() => { busy = false; refresh(); }, 4000);
}

async function think() {
  message("Looking…", "The AI is reading the latest prices. This can take a minute.");
  busy = true;
  try { await api("/api/hamza/think", {}); } catch (e) { busy = false; message("Could not ask", e.message); return; }
  busy = false;
  refresh();
}

function draw(d, pnl) {
  const stopped = d.kill_switch !== "armed";
  $("mode").textContent = stopped ? "Stopped" : d.mode === "paper" ? "Paper mode" : "Live mode";
  $("mode").classList.toggle("stopped", stopped || d.mode !== "paper");
  live = d.mode === "live";
  $("disarm").hidden = !d.armed;
  $("foot").textContent = live
    ? "Real money. You can lose it. Profit is never guaranteed."
    : "Practice money only. Profit is never guaranteed.";
  const total = d.open_pnl === null ? null : Number(pnl.realized_today) + Number(d.open_pnl);
  $("total").textContent = signed(total, d.currency);
  $("equity").textContent = pnl.equity === null ? "unavailable" : `${num(pnl.equity)} ${pnl.currency}${pnl.partial ? " (incomplete)" : ""}`;
  $("closed").textContent = signed(pnl.realized_today, d.currency);
  $("open").textContent = signed(d.open_pnl, d.currency);

  if (!busy) {
    if (d.can_arm) arming(d);
    else if (d.proposal && !d.blocked) proposal(d.proposal);
    else if (d.blocked) message("The desk is paused", `No ideas and no orders: ${d.blocked}.`, h("a", { href: "/" }, "Open the main dashboard"));
    else message("No idea waiting", `${d.model} looks at ${d.instruments.map((k) => k.split(":").pop()).join(", ")} and passes unless it sees a setup.`,
      h("button", { type: "button", class: "primary", onclick: think }, "Look now"));
  }

  $("count").textContent = String(d.positions.length);
  $("positions").replaceChildren(...(d.positions.length ? d.positions.map((p) => h("li", {},
    h("b", {}, `${p.instrument.split(":").pop()} ${Number(p.quantity) > 0 ? "long" : "short"}`),
    h("span", { class: "value" }, signed(p.pnl, d.currency)),
    h("small", {}, `${num(Math.abs(Number(p.quantity)), 8)} from ${price(p.avg_price)}`),
    h("small", {}, p.stop_price === null ? "no stop on record" : `stop ${price(p.stop_price)}`))) : [h("p", { class: "muted" }, "No open positions.")]));
  $("feed").replaceChildren(...(d.feed.length ? d.feed.map((f) => h("li", {},
    h("time", {}, new Date(f.at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })),
    h("span", {}, h("span", { class: "who" }, f.who), f.text))) : [h("p", { class: "muted" }, "Nothing yet.")]));
}

async function refresh() {
  try {
    const session = await api("/api/session");
    if (!session.authenticated) throw Object.assign(new Error("Sign in first."), { status: 401 });
    csrf = session.csrf;
    const [desk, pnl] = await Promise.all([api("/api/hamza"), api("/api/pnl")]);
    draw(desk, pnl);
  } catch (e) {
    // never leave an old idea or old numbers looking current
    for (const id of ["total", "equity", "closed", "open"]) $(id).textContent = "…";
    if (e.status === 401) message("Sign in first", "Sign in on the main dashboard, then come back here.", h("a", { href: "/" }, "Sign in"));
    else message("Not connected", e.status ? e.message : "The bot is not answering. These numbers are not live.");
  }
}

for (const tab of document.querySelectorAll("[role=tab]")) {
  tab.addEventListener("click", () => {
    for (const other of document.querySelectorAll("[role=tab]")) other.setAttribute("aria-selected", String(other === tab));
    for (const pane of document.querySelectorAll(".pane")) pane.classList.toggle("on", pane.id === tab.dataset.pane);
  });
}
$("disarm").addEventListener("click", async () => {
  try { await api("/api/hamza/disarm", {}); } catch (e) { message("Could not turn it off", `${e.message} Use Kill.`); return; }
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
      message("Kill did not go through", `${e.message} Use the main dashboard or \`bot kill\` now.`, h("a", { href: "/" }, "Open the main dashboard"));
      busy = true;
      return;
    }
    refresh();
  });
}
refresh();
setInterval(refresh, 4000);
