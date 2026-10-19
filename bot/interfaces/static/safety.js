// Easy "Safety" screen (Task 8, Phase 4.6): your risk profile in words with a preview on your own account, pause and resume,
// the start-up check as a checklist, and a few display settings. Nothing here loosens a limit: changing the profile goes through
// the same endpoint, authenticator code and seller ceilings as everywhere else, behind a plain-language confirmation.
import { h, icon, Button, Toggle, StatusCard, EmptyState, ErrorState, Skeleton, confirmSheet, toast, money, fmt, setPrivacy } from "/static/components.js";
import { ctx, openKillSheet, seeDetails, applyTheme } from "/static/shell.js";
import { T } from "/static/learn.js";
import { celebrate } from "/static/moments.js";
import { t, LANGUAGES, language, isDraft, rememberLanguage } from "/static/i18n.js";

const $ = (id) => document.getElementById(id);
const view = { status: null, limits: null, equity: null, currency: "", profiles: null, check: null, checking: false, painted: false };

const PROFILE_WORDS = {
  conservative: { name: "Conservative", line: "Smaller trades and earlier stops. Fewer positions at once." },
  balanced: { name: "Balanced", line: "A middle path. This is the default." },
  aggressive: { name: "Aggressive", line: "Larger trades and later stops. Bigger swings in both directions. Needed for option spreads." },
};

export function setSafetyData({ status, limits, equity, currency }) {
  Object.assign(view, { status, limits, equity: Number(equity), currency: currency || "" });
}
export function setSafetyProfiles(p) { view.profiles = p; }

const amount = (pct) => (Number.isFinite(view.equity) ? money((view.equity * Number(pct)) / 100, view.currency) : "—");

// ------------------------------------------------------------------ risk profile
async function chooseProfile(name) {
  const p = view.profiles[name];
  const extra = name === "aggressive" ? ["Aggressive allows larger swings in both directions. It is the only profile that can use option spreads."] : [];
  const r = await confirmSheet({
    title: `Switch to ${PROFILE_WORDS[name].name}?`, needsCode: true, confirmLabel: `Use ${PROFILE_WORDS[name].name}`,
    summary: [
      `Each trade will be sized to risk about ${fmt(p.risk_per_trade_pct)}% of your account (about ${amount(p.risk_per_trade_pct)}).`,
      `New trades pause for the day after a fall of about ${fmt(p.max_daily_loss_pct)}% (${amount(p.max_daily_loss_pct)}).`,
      `Trading stops until you re-arm it after a fall of ${fmt(p.max_drawdown_pct)}% from your highest value.`,
      ...extra, "Open positions keep the stops they already have. These are limits, not predictions.",
    ],
  });
  if (!r.confirmed) return;
  try {
    await ctx.api("/api/limits", { body: { profile: name, code: r.code } });
    toast(`Risk profile is now ${PROFILE_WORDS[name].name}.`, { tone: "done" });
    markSetup({ profile_chosen: true });
  } catch (e) {
    toast(e.message, { tone: "attention", timeout: 9000 });
  }
  ctx.refresh();
}

function profileCards() {
  if (!view.profiles) return Skeleton({ lines: 3 });
  const current = view.limits ? view.limits.profile : null;
  const cards = ["conservative", "balanced", "aggressive"].map((name) => {
    const p = view.profiles[name];
    const mine = current === name;
    return h("li", { class: `profile-card${mine ? " is-current" : ""}` },
      h("div", { class: "profile-head" }, h("strong", {}, PROFILE_WORDS[name].name), mine ? h("span", { class: "profile-tag" }, icon("check"), "Yours") : null),
      h("p", { class: "k-muted" }, PROFILE_WORDS[name].line),
      h("p", { class: "profile-preview" }, h("strong", {}, "On your account: "), `about ${amount(p.risk_per_trade_pct)} risked per trade; new trades pause for the day after losing about ${amount(p.max_daily_loss_pct)}.`),
      mine ? null : Button({ label: `Use ${PROFILE_WORDS[name].name}`, variant: "quiet", onClick: () => chooseProfile(name) }));
  });
  const custom = current === "custom" ? h("p", { class: "k-muted" }, "Your limits are custom, set outside this page. Choosing a profile replaces them.") : null;
  return h("div", {}, h("ul", { class: "profile-list" }, cards), custom,
    h("p", { class: "note small" }, "These are limits you set, not predictions of what will happen. Changing the profile needs your authenticator code."));
}

// ------------------------------------------------------------------ pause and resume
async function togglePause(strategy) {
  const resume = strategy.paused;
  const r = await confirmSheet({
    title: `${resume ? "Resume" : "Pause"} ${strategy.strategy_id}?`, confirmLabel: resume ? "Resume" : "Pause",
    summary: resume ? ["This strategy may suggest new trades again, inside your limits."] : ["This strategy stops suggesting new trades.", "Open positions are not touched and keep their protective stops."],
  });
  if (!r.confirmed) return;
  try {
    await ctx.api(resume ? "/api/resume" : "/api/pause", { body: { strategy_id: strategy.strategy_id } });
    toast(`${strategy.strategy_id} ${resume ? "resumed" : "paused"}.`, { tone: "done" });
  } catch (e) {
    toast(e.message, { tone: "attention", timeout: 9000 });
  }
  ctx.refresh();
}

function strategyRows() {
  const list = (view.status && view.status.strategies) || [];
  if (!list.length) return EmptyState({ title: "No strategies are set up", body: "Pick strategies in the set-up guide." });
  return h("ul", { class: "strategy-list" }, list.map((st) => {
    const state = st.paused ? "Paused" : st.breaker_paused ? "Paused by a loss limit" : "Running";
    return h("li", {}, h("span", { class: "strategy-main" }, h("strong", {}, st.strategy_id.replace(/_/g, " ")), h("span", { class: "k-muted" }, state)),
      Button({ label: st.paused ? "Resume" : "Pause", variant: "quiet", onClick: () => togglePause(st) }));
  }));
}

// ------------------------------------------------------------------ the start-up check
async function runCheck() {
  view.checking = true; view.check = null; render();
  try {
    view.check = await ctx.api("/api/preflight", { body: {} });
    if (view.check.passed) {
      if (!(ctx.getPrefs().setup || {}).check_passed) celebrate("check");
      markSetup({ check_passed: true });
    }
  } catch (e) {
    view.check = { error: e.message };
  }
  view.checking = false; render();
}

const STATUS = { pass: { icon: "check", word: "Passed" }, warn: { icon: "attention", word: "Worth a look" }, fail: { icon: "attention", word: "Needs fixing" } };
function checklist() {
  if (view.checking) return Skeleton({ lines: 4, label: "Running the check" });
  if (!view.check) return h("p", { class: "k-muted" }, "Runs the same checks the bot makes before live trading: your broker, clock, records and safety limits. It changes nothing.");
  if (view.check.error) return ErrorState({ what: "The check couldn't run.", fix: view.check.error });
  const rows = view.check.checks || [];
  const failed = rows.filter((r) => r.status === "fail").length;
  return h("div", {},
    h("p", { class: "check-summary", role: "status" }, view.check.passed ? "Everything needed passed." : `${failed} thing${failed === 1 ? "" : "s"} to fix before live trading.`),
    h("ul", { class: "check-list" }, rows.map((r) => {
      const st = STATUS[r.status] || STATUS.warn;
      return h("li", { class: `check-row check-${r.status}` },
        h("span", { class: "check-status" }, icon(st.icon), h("span", {}, st.word)),
        h("div", { class: "check-main" }, h("strong", {}, r.title), r.detail ? h("span", { class: "k-muted" }, r.detail) : null,
          r.how ? h("span", { class: "check-how" }, h("strong", {}, "What to do: "), r.how) : null));
    })));
}

// ------------------------------------------------------------------ settings
const KINDS = [["fills", "When an order is filled"], ["breakers", "When a loss limit pauses trading"], ["broker_problems", "When a broker has a problem"], ["daily_summary", "A daily summary"]];

// remembers a set-up milestone (only the ones the bot can't see for itself); never anything about trading
export function markSetup(flags) {
  const setup = { ...(ctx.getPrefs().setup || {}) };
  if (Object.entries(flags).every(([k, v]) => setup[k] === v)) return Promise.resolve();
  return ctx.savePrefs({ setup: { ...setup, ...flags } }).catch(() => {});
}

async function save(changes, fail) {
  try { await ctx.savePrefs(changes); } catch (_) { toast("Couldn't save that choice.", { tone: "attention" }); if (fail) fail(); }
}

function settings() {
  const prefs = ctx.getPrefs();
  const theme = h("select", { "aria-label": "Colour theme", class: "k-input" }, [["system", "Follow my device"], ["light", "Light"], ["dark", "Dark"]].map(([v, l]) => h("option", { value: v, selected: prefs.theme === v }, l)));
  theme.addEventListener("change", () => { applyTheme(theme.value); save({ theme: theme.value }); });
  const lang = h("select", { "aria-label": t("safety.language"), class: "k-input", id: "language-select" }, LANGUAGES.map(([v, l]) => h("option", { value: v, selected: language() === v }, l)));
  lang.addEventListener("change", async () => { rememberLanguage(lang.value); await save({ language: lang.value }); location.reload(); });
  const notes = KINDS.map(([kind, label]) => Toggle({ label, checked: (prefs.notifications || {})[kind] !== false,
    onChange: (on) => save({ notifications: { ...(ctx.getPrefs().notifications || {}), [kind]: on } }) }));
  return h("div", {},
    h("h3", {}, "Messages you want"),
    h("div", { class: "toggle-group" }, notes),
    h("p", { class: "note small" }, "Critical alerts, such as a drawdown stop, are always sent. A kind is switched off only when everyone who signs in to this dashboard has switched it off."),
    h("h3", {}, "The guide and sounds"),
    Toggle({ label: "Show the guide", description: "The little kestrel with tips and notes on Home and in lessons", checked: prefs.guide_visible !== false,
      onChange: (on) => save({ guide_visible: on }) }),
    Toggle({ label: "Quiet sounds", description: "Three soft tones: a connection made, an order filled, a warning. Off by default", checked: !!prefs.sound,
      onChange: (on) => save({ sound: on }) }),
    h("h3", {}, "How it looks"),
    h("label", { class: "k-field" }, t("safety.theme"), theme),
    h("label", { class: "k-field" }, t("safety.language"), lang),
    h("p", { class: "note small" }, t("safety.language.note")),
    Toggle({ label: "Hide amounts when the page opens", description: "Blurs balances until you tap Hide amounts", checked: !!prefs.privacy_default,
      onChange: (on) => { setPrivacy(on); save({ privacy_default: on }); } }));
}

// ------------------------------------------------------------------ the screen
function render() {
  const root = $("easy-safety");
  if (!root) return;
  const stopped = view.status && view.status.kill_switch && view.status.kill_switch !== "armed";
  root.replaceChildren(
    h("section", { class: "k-card", "aria-labelledby": "safe-profile-h" }, h("h2", { id: "safe-profile-h" }, "Your risk profile"), profileCards()),
    h("section", { class: "k-card", "aria-labelledby": "safe-stop-h" }, h("h2", { id: "safe-stop-h" }, "Pause or stop"),
      h("p", {}, "Pause one strategy, or use the ", T("kill-switch", "kill switch"), " to stop everything."),
      strategyRows(),
      h("div", { class: "row" }, Button({ label: stopped ? "Re-arm trading" : "Stop trading", sub: stopped ? "needs your authenticator code" : "freeze or flatten", variant: stopped ? "primary" : "danger", icon: "power", onClick: openKillSheet }))),
    h("section", { class: "k-card", "aria-labelledby": "safe-broker-h" }, h("h2", { id: "safe-broker-h" }, "Your brokers"),
      (view.status && view.status.brokers && view.status.brokers.length)
        ? h("ul", { class: "strategy-list" }, view.status.brokers.map((b) => h("li", {}, h("span", { class: "strategy-main" }, h("strong", {}, b.name), h("span", { class: "k-muted" }, b.state === "connected" ? "Connected" : b.detail || b.state.replace(/_/g, " "))))))
        : h("p", { class: "k-muted" }, "No broker is connected yet."),
      h("a", { href: "#/connect", class: "k-btn k-btn-quiet connect-cta" }, "Connect a broker")),
    h("section", { class: "k-card", "aria-labelledby": "safe-check-h" }, h("h2", { id: "safe-check-h" }, "Start-up check"), checklist(),
      Button({ label: view.checking ? "Checking" : "Run the check", variant: "quiet", disabled: view.checking, onClick: runCheck })),
    h("section", { class: "k-card", "aria-labelledby": "safe-set-h" }, h("h2", { id: "safe-set-h" }, "Settings"), settings()),
    h("a", { href: "#sec-risk", class: "see-details", onclick: (e) => { e.preventDefault(); seeDetails("sec-risk"); } }, "See the details", " ›"));
}

// repaint on data changes, but not while a control inside is being used (so a select or toggle never loses focus)
export function renderSafety() {
  const root = $("easy-safety");
  if (view.painted && root.contains(document.activeElement) && document.activeElement.tagName !== "BODY") return;
  view.painted = true;
  render();
}
