// The app shell (Task 8, Phase 3): top bar, the Easy / Standard / Pro switch, broker pills, privacy, Ask, and the kill switch
// that is one tap away on every screen in every mode. Switching modes changes what the page shows, never what the bot does:
// the only request it makes is saving the display preference.
import { h, icon, Button, confirmSheet, toast, PrivacyToggle, setPrivacy } from "/static/components.js";
import { t } from "/static/i18n.js";

const $ = (id) => document.getElementById(id);
const MODE_IDS = ["easy", "standard", "pro"];
export const MODES = MODE_IDS.map((id) => ({ id, get label() { return t("mode." + id); }, get hint() { return t("mode." + id + ".hint"); } }));

const TABS = {
  easy: [
    { id: "home", label: "tab.home", icon: "running", target: "easy:home" },
    { id: "activity", label: "tab.activity", icon: "info", target: "easy:activity" },
    { id: "learn", label: "tab.learn", icon: "help", target: "easy:learn" },
    { id: "safety", label: "tab.safety", icon: "attention", target: "easy:safety" },
  ],
  standard: [
    { id: "overview", label: "tab.home", icon: "running", target: "#sec-overview" },
    { id: "positions", label: "tab.positions", icon: "up", target: "#sec-positions" },
    { id: "risk", label: "tab.risk", icon: "attention", target: "#sec-risk" },
    { id: "alerts", label: "tab.alerts", icon: "info", target: "#sec-activity" },
    { id: "more", label: "tab.more", icon: "ask", target: "#sec-controls" },
  ],
};
TABS.pro = [...TABS.standard.slice(0, 4), { id: "journal", label: "tab.journal", icon: "ask", target: "#sec-journal" }];

let state = { mode: "easy", api: null, refresh: () => {}, status: null, savePrefs: async () => {} };

// what other screens (Safety, Learn) need from the shell: the API caller, a refresh, and saving display preferences
export const ctx = { api: async () => ({}), refresh: () => {}, savePrefs: async () => ({}), getPrefs: () => ({}) };

export function applyTheme(theme) {
  if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;  // follow the system
}

// ------------------------------------------------------------------ modes
// Connecting a broker and its practice gate are reached from links in every mode, so they are shown in every mode.
const overMode = () => /^#\/(connect|gate)/.test(location.hash);

function place(screen) {
  const easy = state.mode === "easy" || overMode();
  $("easy").classList.toggle("hidden", !easy);
  $("app").classList.toggle("hidden", easy);
  if (easy) showEasyScreen(screen || currentEasyScreen());
}

export function applyMode(mode, { screen } = {}) {
  state.mode = MODES.some((m) => m.id === mode) ? mode : "easy";
  document.body.dataset.uiMode = state.mode;
  $("app").classList.toggle("pro", state.mode === "pro");
  for (const s of document.querySelectorAll("[data-tier=pro]")) s.hidden = state.mode !== "pro";
  for (const b of $("ui-mode").querySelectorAll("[role=radio]")) {
    const on = b.dataset.mode === state.mode;
    b.setAttribute("aria-checked", String(on));
    b.tabIndex = on ? 0 : -1;
  }
  renderTabbar();
  place(screen);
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
  if (overMode() && mode !== "easy") history.replaceState(null, "", location.pathname);  // a chosen view is shown, not left behind
  applyMode(mode);
  try { await state.savePrefs({ ui_mode: mode }); } catch (_) { toast("Couldn't save this choice; it applies until you reload.", { tone: "attention" }); }
}

// ------------------------------------------------------------------ Easy screens and the section bar
export function currentEasyScreen() {
  const m = location.hash.match(/^#\/(home|activity|learn|safety|connect|gate)/);
  return m ? m[1] : "home";
}
// The account views (Task 9) sit above every mode: while one is open, the Easy screens leave the address alone.
export const isAccountRoute = () => /^#\/(accounts|account\/|trade)/.test(location.hash);

export function showEasyScreen(name) {
  if (isAccountRoute()) return;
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
  const desk = h("a", { href: "/hamza", class: "tab-desk" }, icon("running"), h("span", {}, t("tab.desk")));  // computer screens only (sidebar.css)
  bar.replaceChildren(desk, ...TABS[state.mode].map((tab) => h("a", {
    href: tab.target.startsWith("easy:") ? "#/" + tab.id : tab.target, dataset: { tab: tab.id },
    onclick: (e) => {
      if (tab.target.startsWith("easy:")) { if (!isAccountRoute()) { e.preventDefault(); showEasyScreen(tab.id); window.scrollTo(0, 0); } return; }
      for (const a of bar.querySelectorAll("a")) a.setAttribute("aria-current", a === e.currentTarget ? "page" : "false");
    },
  }, icon(tab.icon), h("span", {}, t(tab.label)))));
}

// ------------------------------------------------------------------ top bar: broker pills
const brokerWord = (s) => (["connected", "reconnecting", "login_needed", "new_orders_paused"].includes(s) ? t("broker." + s) : s);
export function renderBrokers(brokers = []) {
  $("broker-pills").replaceChildren(...brokers.map((b) => h("span", {
    class: `broker-pill broker-${b.state}`, title: b.detail || brokerWord(b.state),
  }, icon(b.state === "connected" ? "running" : b.state === "reconnecting" ? "paused" : "attention"),
  h("span", { class: "broker-name" }, b.name), h("span", { class: "broker-word" }, brokerWord(b.state)))));
}

// ------------------------------------------------------------------ the kill switch: one tap from anywhere
export async function openKillSheet() {
  const status = state.status || {};
  const armed = !status.kill_switch || status.kill_switch === "armed";
  const choice = await new Promise((resolve) => {
    const before = document.activeElement;
    const title = h("h2", { id: "kill-sheet-title" }, armed ? t("kill.title") : t("kill.title.stopped"));
    const options = armed
      ? [
          Button({ label: t("kill.freeze"), sub: t("kill.freeze.sub"), variant: "freeze", onClick: () => done("freeze") }),
          Button({ label: t("kill.flatten"), sub: t("kill.flatten.sub"), variant: "danger", onClick: () => done("flatten") }),
        ]
      : [Button({ label: t("kill.rearm"), sub: t("kill.rearm.sub"), variant: "primary", onClick: () => done("rearm") })];
    const cancel = Button({ label: t("kill.cancel"), onClick: () => done(null) });
    const sheet = h("div", { class: "k-sheet kill-sheet", role: "dialog", "aria-modal": "true", "aria-labelledby": "kill-sheet-title" },
      h("div", { class: "k-sheet-grip", "aria-hidden": "true" }), title,
      h("p", { class: "k-muted" }, armed ? t("kill.choose") : t("risk.kill.state", { state: status.kill_switch })),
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
    freeze: { title: t("risk.freeze.title"), tone: "freeze", confirmLabel: t("risk.freeze.confirm"),
      summary: [t("risk.freeze.1"), t("risk.freeze.2"), t("risk.freeze.3")] },
    flatten: { title: t("risk.flatten.title"), tone: "danger", confirmLabel: t("risk.flatten.confirm"),
      summary: [t("risk.flatten.1"), t("risk.flatten.2"), t("risk.flatten.3")] },
    rearm: { title: t("risk.rearm.title"), needsCode: true, confirmLabel: t("risk.rearm.confirm"),
      summary: [t("risk.rearm.1"), t("risk.rearm.2")] },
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
  $("kill-btn").replaceChildren(icon("power"), h("span", { class: "bar-btn-text" }, t("bar.stop")));
  $("kill-btn").onclick = openKillSheet;
  $("kill-handle").replaceChildren(icon("power"), h("span", {}, t("bar.stop")));
  $("kill-handle").onclick = openKillSheet;
  $("ask-btn").replaceChildren(icon("ask"), h("span", { class: "bar-btn-text" }, t("bar.ask")));
  $("ask-btn").onclick = onAsk;
  $("shell-tools").classList.remove("hidden");
  $("kill-handle").classList.remove("hidden");
  $("tabbar").classList.remove("hidden");
  window.addEventListener("hashchange", () => {
    place();
    if (state.mode !== "easy" && /^#sec-/.test(location.hash)) $(location.hash.slice(1))?.scrollIntoView();  // it was hidden a moment ago
  });
  // a link from the trading desk's sidebar asks for one of the Easy screens, whatever the saved mode (nothing is saved)
  const fromDesk = new URLSearchParams(location.search).get("view") === "easy";
  if (fromDesk) history.replaceState(null, "", location.pathname + location.hash);
  applyMode(fromDesk ? "easy" : prefs.ui_mode || "easy");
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
    $(id).querySelector("span:last-child").textContent = stopped ? t("bar.stopped") : t("bar.stop");
  }
}
