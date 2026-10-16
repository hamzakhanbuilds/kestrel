"use strict";
// The dashboard front end.  Every piece of data is written with textContent (never as markup), so nothing from the
// journal, a broker or an AI reply can inject markup; the page's CSP also forbids inline scripts and styles.
let csrf = null;
let pendingToken = null;
let timer = null;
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

async function api(path, options = {}) {
  const init = { method: options.method || "GET", credentials: "same-origin", headers: {} };
  if (options.body !== undefined) {
    init.method = "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  if (init.method !== "GET" && csrf) init.headers["X-CSRF-Token"] = csrf;
  const res = await fetch(path, init);
  if (res.status === 401 && path !== "/api/login") { showLogin(); throw new Error("signed out"); }
  if (options.raw && res.ok) return res;
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) throw new Error(data.detail || data.message || `request failed (${res.status})`);
  return data;
}

function showLogin() {
  clearInterval(timer);
  csrf = null;
  $("login-card").classList.remove("hidden");
  $("app").classList.add("hidden");
  $("logout").classList.add("hidden");
  $("user-label").textContent = "";
}

function showApp(session) {
  csrf = session.csrf;
  $("login-card").classList.add("hidden");
  $("app").classList.remove("hidden");
  $("logout").classList.remove("hidden");
  $("user-label").textContent = session.user;
  refresh();
  clearInterval(timer);
  timer = setInterval(() => { if (!document.hidden) refresh(); }, 5000);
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
      if (!confirm("Roll " + st.strategy_id + " back to its last good version?")) return;
      const r = await api("/api/strategies/" + encodeURIComponent(st.strategy_id) + "/rollback", { body: {} });
      alert("Rolled back to " + r.version); refresh(); }) }, "Roll back");
    body.append(el("tr", {}, el("td", {}, st.strategy_id), el("td", {}, st.version), el("td", {}, st.allocation_multiplier ?? "—"), el("td", {}, state), el("td", {}, action, rollback)));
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
        if (!confirm("Accept the broker's position for " + key.value + "?")) return;
        const r = await api("/api/reconciliation/resolve", { body: { adapter, instrument_key: key.value } });
        alert(r.clean ? "Resolved: the adapter is clean." : "Accepted, but other differences remain."); refresh(); }) }, "Accept broker's position")));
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

function renderPositions(rows) {
  const body = $("positions").querySelector("tbody");
  body.replaceChildren();
  for (const p of rows) {
    const close = el("button", { onclick: (e) => guarded(e.target, async () => {
      if (!confirm("Close the whole position in " + p.instrument_key + "?")) return;
      await api("/api/close-position", { body: { adapter: p.adapter, instrument_key: p.instrument_key, fraction: "1" } }); refresh(); }) }, "Close");
    body.append(el("tr", {}, el("td", {}, p.adapter), el("td", {}, p.instrument_key), el("td", {}, qty(p.quantity)), el("td", {}, price(p.avg_price)),
      el("td", {}, p.stop_price ? price(p.stop_price) + " (" + p.stop_kind + ")" : "NO STOP"), el("td", {}, price(p.mark_price)), el("td", {}, money(p.unrealized_pnl)), el("td", {}, close)));
  }
}

function renderPnl(p) {
  kv($("pnl"), [["Equity (" + p.currency + ")", p.equity ? money(p.equity) + (p.partial ? " (incomplete)" : "") : "—"],
    ["Realized today", money(p.realized_today)], ["Realized this week", money(p.realized_week)], ["Realized total", money(p.realized_total)]]);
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
    g.append(el("div", { class: "gauge " + (pct >= 90 ? "high" : pct >= 70 ? "mid" : "") },
      el("div", {}, u.name + ": " + Number(u.current).toFixed(2) + " / " + Number(u.limit).toFixed(2) + " " + u.unit), el("div", { class: "bar" }, bar)));
  }
}

function renderCandidates(rows) {
  const body = $("candidates").querySelector("tbody");
  body.replaceChildren();
  for (const c of rows) {
    const cells = el("td", {});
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
    body.append(el("tr", {}, el("td", {}, c.strategy_id), el("td", {}, c.version_tag), el("td", {}, c.stage), el("td", { class: "wrap" }, c.summary), cells));
  }
  if (!rows.length) body.append(el("tr", {}, el("td", { colspan: "5" }, "No candidates.")));
}

function renderAlerts(items) {
  const ul = $("alerts");
  ul.replaceChildren();
  for (const a of items) ul.append(el("li", { class: "sev-" + a.level }, a.at.replace("T", " ").slice(0, 19) + "  " + a.message));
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

async function refresh() {
  try {
    const [status, pnl, positions, risk, candidates, alerts] = await Promise.all([
      api("/api/status"), api("/api/pnl"), api("/api/positions"), api("/api/risk"),
      api("/api/candidates").catch(() => []), api("/api/alerts")]);
    renderStatus(status); renderPnl(pnl); renderPositions(positions); renderRisk(risk); renderCandidates(candidates); renderAlerts(alerts);
  } catch (e) { if (e.message !== "signed out") msg("kill-msg", e.message); }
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
  $("logout").addEventListener("click", async () => { await api("/api/logout", { body: {} }).catch(() => {}); showLogin(); });
  $("freeze").addEventListener("click", (e) => guarded(e.target, async () => {
    if (!confirm("Freeze: cancel working orders and stop all new orders. Open positions keep their stops.")) return;
    const r = await api("/api/freeze", { body: { reason: "dashboard freeze" } }); msg("kill-msg", "State: " + r.state); refresh(); }, "kill-msg"));
  $("flatten").addEventListener("click", (e) => guarded(e.target, async () => {
    if (!confirm("Flatten: close EVERY position at market and stop trading. Continue?")) return;
    const r = await api("/api/flatten", { body: { reason: "dashboard flatten" } }); msg("kill-msg", "State: " + r.state); refresh(); }, "kill-msg"));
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
  const session = await api("/api/session");
  if (session.authenticated) {
    showApp(session);
    const kinds = await api("/api/exports").catch(() => []);
    $("x-kind").replaceChildren(...kinds.map((k) => el("option", { value: k }, k)));
  } else showLogin();
}

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});  // installable app shell only
document.addEventListener("DOMContentLoaded", init);
