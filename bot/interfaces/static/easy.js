// Easy mode (Task 8): few screens, plain words, the same limits and checks underneath.
// Every screen has a "See the details" link to the Standard view of the same thing.
import { h, icon, Button, GuideBubble, StatusCard, Meter, Private, EmptyState, ErrorState, Skeleton, Tabs, money } from "/static/components.js";
import { ctx, seeDetails, openKillSheet, showEasyScreen } from "/static/shell.js";
import { soundForActivity } from "/static/moments.js";
import { T, renderLearn } from "/static/learn.js";
import { renderSafety } from "/static/safety.js";
import { t, locale } from "/static/i18n.js";

const $ = (id) => document.getElementById(id);

// ------------------------------------------------------------------ what the bot is doing, in one sentence
export function statusSentence(status, ctx = {}) {
  const brokers = status.brokers || [];
  const login = brokers.find((b) => b.state === "login_needed");
  const reconnecting = brokers.find((b) => b.state === "reconnecting");
  const pausedByUser = (status.strategies || []).filter((s) => s.paused && s.paused_by !== "breaker");
  if (status.kill_switch && status.kill_switch !== "armed") {
    return { tone: "stopped", title: status.kill_switch === "flattened" ? "Stopped: every position was closed with the kill switch" : "Stopped: trading is frozen with the kill switch",
      detail: "No new orders are sent until you re-arm it. Open positions keep their protective stops.", action: { label: "Re-arm or review", onClick: openKillSheet } };
  }
  if (login) {
    return { tone: "attention", title: `Needs your attention: your ${login.name} login expired`,
      detail: "The bot can't place or change orders there until you log in again. Stops already at the broker stay in place.",
      action: { label: "See what to do", onClick: () => seeDetails("sec-reconciliation") } };
  }
  if (status.drawdown_halt) {
    return { tone: "stopped", title: "Stopped: the account fell to its drawdown limit",
      detail: "New trades wait until you review and re-arm. This is a limit you chose, doing its job.", action: { label: "What does this mean?", onClick: () => showEasyScreen("learn") } };
  }
  if (status.daily_halt) {
    return { tone: "stopped", title: "Stopped for today: daily loss limit reached",
      detail: "New trades start again at the next session. Open positions keep their stops.", action: { label: "What does this mean?", onClick: () => showEasyScreen("learn") } };
  }
  if (status.weekly_halt) {
    return { tone: "stopped", title: "Stopped for this week: weekly loss limit reached",
      detail: "New trades start again next week. Open positions keep their stops.", action: { label: "What does this mean?", onClick: () => showEasyScreen("learn") } };
  }
  if (reconnecting) {
    return { tone: "attention", title: t("home.status.reconnecting", { broker: reconnecting.name }),
      detail: "The connection dropped; the bot is retrying by itself. You don't need to do anything yet.", action: { label: "See the details", onClick: () => seeDetails("sec-reconciliation") } };
  }
  if (!status.trading_active) {
    return { tone: "paused", title: t("home.status.paused"), detail: "No new trades until it's started again.",
      action: { label: "See the details", onClick: () => seeDetails("sec-mode") } };
  }
  if (pausedByUser.length && pausedByUser.length === (status.strategies || []).length) {
    return { tone: "paused", title: "Paused by you", detail: "Every strategy is paused. Open positions keep their stops.",
      action: { label: "Resume", onClick: () => seeDetails("sec-strategies") } };
  }
  return { tone: "calm", title: t("home.status.running"), detail: ctx.checked ? t("home.status.checked", { when: ctx.checked }) : "",
    action: { label: "Pause", onClick: () => seeDetails("sec-strategies") } };
}

const PROFILE_WORDS = {
  conservative: "Conservative", balanced: "Balanced", aggressive: "Aggressive", custom: "Custom",
};
export function profileSentence(limits) {
  if (!limits) return "Your risk profile isn't available right now.";
  const name = PROFILE_WORDS[limits.profile] || limits.profile;
  const pct = Number(limits.risk_per_trade_pct);
  const words = pct === 0.5 ? "about half a percent" : pct === 0.25 ? "about a quarter of a percent" : pct === 1 ? "about one percent" : `about ${pct}%`;
  return `${name}: I risk ${words} of your account on each trade, and stop for the day after losing ${Number(limits.max_daily_loss_pct)}%.`;
}

function seeLink(sectionId, label = t("home.details")) {
  return h("a", { href: "#" + sectionId, class: "see-details", onclick: (e) => { e.preventDefault(); seeDetails(sectionId); } }, label, " ›");
}

// ------------------------------------------------------------------ the set-up checklist (milestones only; never trading results)
export function setupItems(status, setup = {}) {
  return [
    { id: "broker", label: t("setup.broker"), done: (status.brokers || []).length > 0, href: "#/connect" },
    { id: "check", label: t("setup.check"), done: !!setup.check_passed, href: "#/safety" },
    { id: "profile", label: t("setup.profile"), done: !!setup.profile_chosen, href: "#/safety" },
    { id: "paper", label: t("setup.paper"), done: !!setup.tried_paper, href: "#/learn/paper-vs-live" },
    { id: "lesson", label: t("setup.lesson"), done: !!setup.first_lesson_done, href: "#/learn" },
  ];
}

// The guide on Home: a set-up tip, or a note on what just happened. It never speaks over a warning, never covers anything, and can
// be hidden here or in Safety.
const TIPS = {
  broker: "Let's connect your broker first. It takes about five minutes, and you can start with practice money.",
  check: "Next, run the start-up check so we know everything is in order.",
  profile: "Choose how much risk feels right for you. You can change it any time.",
  paper: "Practice mode is the gentle way to watch the bot work before any real money is involved.",
  lesson: "A two-minute lesson shows how the bot thinks about risk.",
};
export function guideNote(status, sentence) {
  if (ctx.getPrefs().guide_visible === false) return null;
  if (sentence.tone === "attention" || sentence.tone === "stopped") return null;  // never over a warning
  const next = setupItems(status, ctx.getPrefs().setup || {}).find((i) => !i.done);
  if (next) return { text: t("tip." + next.id), basedOn: [{ label: next.label, href: next.href }] };
  const latest = feed.items.find((i) => i.category === "trade" || i.category === "safety");
  return latest ? { text: t("tip.latest", { summary: latest.summary }), basedOn: [{ label: `Journal event ${latest.seq}`, href: "#/activity" }] } : null;
}
function guideCard(status, sentence) {
  const note = guideNote(status, sentence);
  if (!note) return null;
  return GuideBubble({ ...note, onHide: async () => { try { await ctx.savePrefs({ guide_visible: false }); } catch (_) { /* stays visible */ } ctx.refresh(); } });
}

function setupCard(status) {
  const items = setupItems(status, ctx.getPrefs().setup || {});
  if (items.every((i) => i.done)) return null;  // the card goes away once everything is done
  const done = items.filter((i) => i.done).length;
  return h("section", { class: "k-card setup-card", "aria-labelledby": "setup-h" }, h("h2", { id: "setup-h" }, t("setup.title")),
    h("p", { class: "k-muted" }, t("setup.progress", { done, total: items.length })),
    h("ul", { class: "setup-list" }, items.map((i) => h("li", { class: i.done ? "is-done" : "" },
      h("a", { href: i.href, class: "setup-item" }, i.done ? icon("check") : h("span", { class: "setup-dot", "aria-hidden": "true" }), h("span", {}, i.label), h("span", { class: "visually-hidden" }, i.done ? t("setup.done") : t("setup.todo")))))));
}

// ------------------------------------------------------------------ Home
export function renderHome(data) {
  const { status, pnl, risk, positions } = data;
  const root = $("easy-home");
  if (!status || status.unavailable) { root.replaceChildren(StatusCard({ state: "error" })); return; }
  const currency = pnl && pnl.currency ? pnl.currency : "";
  const daily = risk && risk.utilization ? risk.utilization.find((u) => u.name === "daily_loss") : null;
  const sentence = statusSentence(status, { checked: t("home.status.justnow") });
  root.replaceChildren(
    ...[
    StatusCard(sentence),
    guideCard(status, sentence),
    setupCard(status),
    (status.brokers || []).length === 0
      ? h("section", { class: "k-card" }, h("h2", {}, t("home.connect.title")), h("p", {}, t("home.connect.body")),
          h("a", { href: "#/connect", class: "k-btn k-btn-primary connect-cta" }, t("home.connect.cta")))
      : null,
    h("section", { class: "k-card easy-numbers", "aria-labelledby": "easy-num-h" },
      h("h2", { id: "easy-num-h" }, t("home.account")),
      h("dl", { class: "easy-figures" },
        h("div", {}, h("dt", {}, T("account-value")),
          h("dd", {}, Private(pnl && pnl.equity ? money(pnl.equity, currency) : "—"))),
        h("div", {}, h("dt", {}, T("closed-today")),
          h("dd", {}, Private(pnl ? money(pnl.realized_today, currency) : "—"))),
        h("div", {}, h("dt", {}, T("open-positions")),
          h("dd", {}, String(positions && !positions.unavailable ? positions.length : status.open_positions ?? "—")))),
      seeLink("sec-overview")),
    h("section", { class: "k-card easy-feed", "aria-labelledby": "easy-feed-h" },
      h("h2", { id: "easy-feed-h" }, t("home.feed")),
      h("div", { id: "home-feed" }, homeFeedNode()),
      h("a", { href: "#/activity", class: "see-details" }, t("home.feed.all"), " ›")),
    h("section", { class: "k-card easy-safety", "aria-labelledby": "easy-safe-h" },
      h("h2", { id: "easy-safe-h" }, t("home.safety")),
      h("p", {}, profileSentence(risk && risk.limits)),
      daily ? Meter({ label: "Today's loss limit used", value: daily.current, max: daily.limit, unit: "%" }) : Meter({ label: "Today's loss limit used", state: "error" }),
      h("div", { class: "row" }, Button({ label: t("bar.stop"), sub: t("home.freezeflatten"), variant: "danger", icon: "power", onClick: openKillSheet }), seeLink("sec-risk"))),
    ].filter(Boolean),  // an absent optional card is left out, never written as the word null
  );
}

// ------------------------------------------------------------------ the feed: one plain sentence per event, "Why?" on demand
const feed = { items: [], currency: "", loaded: false, error: false, category: "", more: false, api: null };

function homeFeedNode() {
  if (feed.error && !feed.items.length) return ErrorState({ what: "The latest activity couldn't load.", fix: "This retries by itself." });
  if (!feed.loaded) return Skeleton({ lines: 3 });
  if (!feed.items.length) return EmptyState({ title: t("home.feed.empty"), body: t("activity.empty.body") });
  return h("ul", { class: "feed-list feed-compact" }, feed.items.slice(0, 5).map((i) => feedItem(i, { compact: true })));
}

const TONE_ICON = { ok: "check", attention: "attention", info: "info" };

function timeOf(ts) {
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });
}

export function feedItem(i, { compact = false } = {}) {
  const facts = (i.facts || []).length
    ? h("dl", { class: "feed-facts" }, i.facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])) : null;
  const lesson = i.lesson ? h("a", { href: "#/learn/" + i.lesson, class: "see-details", onclick: (e) => { e.preventDefault(); location.hash = "#/learn/" + i.lesson; } }, t("activity.learn"), " ›") : null;
  const why = h("details", { class: "feed-why" },
    h("summary", {}, t("activity.why")),
    h("div", { class: "feed-why-body" },
      h("p", {}, i.why), h("p", {}, h("strong", {}, t("activity.todo")), i.what_to_do), facts, lesson,
      h("button", { type: "button", class: "k-btn k-btn-quiet", onclick: async () => (await import("/static/ask.js")).openAsk({ eventSeq: i.seq }) }, icon("ask"), t("activity.ask")),
      h("p", { class: "feed-source" }, t("activity.source", { seq: i.source.seq, type: String(i.source.type).replace(/_/g, " ") }))));
  return h("li", { class: `feed-item feed-${i.tone}`, dataset: { seq: String(i.seq) } },
    h("time", { datetime: i.ts, class: "feed-time" }, timeOf(i.ts)),
    h("span", { class: "feed-icon" }, icon(TONE_ICON[i.tone] || "info"), h("span", { class: "visually-hidden" }, i.tone === "ok" ? "Went through." : i.tone === "attention" ? "Needs a look." : "For your information.")),
    h("div", { class: "feed-main" }, h("p", { class: "feed-summary" }, i.summary, i.account ? h("span", { class: "feed-account" }, " · " + i.account) : null), compact ? null : why));
}

export async function refreshFeed(api) {
  feed.api = api;
  try {
    const data = await api("/api/activity?limit=60" + (feed.category ? "&category=" + feed.category : ""));
    feed.items = data.items; feed.currency = data.currency; feed.error = false; feed.more = data.items.length >= 60;
    soundForActivity(data.items);
  } catch (e) {
    if (e.message === "signed out") return;
    feed.error = true;
  }
  feed.loaded = true;
  const slot = $("home-feed");
  if (slot) slot.replaceChildren(homeFeedNode());
  renderActivity();
}

const filtersList = () => [
  { id: "", label: t("activity.all") }, { id: "trade", label: t("activity.trades") }, { id: "safety", label: t("activity.safety") }, { id: "system", label: t("activity.system") }, { id: "settings", label: t("activity.settings") },
];

export function renderActivity() {
  const root = $("easy-activity");
  const open = new Set([...root.querySelectorAll("details[open]")].map((d) => d.closest("li")?.dataset.seq));
  let body;
  if (feed.error && !feed.items.length) body = ErrorState({ what: "The activity feed couldn't load.", fix: "Check the connection at the top of the page. This retries by itself.", retry: () => refreshFeed(feed.api) });
  else if (!feed.loaded) body = Skeleton({ lines: 5 });
  else if (!feed.items.length) body = EmptyState({ title: feed.category ? t("activity.empty.group") : t("activity.empty"), body: t("activity.empty.body") });
  else {
    const list = h("ul", { class: "feed-list" }, feed.items.map((i) => feedItem(i)));
    for (const li of list.querySelectorAll("li")) if (open.has(li.dataset.seq)) li.querySelector("details")?.setAttribute("open", "");
    body = list;
  }
  const filters = h("div", { class: "feed-filters", role: "group", "aria-label": t("activity.show") }, filtersList().map((f) => h("button", {
    type: "button", class: "feed-filter", "aria-pressed": String(feed.category === f.id),
    onclick: () => { feed.category = f.id; feed.loaded = false; renderActivity(); refreshFeed(feed.api); },
  }, f.label)));
  root.replaceChildren(h("section", { class: "k-card" }, h("h2", {}, t("activity.title")), filters, body,
    h("p", { class: "note small" }, t("activity.hidden")),
    h("a", { href: "#/gate", class: "learn-link" }, t("activity.gate"), " ›"), seeLinkNode("sec-activity")));
}
function seeLinkNode(sectionId) { return seeLink(sectionId); }

// ------------------------------------------------------------------ the other screens (filled in by Phase 4)
export function renderScreens() {
  const placeholder = (id, title, body, section) => {
    const root = $(id);
    if (root.dataset.ready) return;
    root.dataset.ready = "1";
    root.replaceChildren(h("section", { class: "k-card" }, h("h2", {}, title), EmptyState({ title: body }), seeLink(section)));
  };
  if (!$("easy-activity").dataset.ready) { $("easy-activity").dataset.ready = "1"; renderActivity(); }
  if (!$("easy-learn").dataset.ready) { $("easy-learn").dataset.ready = "1"; renderLearn(); }
  renderSafety();
}
