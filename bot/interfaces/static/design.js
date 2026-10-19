// The /design gallery: every component in every state, with illustrative data only.
import {
  h, icon, Button, Card, Panel, StatusCard, Meter, Gauge, Toggle, ModeBanner, StepCard, Term, toast, confirmSheet, Skeleton,
  EmptyState, ErrorState, Tabs, DataTable, EquityChart, Sparkline, GateView, GuideBubble, Private, PrivacyToggle, Change, money,
} from "/static/components.js";
import { initI18n } from "/static/i18n.js";

await initI18n();  // the components read their words from the message catalogue

const gallery = document.getElementById("d-gallery");
const toc = document.getElementById("d-toc");

function section(id, title, note, states, wide = false) {
  toc.append(h("a", { href: "#" + id }, title));
  gallery.append(h("section", { class: "d-section", id, "aria-labelledby": id + "-h" },
    h("h2", { id: id + "-h" }, title), note ? h("p", {}, note) : null,
    h("div", { class: wide ? "d-states d-states-wide" : "d-states" }, states.map(([label, node]) => h("div", { class: "d-state" }, h("span", { class: "d-state-label" }, label), node)))));
}

// ------------------------------------------------------------------ controls: theme, direction
const controls = document.getElementById("d-controls");
const theme = h("select", { "aria-label": "Theme" }, ["system", "light", "dark"].map((t) => h("option", { value: t }, "Theme: " + t)));
theme.addEventListener("change", () => {
  if (theme.value === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme.value;
});
const dir = Button({ label: "Right-to-left", variant: "quiet", onClick: () => {
  const rtl = document.documentElement.dir !== "rtl";
  document.documentElement.dir = rtl ? "rtl" : "ltr";
  dir.querySelector(".k-btn-label").textContent = rtl ? "Left-to-right" : "Right-to-left";
} });
controls.append(theme, dir);

// ------------------------------------------------------------------ foundations
const swatch = (token) => { const i = h("i", {}); i.style.background = `var(${token})`; return h("div", { class: "d-swatch" }, i, h("span", {}, token)); };
section("colour", "Colour", "Status colours always come with an icon and a word. Money is shown in the text colour, whichever way it moves.", [
  ["Surfaces and text", h("div", { class: "d-swatches" }, ["--c-bg", "--c-surface", "--c-surface-2", "--c-line", "--c-text", "--c-muted"].map(swatch))],
  ["Brand", h("div", { class: "d-swatches" }, ["--c-ink", "--c-ink-2", "--c-accent", "--c-accent-text", "--c-ember"].map(swatch))],
  ["Mode and status", h("div", { class: "d-swatches" }, ["--c-paper", "--c-live", "--c-ok", "--c-warn", "--c-freeze"].map(swatch))],
]);
const typeRow = (token, text) => { const p = h("p", {}, text); p.style.fontSize = `var(${token})`; return h("div", {}, h("span", { class: "d-state-label" }, token), p); };
section("type", "Type", null, [["Scale", h("div", { class: "d-type" },
  typeRow("--t-2xl", "24,992.17"), typeRow("--t-xl", "Account value"), typeRow("--t-l", "Everything is running normally"),
  typeRow("--t-m", "Body text for explanations and lessons."), typeRow("--t-s", "Secondary text and button sub-labels."), typeRow("--t-xs", "CAPTIONS AND TABLE HEADERS"))]]);

// ------------------------------------------------------------------ components
section("button", "Button", "Primary for the one main action, quiet for everything else, danger for flatten. Freeze has its own colour.", [
  ["Primary", Button({ label: "Test connection", variant: "primary" })],
  ["Quiet", Button({ label: "See the details", variant: "quiet" })],
  ["Danger", Button({ label: "Flatten", sub: "close everything", variant: "danger" })],
  ["Freeze", Button({ label: "Freeze", sub: "stop new orders", variant: "freeze" })],
  ["Loading", (() => { const b = Button({ label: "Testing", variant: "primary" }); b.setBusy(true); return b; })()],
  ["Disabled", Button({ label: "Go live", variant: "primary", disabled: true })],
]);

section("card", "Card and Panel", null, [
  ["Ready", Card({ title: "Positions", body: h("p", {}, "Three open positions, each with its own stop.") })],
  ["Loading", Card({ title: "Positions", state: "loading" })],
  ["Empty", Card({ title: "Positions", state: "empty", empty: { title: "No open positions", body: "When the bot buys something, it appears here with its stop." } })],
  ["Error", Card({ title: "Positions", state: "error", error: { what: "Positions couldn't load.", fix: "Your broker didn't answer. The bot keeps its stops in place; this retries in a few seconds." } })],
  ["Panel", Panel({ title: "Why this happened", body: h("p", {}, "The order would have used more of your account than your profile allows for one instrument.") })],
]);

section("status", "StatusCard", "One sentence about the bot and one action. The icon and the word carry the state, not only the colour.", [
  ["Calm", StatusCard({ tone: "calm", title: "Everything is running normally", detail: "Checked 12 seconds ago.", action: { label: "Pause" } })],
  ["Paused", StatusCard({ tone: "paused", title: "Paused by you", detail: "No new trades until you resume. Open positions keep their stops.", action: { label: "Resume", variant: "primary" } })],
  ["Stopped", StatusCard({ tone: "stopped", title: "Stopped for today: daily loss limit reached", detail: "New trades start again tomorrow. Open positions keep their stops.", action: { label: "What does this mean?" } })],
  ["Needs attention", StatusCard({ tone: "attention", title: "Needs your attention: your broker login expired", detail: "The bot can't place or change orders until you log in again.", action: { label: "Log in again", variant: "primary" } })],
  ["Loading", StatusCard({ state: "loading" })],
  ["Error", StatusCard({ state: "error" })],
]);

section("meter", "Meter and Gauge", "How much of a limit is used, with a word for how close it is.", [
  ["Low", Meter({ label: "Today's loss limit", value: 0.4, max: 2, unit: "%" })],
  ["Getting close", Meter({ label: "Today's loss limit", value: 1.5, max: 2, unit: "%" })],
  ["At the limit", Meter({ label: "Today's loss limit", value: 2, max: 2, unit: "%" })],
  ["Loading", Meter({ label: "Today's loss limit", state: "loading" })],
  ["Error", Meter({ label: "Today's loss limit", state: "error" })],
  ["Gauge", Gauge({ label: "Open positions", value: 3, max: 12 })],
]);

section("toggle", "Toggle and ModeBanner", null, [
  ["Off", Toggle({ label: "Sounds", description: "Three quiet sounds, off by default" })],
  ["On", Toggle({ label: "Hide amounts by default", checked: true })],
  ["PAPER", ModeBanner({ mode: "paper" })],
  ["LIVE", ModeBanner({ mode: "live" })],
]);

section("step", "StepCard", "For wizards. Each step says why it matters.", [
  ["Done", StepCard({ step: 1, total: 4, status: "done", title: "Open your broker's API page" })],
  ["Current", StepCard({ step: 2, total: 4, status: "current", title: "Create a key with trading only", why: "A key that can't withdraw money can't empty your account, even if someone copies it.", body: Button({ label: "I've done this", variant: "primary" }) })],
  ["Next", StepCard({ step: 3, total: 4, status: "next", title: "Paste the key and test it" })],
]);

section("term", "Term", "Hover, focus or tap any underlined word for its meaning. The same glossary powers the Learn screen.", [
  ["Inline", h("p", {}, "Your ", Term({ term: "drawdown", definition: "How far your account has fallen from its highest value, as a percentage." }), " is 1.4% today.")],
]);

section("toast", "Toast", "Short, polite confirmations of something you did. Never used for trading results.", [
  ["Info", Button({ label: "Show an info toast", onClick: () => toast("Settings saved.") })],
  ["Done", Button({ label: "Show a done toast", onClick: () => toast("Broker connected.", { tone: "done" }) })],
  ["Attention", Button({ label: "Show an attention toast", onClick: () => toast("Couldn't reach your broker. Retrying.", { tone: "attention" }) })],
]);

section("confirm", "ConfirmSheet", "Every action that trades, changes settings or connects a broker says exactly what will happen first.", [
  ["Freeze", Button({ label: "Freeze", variant: "freeze", onClick: async () => {
    const r = await confirmSheet({ title: "Freeze trading?", tone: "freeze", confirmLabel: "Freeze now",
      summary: ["Working orders are cancelled.", "No new orders are sent.", "Open positions stay open and keep their stops."] });
    toast(r.confirmed ? "Example only: nothing was frozen." : "Cancelled.");
  } })],
  ["Flatten", Button({ label: "Flatten", variant: "danger", onClick: async () => {
    const r = await confirmSheet({ title: "Close every position?", tone: "danger", confirmLabel: "Close everything",
      summary: ["Every open position is closed at the market price.", "Trading stops until you re-arm it with your authenticator code.", "Market orders can fill at a worse price than shown."] });
    toast(r.confirmed ? "Example only: nothing was closed." : "Cancelled.");
  } })],
  ["With a code", Button({ label: "Re-arm", onClick: async () => {
    const r = await confirmSheet({ title: "Re-arm trading?", needsCode: true, confirmLabel: "Re-arm", summary: ["The bot may send new orders again."] });
    toast(r.confirmed ? "Example only: nothing was re-armed." : "Cancelled.");
  } })],
]);

section("skeleton", "Skeleton, EmptyState, ErrorState", "Empty states say what to do next; errors say what went wrong and how to fix it.", [
  ["Skeleton", Skeleton({ lines: 4 })],
  ["Empty", EmptyState({ title: "No activity yet today", body: "When the bot considers a trade, you'll see what it did and why.", action: { label: "Learn what the bot does" } })],
  ["Error", ErrorState({ what: "The broker rejected the key.", fix: "Open the key's permissions on your broker's site and turn on 'Read orders'.", retry: () => toast("Example only.") })],
]);

section("tabs", "Tabs", "Arrow keys move between tabs (they follow the reading direction in right-to-left).", [
  ["Ready", Tabs({ label: "Activity filter", tabs: [
    { id: "all", label: "All", panel: h("p", {}, "Everything that happened.") },
    { id: "trades", label: "Trades", panel: h("p", {}, "Orders and fills only.") },
    { id: "safety", label: "Safety", panel: h("p", {}, "Limits, stops and the kill switch.") }] })],
]);

const cols = [
  { key: "instrument", label: "Instrument" },
  { key: "qty", label: "Quantity", align: "end" },
  { key: "stop", label: "Stop", align: "end", format: (v) => money(v) },
  { key: "change", label: "Change", align: "end", sortable: true, render: (r) => Change(r.change) },
];
const rows = [
  { instrument: "BTC-USDT", qty: "0.0472", stop: "61610.75", change: "-0.72" },
  { instrument: "ETH-USDT", qty: "0.9526", stop: "3031.66", change: "4.10" },
  { instrument: "SOL-USDT", qty: "20.8333", stop: "136.44", change: "-2.51" },
];
section("table", "DataTable", "Sortable headers; on a phone each row becomes a card.", [
  ["Ready (illustrative)", DataTable({ caption: "Open positions (illustrative)", columns: cols, rows, sortKey: "instrument" })],
  ["Loading", DataTable({ columns: cols, state: "loading" })],
  ["Empty", DataTable({ columns: cols, rows: [], empty: { title: "No open positions" } })],
  ["Error", DataTable({ columns: cols, state: "error", error: { what: "Positions couldn't load.", fix: "This retries by itself." } })],
], true);

const pts = [24310, 24402, 24360, 24521, 24480, 24610, 24590, 24702, 24655, 24992].map((v, i) => ({ t: i, v }));
section("chart", "EquityChart and Sparkline", "One series, labelled ends, a text summary for screen readers, and a clear mark when data is illustrative.", [
  ["Ready", EquityChart({ points: pts, currency: "USDT", illustrative: true })],
  ["Loading", EquityChart({ state: "loading" })],
  ["Empty", EquityChart({ points: [] })],
  ["Error", EquityChart({ state: "error" })],
  ["Sparkline", h("p", {}, "This week ", Sparkline({ values: [3, 4, 3.5, 5, 4.8, 6], label: "This week (illustrative)" }))],
], true);

section("gate", "GateView", "Every order meets the gate. The animated version is the signature view (Phase 6).", [
  ["Ready (illustrative)", GateView({ items: [
    { id: 1, label: "Buy 0.05 BTC", outcome: "approved", reason: "within every limit" },
    { id: 2, label: "Buy 2 ETH", outcome: "rejected", reason: "price too far from the plan" },
    { id: 3, label: "Buy 10 SOL", outcome: "pending" }] })],
  ["Empty", GateView({ items: [] })],
  ["Loading", GateView({ state: "loading" })],
  ["Error", GateView({ state: "error" })],
], true);

section("guide", "GuideBubble", "The kestrel guide. It can be hidden, never covers a warning, and always says what it's based on.", [
  ["First of the session", GuideBubble({ text: "The bot bought a small amount of BTC and placed a stop below the price, so a fall is limited to about 0.5% of your account.",
    basedOn: [{ label: "journal event 4812", href: "#" }, { label: "your Balanced profile", href: "#" }], firstOfSession: true, onHide: () => toast("The guide can be turned back on in Safety.") })],
  ["Plain", GuideBubble({ text: "Welcome. Let's connect your broker first; it takes about five minutes." })],
]);

const privacy = PrivacyToggle({});
section("privacy", "PrivacyMask", "Blurs amounts on screen and hides them from screen readers until you show them again.", [
  ["Toggle", h("div", { class: "d-row" }, privacy, h("strong", {}, Private("24,992.17 USDT")))],
]);

section("icons", "Icons", "Line icons on a 24 px grid, one meaning each.", [
  ["Set", h("div", { class: "d-row" }, ["running", "paused", "stopped", "attention", "power", "up", "down", "help", "eye", "check", "info", "ask"].map((n) => h("span", { class: "d-row" }, icon(n), n)))],
]);
