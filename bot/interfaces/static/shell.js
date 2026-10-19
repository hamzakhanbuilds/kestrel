// The app shell (Task 8, Phase 3): top bar, the Easy / Standard / Pro switch, broker pills, privacy, Ask, and the kill switch
// that is one tap away on every screen in every mode. Switching modes changes what the page shows, never what the bot does:
// the only request it makes is saving the display preference.
import { h, icon, Button, confirmSheet, toast, PrivacyToggle, setPrivacy } from "/static/components.js";

const $ = (id) => document.getElementById(id);
export const MODES = [
  { id: "easy", label: "Easy", hint: "Plain words, the essentials" },
  { id: "standard", label: "Standard", hint: "The full dashboard" },
  { id: "pro", label: "Pro", hint: "Everything, including backtests and the journal" },
];

const TABS = {
  easy: [
    { id: "home", label: "Home", icon: "running", target: "easy:home" },
    { id: "activity", label: "Activity", icon: "info", target: "easy:activity" },
    { id: "learn", label: "Learn", icon: "help", target: "easy:learn" },
    { id: "safety", label: "Safety", icon: "attention", target: "easy:safety" },
  ],
  standard: [
    { id: "overview", label: "Home", icon: "running", target: "#sec-overview" },
    { id: "positions", label: "Positions", icon: "up", target: "#sec-positions" },
    { id: "risk", label: "Risk", icon: "attention", target: "#sec-risk" },
    { id: "alerts", label: "Alerts", icon: "info", target: "#sec-activity" },
    { id: "more", label: "More", icon: "ask", target: "#sec-controls" },
  ],
};
TABS.pro = [...TABS.standard.slice(0, 4), { id: "journal", label: "Journal", icon: "ask", target: "#sec-journal" }];

let state = { mode: "easy", api: null, refresh: () => {}, status: null, savePrefs: async () => {} };

// what other screens (Safety, Learn) need from the shell: the API caller, a refresh, and saving display preferences
export const ctx = { api: async () => ({}), refresh: () => {}, savePrefs: async () => ({}), getPrefs: () => ({}) };

export function applyTheme(theme) {
  if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;  // follow the system
}

// ------------------------------------------------------------------ modes
export function applyMode(mode, { screen } = {}) {
  state.mode = MODES.some((m) => m.id === mode) ? mode : "easy";
  document.body.dataset.uiMode = state.mode;
  const easy = state.mode === "easy";
  $("easy").classList.toggle("hidden", !easy);
  $("app").classList.toggle("hidden", easy);
  $("app").classList.toggle("pro", state.mode === "pro");
  for (const s of document.querySelectorAll("[data-tier=pro]")) s.hidden = state.mode !== "pro";
  for (const b of $("ui-mode").querySelectorAll("[role=radio]")) {
    const on = b.dataset.mode === state.mode;
    b.setAttribute("aria-checked", String(on));
    b.tabIndex = on ? 0 : -1;
  }
  renderTabbar();
  if (easy) showEasyScreen(screen || currentEasyScreen());
}

function buildModeSwitch() {
  const group = $("ui-mode");
  group.replaceChildren(...MODES.map((m) => h("button", {
    type: "button", role: "radio", class: "ui-mode-opt", dataset: { mode: m.id }, title: m.hint, "aria-checked": "false",
    onclick: () => chooseMode(m.id),
  }, m.label)));
  group.addEventListener("keydown", (e) => {  // radiogroup: arrows move and choose
    const order = MODES.map((m) => m.id);
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (!step) return;
    e.preventDefault();
    const rtl = getComputedStyle(group).direction === "rtl" && (e.key === "ArrowRight" || e.key === "ArrowLeft") ? -1 : 1;
    const next = order[(order.indexOf(state.mode) + step * rtl + order.length) % order.length];
    chooseMode(next);
    group.querySelector(`[data-mode=${next}]`).focus();
  });
}

async function chooseMode(mode) {
  if (mode === state.mode) return;
  applyMode(mode);
  try { await state.savePrefs({ ui_mode: mode }); } catch (_) { toast("Couldn't save this choice; it applies until you reload.", { tone: "attention" }); }
}

// ------------------------------------------------------------------ Easy screens and the section bar
export function currentEasyScreen() {
  const m = location.hash.match(/^#\/(home|activity|learn|safety|connect|gate)/);
  return m ? m[1] : "home";
}
export function showEasyScreen(name) {
  for (const s of document.querySelectorAll(".easy-screen")) s.hidden = s.dataset.screen !== name;
  if (location.hash !== "#/" + name && !location.hash.startsWith("#/" + name + "/")) history.replaceState(null, "", "#/" + name);  // keep a deep link such as #/learn/risk-per-trade
  for (const a of $("tabbar").querySelectorAll("a")) a.setAttribute("aria-current", a.dataset.tab === name ? "page" : "false");
}
// "See the details": open the Standard view of the same thing, so nobody is stuck in Easy.
export function seeDetails(sectionId) {
  applyMode("standard");
  state.savePrefs({ ui_mode: "standard" }).catch(() => {});
  requestAnimationFrame(() => { const t = $(sectionId); if (t) { t.scrollIntoView(); t.setAttribute("tabindex", "-1"); t.focus({ preventScroll: true }); } });
}

function renderTabbar() {
  const bar = $("tabbar");
  bar.replaceChildren(...TABS[state.mode].map((t) => h("a", {
    href: t.target.startsWith("easy:") ? "#/" + t.id : t.target, dataset: { tab: t.id },
    onclick: (e) => { if (t.target.startsWith("easy:")) { e.preventDefault(); showEasyScreen(t.id); window.scrollTo(0, 0); } },
  }, icon(t.icon), h("span", {}, t.label))));
}

// ------------------------------------------------------------------ top bar: broker pills
const BROKER_WORDS = { connected: "connected", reconnecting: "reconnecting", login_needed: "login needed", new_orders_paused: "new orders paused" };
export function renderBrokers(brokers = []) {
  $("broker-pills").replaceChildren(...brokers.map((b) => h("span", {
    class: `broker-pill broker-${b.state}`, title: b.detail || BROKER_WORDS[b.state] || b.state,
  }, icon(b.state === "connected" ? "running" : b.state === "reconnecting" ? "paused" : "attention"),
  h("span", { class: "broker-name" }, b.name), h("span", { class: "broker-word" }, BROKER_WORDS[b.state] || b.state))));
}

// ------------------------------------------------------------------ the kill switch: one tap from anywhere
export async function openKillSheet() {
  const status = state.status || {};
  const armed = !status.kill_switch || status.kill_switch === "armed";
  const choice = await new Promise((resolve) => {
    const before = document.activeElement;
    const title = h("h2", { id: "kill-sheet-title" }, armed ? "Stop trading" : "Trading is stopped");
    const options = armed
      ? [
          Button({ label: "Freeze", sub: "stop new orders, keep positions", variant: "freeze", onClick: () => done("freeze") }),
          Button({ label: "Flatten", sub: "close every position and stop", variant: "danger", onClick: () => done("flatten") }),
        ]
      : [Button({ label: "Re-arm trading", sub: "needs your authenticator code", variant: "primary", onClick: () => done("rearm") })];
    const cancel = Button({ label: "Cancel", onClick: () => done(null) });
    const sheet = h("div", { class: "k-sheet kill-sheet", role: "dialog", "aria-modal": "true", "aria-labelledby": "kill-sheet-title" },
      h("div", { class: "k-sheet-grip", "aria-hidden": "true" }), title,
      h("p", { class: "k-muted" }, armed ? "Choose what to do. You'll see exactly what happens before anything is sent." : `The kill switch is ${status.kill_switch}. Open positions keep their protective stops.`),
      h("div", { class: "kill-options" }, options), h("div", { class: "k-sheet-actions" }, cancel));
    const scrim = h("div", { class: "k-scrim" }, sheet);
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(null); }
      if (e.key === "Tab") {
        const f = [...sheet.querySelectorAll("button")];
        if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
        else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
      }
    };
    function done(v) { document.removeEventListener("keydown", onKey, true); scrim.remove(); if (before && before.focus && !v) before.focus(); resolve(v); }
    scrim.addEventListener("click", (e) => { if (e.target === scrim) done(null); });
    document.addEventListener("keydown", onKey, true);
    document.body.append(scrim);
    options[0].focus();
  });
  if (choice) await runKill(choice);
}

export async function runKill(kind) {
  const sheets = {
    freeze: { title: "Freeze trading?", tone: "freeze", confirmLabel: "Freeze now",
      summary: ["Working orders are cancelled.", "No new orders are sent until you re-arm.", "Open positions stay open and keep their protective stops."] },
    flatten: { title: "Close every position?", tone: "danger", confirmLabel: "Close everything",
      summary: ["Every open position is closed at the market price.", "Trading stops until you re-arm it with your authenticator code.", "Market orders can fill at a worse price than the one shown."] },
    rearm: { title: "Re-arm trading?", needsCode: true, confirmLabel: "Re-arm",
      summary: ["The bot may send new orders again, inside your limits.", "Your authenticator code is needed."] },
  };
  const r = await confirmSheet(sheets[kind]);
  if (!r.confirmed) return;
  try {
    if (kind === "rearm") {
      const res = await state.api("/api/rearm/kill-switch", { body: { code: r.code } });
      toast(res.ok ? "Trading is re-armed." : "Not re-armed: the code was refused.", { tone: res.ok ? "done" : "attention" });
    } else {
      const res = await state.api("/api/" + kind, { body: { reason: "dashboard " + kind } });
      toast(kind === "freeze" ? `Frozen. Kill switch: ${res.state}.` : `Flatten sent. Kill switch: ${res.state}.`, { tone: "done" });
    }
  } catch (e) {
    toast(e.message, { tone: "attention", timeout: 9000 });
  }
  state.refresh();
}

// ------------------------------------------------------------------ setup
export function initShell({ api, refresh, savePrefs, prefs, getPrefs, onAsk }) {
  state = { ...state, api, refresh, savePrefs };
  Object.assign(ctx, { api, refresh, savePrefs, getPrefs: getPrefs || (() => prefs) });
  buildModeSwitch();
  $("privacy-slot").replaceChildren(PrivacyToggle({ on: !!prefs.privacy_default, onChange: () => {} }));
  setPrivacy(!!prefs.privacy_default);
  $("kill-btn").replaceChildren(icon("power"), h("span", { class: "bar-btn-text" }, "Stop trading"));
  $("kill-btn").onclick = openKillSheet;
  $("kill-handle").replaceChildren(icon("power"), h("span", {}, "Stop trading"));
  $("kill-handle").onclick = openKillSheet;
  $("ask-btn").replaceChildren(icon("ask"), h("span", { class: "bar-btn-text" }, "Ask"));
  $("ask-btn").onclick = onAsk;
  $("shell-tools").classList.remove("hidden");
  $("kill-handle").classList.remove("hidden");
  $("tabbar").classList.remove("hidden");
  window.addEventListener("hashchange", () => { if (state.mode === "easy") showEasyScreen(currentEasyScreen()); });
  applyMode(prefs.ui_mode || "easy");
}

export function hideShell() {
  for (const id of ["shell-tools", "kill-handle", "tabbar", "easy", "app"]) $(id).classList.add("hidden");
  $("broker-pills").replaceChildren();
}

export function setStatus(status) {
  state.status = status;
  renderBrokers(status.brokers || []);
  const stopped = status.kill_switch && status.kill_switch !== "armed";
  for (const id of ["kill-btn", "kill-handle"]) {
    $(id).classList.toggle("is-stopped", !!stopped);
    $(id).querySelector("span:last-child").textContent = stopped ? "Trading stopped" : "Stop trading";
  }
}
