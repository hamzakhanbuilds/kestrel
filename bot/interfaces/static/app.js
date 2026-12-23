// The dashboard front end (an ES module).  Every piece of data is written with textContent (never as markup), so nothing
// from the journal, a broker or an AI reply can inject markup; the page's CSP also forbids inline scripts and styles.
import { confirmSheet, toast } from "/static/components.js";
import { initShell, hideShell, setStatus, runKill, applyTheme } from "/static/shell.js";
import { renderHome, renderScreens, refreshFeed } from "/static/easy.js";
import { initGlossary } from "/static/glossary.js";
import { initI18n, t, isDraft } from "/static/i18n.js";
import { setSafetyData, setSafetyProfiles, markSetup } from "/static/safety.js";

// Reserve the signed-in top bar before anything is awaited, so the page never jumps.
try { if (localStorage.getItem("kestrel.signedIn") === "1") document.body.classList.add("expect-app"); } catch (_) { /* ignore */ }
await initI18n();
if (isDraft()) {  // a draft language says so on every screen, and says that risk wording stays English
  const note = document.createElement("p");
  note.id = "draft-banner"; note.className = "note small"; note.setAttribute("role", "note"); note.textContent = t("draft.banner");
  document.getElementById("main")?.prepend(note);
}

let csrf = null;
let pendingToken = null;
let timer = null;
let prefs = null;

// Connect, the Gate and the Ask panel are loaded the first time they are opened, not on every start.
function lazyRoute(prefix, load) {
  let started = false;
  const check = () => { if (!started && location.hash.startsWith(prefix)) { started = true; load(); } };
  window.addEventListener("hashchange", check);
  check();
}
const $ = (id) => document.getElementById(id);


function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const kid of kids) node.append(kid instanceof Node ? kid : document.createTextNode(String(kid ?? "")));
  return node;
}

// A hint, kept only in this browser, that this person was signed in: it reserves the room the top bar's tools will take, so the page
// doesn't jump when the session answers. It carries no secret and grants nothing; the server still decides who is signed in.
const SIGNED_IN_HINT = "kestrel.signedIn";
function hint(on) {
  try { on ? localStorage.setItem(SIGNED_IN_HINT, "1") : localStorage.removeItem(SIGNED_IN_HINT); } catch (_) { /* storage blocked: the page just shifts once */ }
  document.body.classList.toggle("expect-app", on);
}

const unreachable = () => t("offline.unreachable");

async function api(path, options = {}) {
  const init = { method: options.method || "GET", credentials: "same-origin", headers: {} };
  if (options.body !== undefined) {
    init.method = "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  if (init.method !== "GET" && csrf) init.headers["X-CSRF-Token"] = csrf;
  let res;
  try { res = await fetch(path, init); } catch (_) { const err = new Error(unreachable()); err.unreachable = true; throw err; }
  // a refused read is the bot being busy: keep what is on screen and try again (a refused sign-in says why instead)
  if ([502, 503, 504].includes(res.status) || (res.status === 429 && init.method === "GET")) { const err = new Error(unreachable()); err.unreachable = true; throw err; }
  if (res.status === 401 && path !== "/api/login") { showLogin(); throw new Error("signed out"); }
  if (options.raw && res.ok) return res;
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.message || `request failed (${res.status})`);
  return data;
}

// Before there is any account the card creates one (only on the bot's own computer); after that it signs in.
function showSignIn(session) {
  const first = !!session.setup_needed;
  $("signup-form").classList.toggle("hidden", !(first && session.setup_here));
  $("signup-elsewhere").classList.toggle("hidden", !(first && !session.setup_here));
  $("signup-code-form").classList.add("hidden");
  $("login-form").classList.toggle("hidden", first);
  if (!first) api("/api/auth/google/status").then((g) => $("google-signin").classList.toggle("hidden", !g.enabled)).catch(() => {});
}

function initSignup() {
  let user = "";
  $("signup-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    msg("signup-error", "");
    if ($("signup-password").value !== $("signup-repeat").value) { msg("signup-error", t("signup.mismatch")); return; }
    try {
      const e = await api("/api/signup", { body: { user: $("signup-user").value, password: $("signup-password").value } });
      user = e.user;
      $("signup-password").value = ""; $("signup-repeat").value = "";
      $("signup-qr").src = e.qr;
      $("signup-secret").textContent = e.secret.match(/.{1,4}/g).join(" ");
      $("signup-form").classList.add("hidden");
      $("signup-code-form").classList.remove("hidden");
      $("signup-code").focus();
    } catch (e) { msg("signup-error", e.message); }
  });
  $("signup-code-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    msg("signup-code-error", "");
    try {
      const s = await api("/api/signup/confirm", { body: { user, code: $("signup-code").value } });
      $("signup-code").value = ""; $("signup-secret").textContent = ""; $("signup-qr").removeAttribute("src");
      $("signup-code-form").classList.add("hidden");
      $("login-form").classList.remove("hidden");
      showApp(s);
    } catch (e) { msg("signup-code-error", e.message); }
  });
}

function showLogin() {
  hint(false);
  clearInterval(timer);
  csrf = null;
  hideShell();
  $("login-card").classList.remove("hidden");
  $("logout").classList.add("hidden");
  $("user-label").textContent = "";
}

async function savePrefs(changes) {
  prefs = await api("/api/me/preferences", { body: changes });
  return prefs;
}

async function showApp(session) {
  hint(true);
  csrf = session.csrf;
  prefs = await api("/api/me/preferences").catch(() => ({ ui_mode: "easy", theme: "system" }));
  applyTheme(prefs.theme);
  $("login-card").classList.add("hidden");
  $("logout").classList.remove("hidden");
  $("user-label").textContent = session.user;
  initShell({ api, refresh, savePrefs, prefs, getPrefs: () => prefs, onAsk: async () => (await import("/static/ask.js")).openAsk() });
  initGlossary();
  lazyRoute("#/connect", async () => (await import("/static/connect.js")).initConnect());
  lazyRoute("#/gate", async () => (await import("/static/gate.js")).initGate());
  import("/static/accounts.js").then((m) => m.initAccounts()).catch(() => {});  // the switcher and account views (Task 9)
  api("/api/profiles").then((p) => { setSafetyProfiles(p); }).catch(() => {});
  offerBrain();
  refresh();
  loadExportKinds();
  clearInterval(timer);
  timer = setInterval(() => { if (!document.hidden) refresh(); }, 5000);
}

// A bot with no AI brain yet asks for one right after sign-up, and once more if the broker came later
// and the chosen brain still has to be started. "Skip for now" is remembered.
async function offerBrain() {
  if (localStorage.getItem("brain-skipped")) return;
  const found = await api("/api/brain").catch(() => null);  // not offered on every installation
  if (found?.available && !found.current.enabled && (found.accounts.length || !found.current.chosen)) location.assign("/brain?first=1");
}

// Loaded on every sign-in (not only when the page opens signed in), so the list is never empty after logging in.
async function loadExportKinds() {
  const kinds = await api("/api/exports").catch(() => []);
  $("x-kind").replaceChildren(...kinds.map((k) => el("option", { value: k }, k)));
}

function kv(dl, rows) {
  dl.replaceChildren();
  for (const [k, v] of rows) dl.append(el("dt", {}, k), el("dd", {}, v ?? "—"));
}

function msg(id, text) { $(id).textContent = text; }

async function guarded(button, work, out) {
  button.disabled = true;
  try { await work(); } catch (e) { if (out) msg(out, e.message); } finally { button.disabled = false; }
}

function renderStatus(s) {
  const banner = $("banner");
  banner.className = "banner " + (s.mode === "live" ? "banner-live" : s.mode === "paper" ? "banner-paper" : "banner-unknown");
  $("mode-label").textContent = s.mode;
  $("kill-label").textContent = "kill switch: " + s.kill_switch;
  $("trading-label").textContent = "trading: " + (s.trading_active ? "running" : "stopped");
  const lic = $("license-label");
  if (s.license) { lic.textContent = s.license; lic.classList.remove("hidden"); } else lic.classList.add("hidden");
  const body = $("strategies").querySelector("tbody");
  body.replaceChildren();
  const select = $("bt-strategy");
  const chosen = select.value;
  select.replaceChildren();
  for (const st of s.strategies) {
    const state = st.paused ? "paused by " + st.paused_by : st.breaker_paused ? "paused by breaker" : "running";
    const action = st.paused
      ? el("button", { onclick: (e) => guarded(e.target, async () => { await api("/api/resume", { body: { strategy_id: st.strategy_id } }); refresh(); }) }, "Resume")
      : el("button", { onclick: (e) => guarded(e.target, async () => { await api("/api/pause", { body: { strategy_id: st.strategy_id } }); refresh(); }) }, "Pause");
    const rollback = el("button", { class: "link", onclick: (e) => guarded(e.target, async () => {
      const ok = await confirmSheet({ title: "Roll back " + st.strategy_id + "?", confirmLabel: "Roll back",
        summary: ["The strategy returns to its last good version.", "Open positions are not touched and keep their stops."] });
      if (!ok.confirmed) return;
      const r = await api("/api/strategies/" + encodeURIComponent(st.strategy_id) + "/rollback", { body: {} });
      toast("Rolled back to " + r.version + ".", { tone: "done" }); refresh(); }) }, "Roll back");
    body.append(el("tr", {}, el("td", { "data-label": "Strategy" }, st.strategy_id), el("td", { "data-label": "Version" }, st.version),
      el("td", { "data-label": "Size" }, st.allocation_multiplier ?? "—"), el("td", { "data-label": "State" }, state), el("td", { class: "actions" }, action, rollback)));
    select.append(el("option", { value: st.strategy_id }, st.strategy_id));
  }
  if (chosen) select.value = chosen;
  const rec = $("recon");
  rec.replaceChildren();
  const flagged = Object.entries(s.reconciliation);
  if (!flagged.length) rec.append(el("p", { class: "note" }, "Every broker matches the internal book."));
  for (const [adapter, reason] of flagged) {
    const key = el("input", { placeholder: "instrument, e.g. XNAS:AAPL", "aria-label": "instrument to resolve" });
    rec.append(el("div", { class: "row" }, el("strong", {}, adapter), el("span", {}, reason), key,
      el("button", { onclick: (e) => guarded(e.target, async () => {
        const ok = await confirmSheet({ title: "Accept the broker's position?", confirmLabel: "Accept",
          summary: [`The bot's record for ${key.value || "this instrument"} at ${adapter} is replaced with what the broker reports.`, "Use this only after checking the position on the broker's own site."] });
        if (!ok.confirmed) return;
        const r = await api("/api/reconciliation/resolve", { body: { adapter, instrument_key: key.value } });
        toast(r.clean ? "Resolved: the broker and the bot agree again." : "Accepted, but other differences remain.", { tone: r.clean ? "done" : "attention" }); refresh(); }) }, "Accept broker's position")));
  }
}

// Display formatting only: the bot keeps exact decimals; people read rounded ones.
function money(v) {
  if (v === null || v === undefined || v === "") return "\u2014";
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : String(v);
}
function price(v) {
  if (v === null || v === undefined || v === "") return "\u2014";
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v);
  return Math.abs(n) >= 1
    ? n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 })
    : n.toLocaleString("en-US", { maximumSignificantDigits: 6 });
}
function qty(v) {
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString("en-US", { maximumFractionDigits: 8 }) : String(v);
}

// Gains and losses share one calm tone (DESIGN.md §1): the amount keeps the text colour and direction is a word.
function direction(v) {
  const n = Number(v);
  return Number.isFinite(n) && n !== 0 ? (n > 0 ? "\u25B2 up" : "\u25BC down") : "";
}

function renderPositions(all) {
  // the account the page is showing (Task 9): it filters what is listed, never where an order goes
  const showing = prefs && prefs.active_account && prefs.active_account !== "all" ? prefs.active_account : null;
  const rows = showing ? all.filter((p) => p.adapter === showing) : all;
  const caption = $("positions-filter");
  if (caption) caption.textContent = showing ? `Showing ${showing} only. Choose "All accounts" in the top bar to see every account.` : "";
  const body = $("positions").querySelector("tbody");
  body.replaceChildren();
  if (!rows.length) body.append(el("tr", {}, el("td", { colspan: "8" }, "No open positions.")));
  for (const p of rows) {
    const close = el("button", { onclick: (e) => guarded(e.target, async () => {
      const ok = await confirmSheet({ title: "Close " + p.instrument_key + "?", tone: "danger", confirmLabel: "Close position",
        summary: [`The whole position (${qty(p.quantity)}) is closed at the market price.`, "A market order can fill at a worse price than the one shown."] });
      if (!ok.confirmed) return;
      await api("/api/close-position", { body: { adapter: p.adapter, instrument_key: p.instrument_key, fraction: "1" } }); refresh(); }) }, "Close");
    body.append(el("tr", {}, el("td", { "data-label": "Account" }, p.adapter), el("td", { "data-label": "Instrument" }, p.instrument_key),
      el("td", { "data-label": "Qty" }, qty(p.quantity)), el("td", { "data-label": "Avg" }, price(p.avg_price)),
      el("td", { "data-label": "Stop", class: p.stop_price ? "" : "nostop" }, p.stop_price ? price(p.stop_price) + " (" + p.stop_kind + ")" : "NO STOP"),
      el("td", { "data-label": "Mark" }, price(p.mark_price)), el("td", { "data-label": "P&L" }, money(p.unrealized_pnl)),
      el("td", { class: "actions" }, close)));
  }
}

const equityTrail = [];  // equity readings since this page opened (kept in memory only)

function tile(label, value, sub, extra) {
  const dir = extra && extra.dir ? el("span", { class: "dir" }, extra.dir) : "";
  return el("div", { class: "tile" + (extra && extra.hero ? " hero" : "") },
    el("div", { class: "label" }, label), el("div", { class: "value" }, value, dir), el("div", { class: "sub" }, sub || "\u00a0"));
}

function drawTrail() {
  const svg = $("spark");
  svg.replaceChildren();
  if (equityTrail.length < 8) return;  // a line through a couple of points says nothing
  const lo = Math.min(...equityTrail), hi = Math.max(...equityTrail), span = hi - lo || 1;
  const pts = equityTrail.map((v, i) => [(i / (equityTrail.length - 1)) * 300, 44 - ((v - lo) / span) * 40]);
  const line = pts.map(([x, y], i) => (i ? "L" : "M") + x.toFixed(1) + "," + y.toFixed(1)).join(" ");
  svg.setAttribute("aria-label", `Account value trend since this page opened: from ${money(equityTrail[0])} to ${money(equityTrail[equityTrail.length - 1])} over ${equityTrail.length} readings`);
  const NS = svg.namespaceURI;
  const area = document.createElementNS(NS, "path"); area.setAttribute("class", "area"); area.setAttribute("d", line + " L300,48 L0,48 Z");
  const stroke = document.createElementNS(NS, "path"); stroke.setAttribute("class", "line"); stroke.setAttribute("d", line);
  svg.append(area, stroke);
}

function renderPnl(p, openCount) {
  const equity = Number(p.equity);
  if (p.equity && Number.isFinite(equity) && equityTrail[equityTrail.length - 1] !== equity) {
    equityTrail.push(equity);
    if (equityTrail.length > 240) equityTrail.shift();
  }
  $("pnl").replaceChildren(
    tile("Equity (" + p.currency + ")", p.equity ? money(p.equity) : "\u2014", p.partial ? "incomplete: a broker did not answer" : "account value", { hero: true }),
    tile("Realized today", money(p.realized_today), "closed trades", { dir: direction(p.realized_today) }),
    tile("Realized this week", money(p.realized_week), "since Monday", { dir: direction(p.realized_week) }),
    tile("Realized total", money(p.realized_total), "all time here", { dir: direction(p.realized_total) }),
    tile("Open positions", String(openCount ?? 0), "each with its own stop"));
  drawTrail();
  $("updated").textContent = "Updated " + new Date().toLocaleTimeString();  // while offline this stays at the last good time
}

function renderRisk(r) {
  const b = r.breakers;
  kv($("breakers"), [["Daily halt", b.daily_halt ? "TRIPPED" : "ok"], ["Weekly halt", b.weekly_halt ? "TRIPPED" : "ok"],
    ["Drawdown halt", b.drawdown_halt ? "TRIPPED" : "ok"], ["Paused strategies", (b.paused_strategies || []).join(", ") || "none"],
    ...Object.entries(r.ramp_up).map(([k, v]) => ["Ramp-up " + k, v])]);
  const g = $("gauges");
  g.replaceChildren();
  if (!r.utilization.length) g.append(el("p", { class: "note" }, "Utilization is not available yet."));
  for (const u of r.utilization) {
    const pct = Math.min(100, Number(u.current) / Number(u.limit) * 100 || 0);
    const bar = el("i", {});
    bar.style.width = pct.toFixed(0) + "%";
    const word = pct >= 100 ? "at the limit" : pct >= 90 ? "very near the limit" : pct >= 70 ? "getting close" : "within the limit";
    g.append(el("div", { class: "gauge " + (pct >= 90 ? "high" : pct >= 70 ? "mid" : "") },
      el("div", {}, u.name + ": " + Number(u.current).toFixed(2) + " / " + Number(u.limit).toFixed(2) + " " + u.unit + " (" + word + ")"), el("div", { class: "bar" }, bar)));  // the state is a word, never only a colour
  }
}

function renderCandidates(rows) {
  const body = $("candidates").querySelector("tbody");
  body.replaceChildren();
  for (const c of rows) {
    const cells = el("td", { class: "actions" });
    if (c.stage === "awaiting_approval") {
      cells.append(el("button", { onclick: (e) => guarded(e.target, async () => {
        await api("/api/candidates/" + c.candidate_id + "/approve", { body: { code: $("approve-code").value } });
        $("approve-code").value = ""; refresh(); }, null) }, "Approve"));
    }
    if (!["live_ramp", "live_full", "rejected", "demoted"].includes(c.stage)) {
      cells.append(el("button", { class: "link", onclick: (e) => guarded(e.target, async () => {
        const reason = prompt("Why reject this candidate?"); if (!reason) return;
        await api("/api/candidates/" + c.candidate_id + "/reject", { body: { reason } }); refresh(); }) }, "Reject"));
    }
    body.append(el("tr", {}, el("td", { "data-label": "Strategy" }, c.strategy_id), el("td", { "data-label": "Version" }, c.version_tag),
      el("td", { "data-label": "Stage" }, c.stage), el("td", { class: "wrap", "data-label": "Summary" }, c.summary), cells));
  }
  if (!rows.length) body.append(el("tr", {}, el("td", { colspan: "5" }, "No candidates.")));
}

function renderAlerts(items) {
  const ul = $("alerts");
  ul.replaceChildren();
  const level = { critical: "Critical", warning: "Warning" };
  for (const a of items) ul.append(el("li", { class: "sev-" + a.level }, (level[a.level] ? level[a.level] + " · " : "") + a.at.replace("T", " ").slice(0, 19) + "  " + a.message));
  if (!items.length) ul.append(el("li", {}, "No alerts."));
}

async function loadJournal() {
  const t = $("j-type").value;
  const rows = await api("/api/journal?limit=100" + (t ? "&event_type=" + encodeURIComponent(t) : ""));
  const body = $("journal").querySelector("tbody");
  body.replaceChildren();
  for (const e of rows.slice().reverse()) {
    body.append(el("tr", {}, el("td", {}, e.seq), el("td", {}, e.ts.replace("T", " ").slice(0, 19)), el("td", {}, e.type), el("td", { class: "wrap" }, JSON.stringify(e.payload).slice(0, 300))));
  }
}

const ok = (part) => part && !part.unavailable;

// When the bot can't be reached the page says so plainly and keeps the last known numbers on screen, dimmed and dated, so a stale
// figure is never mistaken for a live one. It keeps trying by itself and returns to normal on its own.
let lastGood = null;
function setOffline(off) {
  document.body.classList.toggle("is-offline", off);
  const bar = $("offline-bar");
  if (off) {
    const when = lastGood ? lastGood.toLocaleTimeString() : null;
    bar.textContent = when ? t("offline.stale", { time: when }) : t("offline.nodata");
    bar.classList.remove("hidden");
  } else if (!bar.classList.contains("hidden")) {
    bar.textContent = "Reconnected. Showing live numbers again.";
    setTimeout(() => { if (!document.body.classList.contains("is-offline")) bar.classList.add("hidden"); }, 3000);
  }
}

// One request per refresh (/api/overview), not six: a phone and a laptop together stay well inside the rate limit.
async function refresh() {
  try {
    const data = await api("/api/overview");
    lastGood = new Date();
    setOffline(false);
    if (ok(data.status)) { renderStatus(data.status); setStatus(data.status); }
    if (ok(data.pnl)) renderPnl(data.pnl, ok(data.positions) ? data.positions.length : 0);
    if (ok(data.positions)) renderPositions(data.positions);
    if (ok(data.risk)) renderRisk(data.risk);
    if (ok(data.alerts)) renderAlerts(data.alerts);
    if (ok(data.status) && ok(data.pnl) && ok(data.risk)) setSafetyData({ status: data.status, limits: data.risk.limits, equity: data.pnl.equity, currency: data.pnl.currency });
    if (ok(data.status) && data.status.mode === "paper" && data.status.trading_active && !(prefs.setup || {}).tried_paper) markSetup({ tried_paper: true });
    renderHome(data);
    renderScreens();
    if (document.body.dataset.uiMode === "easy") refreshFeed(api);
    if (document.body.dataset.uiMode === "pro") renderCandidates(await api("/api/candidates").catch(() => []));
  } catch (e) {
    if (e.unreachable) setOffline(true);
    else if (e.message !== "signed out") msg("kill-msg", e.message);
  }
}

// The page waits for the bot (it may be restarting) instead of guessing which sign-in card to show.
async function firstSession() {
  for (;;) {
    try {
      const session = await api("/api/session");
      setOffline(false);
      return session;
    } catch (_) {
      setOffline(true);
      await new Promise((again) => setTimeout(again, 3000));
    }
  }
}

async function init() {
  const types = ["signal", "risk_decision", "order_transition", "order_submit", "order_cancel", "fill", "reconciliation", "ai_verdict",
    "parameter_change", "config_change", "kill_switch", "breaker", "state_change", "alert", "preflight", "corporate_action", "system"];
  for (const t of types) $("j-type").append(el("option", { value: t }, t));
  $("login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    msg("login-error", "");
    try {
      const s = await api("/api/login", { body: { user: $("login-user").value, password: $("login-password").value, code: $("login-code").value } });
      $("login-password").value = ""; $("login-code").value = "";
      showApp(s);
    } catch (e) { msg("login-error", e.message); }
  });
  initSignup();
  $("logout").addEventListener("click", async () => { await api("/api/logout", { body: {} }).catch(() => {}); showLogin(); showSignIn({}); });
  $("freeze").addEventListener("click", (e) => guarded(e.target, () => runKill("freeze"), "kill-msg"));
  $("flatten").addEventListener("click", (e) => guarded(e.target, () => runKill("flatten"), "kill-msg"));
  $("rearm").addEventListener("click", (e) => guarded(e.target, async () => {
    const r = await api("/api/rearm/kill-switch", { body: { code: $("rearm-code").value } });
    $("rearm-code").value = ""; msg("kill-msg", r.ok ? "Re-armed." : "Not re-armed: the code was refused."); refresh(); }, "kill-msg"));
  $("mode-switch").addEventListener("click", (e) => guarded(e.target, async () => {
    const r = await api("/api/mode", { body: { target: $("mode-target").value, code: $("mode-code").value,
      flatten: $("mode-flatten").checked, confirm_open_positions: $("mode-confirm").checked } });
    $("mode-code").value = ""; msg("mode-msg", r.message); refresh(); }, "mode-msg"));
  $("preflight").addEventListener("click", (e) => guarded(e.target, async () => { const r = await api("/api/preflight", { body: {} }); msg("mode-msg", r.text); }, "mode-msg"));
  $("start").addEventListener("click", (e) => guarded(e.target, async () => { await api("/api/start", { body: {} }); msg("mode-msg", "Trading started."); refresh(); }, "mode-msg"));
  $("stop").addEventListener("click", (e) => guarded(e.target, async () => { await api("/api/stop", { body: {} }); msg("mode-msg", "Trading stopped."); refresh(); }, "mode-msg"));
  $("bt-run").addEventListener("click", (e) => guarded(e.target, async () => {
    msg("bt-out", "Running..."); const r = await api("/api/backtest", { body: { strategy_id: $("bt-strategy").value } }); msg("bt-out", JSON.stringify(r, null, 2)); }, "bt-out"));
  $("j-load").addEventListener("click", (e) => guarded(e.target, loadJournal, null));
  $("x-run").addEventListener("click", (e) => guarded(e.target, async () => {
    const res = await api("/api/export", { raw: true, body: { kind: $("x-kind").value, fmt: $("x-fmt").value } });
    const blob = await res.blob();
    const a = el("a", { href: URL.createObjectURL(blob), download: $("x-kind").value + "." + $("x-fmt").value });
    document.body.append(a); a.click(); a.remove(); msg("x-msg", "Downloaded."); }, "x-msg"));
  $("ask-run").addEventListener("click", (e) => guarded(e.target, async () => {
    const text = $("ask-text").value; if (!text) return;
    const r = await api("/api/command", { body: { text } });
    $("ask-confirm").classList.add("hidden"); pendingToken = null;
    msg("ask-out", r.text);
    if (r.confirm_token) { pendingToken = r.confirm_token; $("ask-confirm").classList.remove("hidden"); } }, "ask-out"));
  $("ask-q").addEventListener("click", (e) => guarded(e.target, async () => {
    const text = $("ask-text").value; if (!text) return;
    $("ask-confirm").classList.add("hidden"); pendingToken = null;
    msg("ask-out", "..."); msg("ask-out", (await api("/api/ask", { body: { question: text } })).answer); }, "ask-out"));
  $("ask-yes").addEventListener("click", (e) => guarded(e.target, async () => {
    const r = await api("/api/command/confirm", { body: { token: pendingToken } }); pendingToken = null;
    $("ask-confirm").classList.add("hidden"); msg("ask-out", r.text); refresh(); }, "ask-out"));
  $("ask-no").addEventListener("click", () => { pendingToken = null; $("ask-confirm").classList.add("hidden"); msg("ask-out", "Cancelled."); });
  const session = await firstSession();
  if (session.authenticated) showApp(session); else { showLogin(); showSignIn(session); }
}

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});  // installable app shell only
// The language catalogue is awaited above, so the document may already be parsed by the time we get here.
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
