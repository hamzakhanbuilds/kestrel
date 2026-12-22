// The Hamza desk. Everything shown comes from the running bot; text from the AI is only ever set as text.
const $ = (id) => document.getElementById(id);
let csrf = "";
let busy = false;
let shown = "";
let live = false;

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

function panel(d) {
  const live = d.mode === "live";
  const state = d.blocked ? "blocked" : d.on ? "on" : d.needs_arming ? "arm" : "off";
  const key = `${state}:${d.mode}:${d.blocked}`;
  if (shown === key) return;  // keep a half-typed code on screen
  shown = key;
  const money = live ? "real money" : "practice money";
  const rules = `Stops for the day at a ${d.daily_loss_limit_pct}% loss, or after ${d.max_losses_in_a_row} losses in a row. The Risk Engine can veto any trade.`;
  const parts = [h("p", { class: "status" }, d.on ? "Auto trading is ON" : "Auto trading is OFF")];
  if (state === "blocked") {
    parts.push(h("p", { class: "muted" }, `It cannot be switched on: ${d.blocked}.`), h("a", { href: "/" }, "Open the main dashboard"));
  } else if (state === "on") {
    parts.push(h("p", { class: "muted" }, `${d.model} looks at ${d.instruments.map((k) => k.split(":").pop()).join(", ")} every ${d.every_minutes} minutes and trades ${money} on its own. ${rules}`),
      h("button", { type: "button", class: "switch off", onclick: turnOff }, "Turn OFF"),
      h("p", { class: "muted" }, "OFF stops new trades at once. Open positions keep their stops and targets."));
  } else if (state === "arm") {
    const field = code();
    parts.push(h("p", { class: "money" }, `Turning on lets the AI trade real money without asking you each time. ${rules} Open positions and price gaps can lose more than that.`),
      field, h("button", { type: "button", class: "switch on", onclick: () => act("/api/hamza/arm", { code: field.value }) }, "Turn ON with code"));
  } else {
    parts.push(h("p", { class: "muted" }, `Turn it on and the AI trades ${money} on its own. ${rules}`),
      h("button", { type: "button", class: "switch on", onclick: () => act("/api/hamza/on", {}) }, "Turn ON"));
  }
  $("trade").replaceChildren(...parts);
}

function message(title, text, ...extra) {
  shown = "";
  $("trade").replaceChildren(h("div", { class: "empty" }, h("strong", {}, title), h("span", { class: "muted" }, text), ...extra));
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

  panel(d);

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
