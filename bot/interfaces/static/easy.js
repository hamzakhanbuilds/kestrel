// Easy mode (Task 8): few screens, plain words, the same limits and checks underneath.
// Every screen has a "See the details" link to the Standard view of the same thing.
import { h, Button, StatusCard, Meter, Private, EmptyState, Term, money } from "/static/components.js";
import { seeDetails, openKillSheet, showEasyScreen } from "/static/shell.js";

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
    return { tone: "attention", title: `Reconnecting to ${reconnecting.name}`,
      detail: "The connection dropped; the bot is retrying by itself. You don't need to do anything yet.", action: { label: "See the details", onClick: () => seeDetails("sec-reconciliation") } };
  }
  if (!status.trading_active) {
    return { tone: "paused", title: "Paused: trading is switched off", detail: "No new trades until it's started again.",
      action: { label: "See the details", onClick: () => seeDetails("sec-mode") } };
  }
  if (pausedByUser.length && pausedByUser.length === (status.strategies || []).length) {
    return { tone: "paused", title: "Paused by you", detail: "Every strategy is paused. Open positions keep their stops.",
      action: { label: "Resume", onClick: () => seeDetails("sec-strategies") } };
  }
  return { tone: "calm", title: "Everything is running normally", detail: ctx.checked ? `Checked ${ctx.checked}.` : "",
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

function seeLink(sectionId, label = "See the details") {
  return h("a", { href: "#" + sectionId, class: "see-details", onclick: (e) => { e.preventDefault(); seeDetails(sectionId); } }, label, " ›");
}

// ------------------------------------------------------------------ Home
export function renderHome(data) {
  const { status, pnl, risk, positions } = data;
  const root = $("easy-home");
  if (!status || status.unavailable) { root.replaceChildren(StatusCard({ state: "error" })); return; }
  const currency = pnl && pnl.currency ? pnl.currency : "";
  const daily = risk && risk.utilization ? risk.utilization.find((u) => u.name === "daily_loss") : null;
  const sentence = statusSentence(status, { checked: "just now" });
  root.replaceChildren(
    StatusCard(sentence),
    h("section", { class: "k-card easy-numbers", "aria-labelledby": "easy-num-h" },
      h("h2", { id: "easy-num-h" }, "Your account"),
      h("dl", { class: "easy-figures" },
        h("div", {}, h("dt", {}, Term({ term: "Account value", definition: "Everything in the account right now: cash plus open positions at today's prices." })),
          h("dd", {}, Private(pnl && pnl.equity ? money(pnl.equity, currency) : "—"))),
        h("div", {}, h("dt", {}, Term({ term: "Closed today", definition: "The result of trades that finished today. Open positions aren't counted until they close." })),
          h("dd", {}, Private(pnl ? money(pnl.realized_today, currency) : "—"))),
        h("div", {}, h("dt", {}, Term({ term: "Open positions", definition: "Things the bot holds right now. Each one has a protective stop that limits how much it can lose." })),
          h("dd", {}, String(positions && !positions.unavailable ? positions.length : status.open_positions ?? "—")))),
      seeLink("sec-overview")),
    h("section", { class: "k-card easy-safety", "aria-labelledby": "easy-safe-h" },
      h("h2", { id: "easy-safe-h" }, "Safety"),
      h("p", {}, profileSentence(risk && risk.limits)),
      daily ? Meter({ label: "Today's loss limit used", value: daily.current, max: daily.limit, unit: "%" }) : Meter({ label: "Today's loss limit used", state: "error" }),
      h("div", { class: "row" }, Button({ label: "Stop trading", sub: "freeze or flatten", variant: "danger", icon: "power", onClick: openKillSheet }), seeLink("sec-risk"))),
  );
}

// ------------------------------------------------------------------ the other screens (filled in by Phase 4)
export function renderScreens() {
  const placeholder = (id, title, body, section) => {
    const root = $(id);
    if (root.dataset.ready) return;
    root.dataset.ready = "1";
    root.replaceChildren(h("section", { class: "k-card" }, h("h2", {}, title), EmptyState({ title: body }), seeLink(section)));
  };
  placeholder("easy-activity", "What happened", "A plain-language feed of what the bot did and why.", "sec-activity");
  placeholder("easy-learn", "Learn", "Short lessons and a glossary, using your own settings.", "sec-overview");
  placeholder("easy-safety", "Safety", "Your risk profile, pause and resume, and the kill switch.", "sec-risk");
}
