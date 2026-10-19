// Learn (Task 8, Phase 4.5): short lessons with demos that use the customer's own settings, plus a searchable glossary.
// Lessons and the glossary are data files (lessons.json, glossary.json) so the seller can edit them. The same glossary powers
// every Term tooltip in the interface. Demos show limits the customer already has; they never predict a result.
import { ctx, seeDetails } from "/static/shell.js";
import { celebrate } from "/static/moments.js";
import { h, s, icon, Button, GuideBubble, Term, EmptyState, ErrorState, Skeleton, toast, money, fmt } from "/static/components.js";

const $ = (id) => document.getElementById(id);
const content = { lessons: [], terms: new Map(), ready: false, failed: false };
const account = { equity: null, currency: "", limits: null, profiles: null };
let prefsApi = { get: () => ({}), save: async () => {} };

export async function loadContent() {
  if (content.ready || content.failed) return;
  try {
    const [lessons, glossary] = await Promise.all([fetch("/static/lessons.json").then((r) => r.json()), fetch("/static/glossary.json").then((r) => r.json())]);
    content.lessons = lessons.lessons;
    content.terms = new Map(glossary.terms.map((t) => [t.id, t]));
    content.ready = true;
  } catch (_) {
    content.failed = true;
  }
}

// A jargon word that explains itself; falls back to plain text if the glossary hasn't loaded or the id is unknown.
export function T(id, label) {
  const t = content.terms.get(id);
  return t ? Term({ term: t.term, definition: t.definition, label }) : document.createTextNode(label || id);
}

export function setAccount({ equity, currency, limits }) {
  account.equity = Number(equity);
  account.currency = currency || "";
  account.limits = limits || null;
}
export function setPrefsApi(api) { prefsApi = api; }
export function setProfiles(p) { account.profiles = p; }

const done = () => new Set((prefsApi.get().setup || {}).lessons_done || []);
const amount = (v) => (Number.isFinite(v) ? money(v, account.currency) : "your account value");

// ------------------------------------------------------------------ demos (all labelled as examples)
const EXAMPLE = () => h("p", { class: "demo-label" }, "Example using your own settings. A limit, not a prediction.");

function riskSlider() {
  const start = account.limits ? Number(account.limits.risk_per_trade_pct) : 0.5;
  const out = h("p", { class: "demo-out", "aria-live": "polite" });
  const range = h("input", { type: "range", min: "0.1", max: "2", step: "0.05", value: String(start), "aria-label": "Risk per trade, percent of your account", class: "demo-range" });
  const draw = () => {
    const pct = Number(range.value);
    const cost = Number.isFinite(account.equity) ? (account.equity * pct) / 100 : NaN;
    out.replaceChildren(h("strong", {}, `${fmt(pct)}%`), " of your account is about ", h("strong", {}, amount(cost)), ". That is what one trade is built to lose if it hits its stop. A fast market can fill a stop at a worse price, so the real loss can be a little more.");
  };
  range.addEventListener("input", draw);
  draw();
  return h("div", { class: "demo" }, EXAMPLE(), h("label", { class: "demo-field" }, "Risk per trade", range), out,
    h("p", { class: "note small" }, account.limits ? `Your profile (${account.limits.profile}) is set to ${fmt(account.limits.risk_per_trade_pct)}%.` : ""));
}

function stopPicture() {
  const svg = s("svg", { viewBox: "0 0 300 130", class: "demo-svg", role: "img", "aria-label": "Example: a price falls from 100 to a stop at 98, where the position is closed" },
    s("line", { x1: 10, y1: 100, x2: 290, y2: 100, class: "demo-stop" }),
    s("path", { d: "M10,30 L90,22 L140,40 L190,70 L250,100", class: "demo-line" }),
    s("circle", { cx: 250, cy: 100, r: 5, class: "demo-dot" }),
    s("text", { x: 12, y: 24, class: "demo-text" }, "bought at 100"),
    s("text", { x: 12, y: 118, class: "demo-text" }, "protective stop at 98: the position is closed here"));
  return h("div", { class: "demo" }, h("p", { class: "demo-label" }, "Example, not a prediction. The numbers are made up."), svg,
    h("p", { class: "note small" }, "In a fast market the stop can fill below 98. The picture shows the idea, not a guarantee."));
}

function sizePicture() {
  const risk = account.limits && Number.isFinite(account.equity) ? (account.equity * Number(account.limits.risk_per_trade_pct)) / 100 : NaN;
  const out = h("p", { class: "demo-out", "aria-live": "polite" });
  const range = h("input", { type: "range", min: "0.5", max: "10", step: "0.5", value: "2", "aria-label": "How far the stop is from the price, percent", class: "demo-range" });
  const draw = () => {
    const d = Number(range.value);
    out.replaceChildren("With the stop ", h("strong", {}, `${fmt(d)}%`), " away and a risk of ", h("strong", {}, amount(risk)), ", the position would be about ", h("strong", {}, amount(risk / (d / 100))), ". A closer stop allows a larger position for the same risk. Other limits can make it smaller.");
  };
  range.addEventListener("input", draw);
  draw();
  return h("div", { class: "demo" }, EXAMPLE(), h("label", { class: "demo-field" }, "Stop distance", range), out);
}

function limitsTable() {
  const l = account.limits;
  const rows = l ? [["Daily loss limit", l.max_daily_loss_pct, "pauses new trades for the day"], ["Weekly loss limit", l.max_weekly_loss_pct, "pauses new trades for the week"], ["Drawdown limit", l.max_drawdown_pct, "stops trading until you re-arm"]] : [];
  return h("div", { class: "demo" }, EXAMPLE(), rows.length
    ? h("table", { class: "demo-table" }, h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Limit"), h("th", { scope: "col" }, "Share"), h("th", { scope: "col" }, "On your account"), h("th", { scope: "col" }, "What happens"))),
      h("tbody", {}, rows.map(([name, pct, what]) => h("tr", {}, h("td", {}, name), h("td", {}, `${fmt(pct)}%`), h("td", {}, amount((account.equity * Number(pct)) / 100)), h("td", {}, what)))))
    : EmptyState({ title: "Your limits aren't available right now" }));
}

function profilesTable() {
  const p = account.profiles;
  if (!p) return h("div", { class: "demo" }, EXAMPLE(), EmptyState({ title: "The profiles aren't available right now" }));
  const names = ["conservative", "balanced", "aggressive"];
  const row = (label, key, isMoney) => h("tr", {}, h("th", { scope: "row" }, label), names.map((n) => h("td", {}, isMoney ? [h("span", { class: "cell-pct" }, `${fmt(p[n][key])}%`), h("span", { class: "cell-amt" }, amount((account.equity * Number(p[n][key])) / 100))] : `${fmt(p[n][key])}`)));
  return h("div", { class: "demo" }, EXAMPLE(),
    h("div", { class: "scroll" }, h("table", { class: "demo-table" },
      h("thead", {}, h("tr", {}, h("th", { scope: "col" }, ""), names.map((n) => h("th", { scope: "col" }, n[0].toUpperCase() + n.slice(1) + (account.limits && account.limits.profile === n ? " (yours)" : ""))))),
      h("tbody", {}, row("Risk per trade", "risk_per_trade_pct", true), row("Daily loss limit", "max_daily_loss_pct", true), row("Weekly loss limit", "max_weekly_loss_pct", true),
        row("Drawdown limit", "max_drawdown_pct", true), row("Most open positions", "max_open_positions", false)))));
}

const DEMOS = { "risk-slider": riskSlider, "stop-picture": stopPicture, "size-picture": sizePicture, "limits-table": limitsTable, "profiles-table": profilesTable };

// ------------------------------------------------------------------ screens
function route() {
  const m = location.hash.match(/^#\/learn(?:\/([a-z-]+))?/);
  return m && m[1] ? m[1] : "";
}

async function markDone(lesson) {
  const setup = { ...(prefsApi.get().setup || { tried_paper: false, first_lesson_done: false, lessons_done: [] }) };
  if (!setup.lessons_done.includes(lesson.id)) setup.lessons_done = [...setup.lessons_done, lesson.id];
  const first = !setup.first_lesson_done;
  setup.first_lesson_done = true;
  try {
    await prefsApi.save({ setup });
    // a setup milestone may be acknowledged (never a trading result): one short, calm line
    if (first) celebrate("lesson"); else toast("Lesson marked as done.", { tone: "done" });
  } catch (_) {
    toast("Couldn't save your progress.", { tone: "attention" });
  }
  renderLearn();
}

function lessonCard(l) {
  const finished = done().has(l.id);
  return h("li", {}, h("a", { class: "lesson-card", href: "#/learn/" + l.id },
    h("span", { class: "lesson-main" }, h("strong", {}, l.title), h("span", { class: "k-muted" }, l.summary)),
    h("span", { class: "lesson-meta" }, finished ? [icon("check"), h("span", {}, "Done")] : h("span", {}, `${l.minutes} min`))));
}

function lessonView(l) {
  const idx = content.lessons.findIndex((x) => x.id === l.id);
  const next = content.lessons[idx + 1];
  return h("section", { class: "k-card lesson", "aria-labelledby": "lesson-h" },
    h("a", { href: "#/learn", class: "see-details back" }, "‹ All lessons"),
    h("h2", { id: "lesson-h", class: "lesson-title" }, l.title),
    h("p", { class: "k-muted" }, `About ${l.minutes} minutes`),
    ctx.getPrefs().guide_visible === false ? null : GuideBubble({ text: `Here's a two-minute lesson. ${l.summary}`, tone: "calm" }),
    l.steps.map((st) => h("div", { class: "lesson-step" }, h("h3", {}, st.heading), h("p", {}, st.body))),
    l.demo && DEMOS[l.demo] ? DEMOS[l.demo]() : null,
    l.terms.length ? h("p", { class: "lesson-terms" }, h("strong", {}, "Words in this lesson: "), l.terms.flatMap((id, i) => [i ? ", " : "", T(id)])) : null,
    h("div", { class: "row" }, done().has(l.id) ? h("p", { class: "k-muted" }, "You've finished this lesson.") : Button({ label: "Mark as done", variant: "primary", onClick: () => markDone(l) }),
      next ? h("a", { href: "#/learn/" + next.id, class: "see-details" }, "Next: " + next.title, " ›") : null),
    h("p", { class: "note small" }, "Trading involves risk, including the loss of money you put in. Lessons explain how the bot works. They are not investment advice."));
}

function glossaryView(query) {
  const q = query.trim().toLowerCase();
  const all = [...content.terms.values()].sort((a, b) => a.term.localeCompare(b.term));
  const hits = q ? all.filter((t) => (t.term + " " + t.definition).toLowerCase().includes(q)) : all;
  const input = h("input", { type: "search", class: "k-input glossary-search", placeholder: "Search words", "aria-label": "Search the glossary", value: query });
  const list = h("dl", { class: "glossary-list" }, hits.length ? hits.flatMap((t) => [h("dt", {}, t.term), h("dd", {}, t.definition, " ", t.see ? h("a", { href: "#/learn/" + t.see }, "Learn more") : null)]) : [h("dd", {}, "No word matches that.")]);
  input.addEventListener("input", () => { glossaryState.q = input.value; const fresh = glossaryView(input.value); $("easy-learn").replaceChildren(fresh); $("easy-learn").querySelector(".glossary-search").focus(); const el = $("easy-learn").querySelector(".glossary-search"); el.setSelectionRange(el.value.length, el.value.length); });
  return h("section", { class: "k-card", "aria-labelledby": "gloss-h" }, h("a", { href: "#/learn", class: "see-details back" }, "‹ All lessons"), h("h2", { id: "gloss-h" }, "Glossary"), input, list);
}
const glossaryState = { q: "" };

export function renderLearn() {
  const root = $("easy-learn");
  if (!content.ready) { root.replaceChildren(h("section", { class: "k-card" }, content.failed ? ErrorState({ what: "The lessons couldn't load.", fix: "Check your connection and reopen the page." }) : Skeleton({ lines: 4 }))); return; }
  const r = route();
  if (r === "glossary") { root.replaceChildren(glossaryView(glossaryState.q)); return; }
  const lesson = content.lessons.find((l) => l.id === r);
  if (lesson) { root.replaceChildren(lessonView(lesson)); return; }
  const finished = content.lessons.filter((l) => done().has(l.id)).length;
  root.replaceChildren(h("section", { class: "k-card" }, h("h2", {}, "Learn"),
    h("p", { class: "k-muted" }, `${finished} of ${content.lessons.length} lessons done. Each takes about two minutes and uses your own settings.`),
    h("ul", { class: "lesson-list" }, content.lessons.map(lessonCard)),
    h("a", { href: "#/learn/glossary", class: "learn-link" }, "Look up a word in the glossary", " ›"),
    h("div", {}, h("a", { href: "#sec-overview", class: "see-details", onclick: (e) => { e.preventDefault(); seeDetails("sec-overview"); } }, "See the details", " ›"))));
}

export function initLearn() {
  window.addEventListener("hashchange", () => { if (location.hash.startsWith("#/learn")) { renderLearn(); window.scrollTo(0, 0); } });
  loadContent().then(renderLearn);
}
