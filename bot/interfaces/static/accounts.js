// Accounts (Task 9, Phase 6): the account switcher in the top bar, the All accounts view, one account's detail and the
// multi-account trade ticket. Rules kept here:
//  * the account you are looking at only changes what is shown; it is never where an order goes (the ticket starts with
//    nothing ticked, and its confirm sheet names every account);
//  * an account that can't be verified is shown with its reason and left out of totals, never dropped or guessed;
//  * LIVE is red and PAPER is blue, always with the word.
import { h, icon, Button, EmptyState, ErrorState, Skeleton, Meter, Private, confirmSheet, toast, money, fmt } from "/static/components.js";
import { ctx, isAccountRoute } from "/static/shell.js";

const $ = (id) => document.getElementById(id);
const st = { data: null, error: null, loading: false, detail: null, ticket: null };

// ------------------------------------------------------------------ data
async function load() {
  st.loading = true;
  try {
    const data = await ctx.api("/api/accounts");
    st.unavailable = Boolean(data && data.available === false);
    st.data = st.unavailable ? null : data;
    st.error = null;
  } catch (e) {
    if (e.message === "signed out") return;
    st.error = e.message;
  } finally {
    st.loading = false;
  }
}

const accountsList = () => (st.data ? st.data.accounts : []);
const byId = (id) => accountsList().find((a) => a.account_id === id) || null;
export function activeAccount() {
  const chosen = (ctx.getPrefs() || {}).active_account || "all";
  return chosen !== "all" && byId(chosen) ? chosen : "all";
}
const colour = (c) => "acct-" + (c || "slate");
const base = () => (st.data ? st.data.base_currency : "");

function modeBadge(mode) {
  const live = mode === "live";
  return h("span", { class: `acct-mode acct-mode-${live ? "live" : "paper"}` }, live ? "LIVE" : "PAPER");
}
function stateWord(a) {
  if (a.kill_switch && a.kill_switch !== "armed") return `stopped (${a.kill_switch.replace(/_/g, " ")})`;
  if (a.status === "disabled") return "disconnected";
  if (a.connection === "login_needed") return "login needed";
  if (a.connection === "reconnecting") return "reconnecting";
  return a.verified ? "connected" : "needs attention";
}
function stateIcon(a) {
  const word = stateWord(a);
  return icon(word === "connected" ? "running" : word.startsWith("stopped") || word === "disconnected" ? "stopped" : "attention");
}
const signed = (v, currency) => {
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  return (n > 0 ? "▲ up " : n < 0 ? "▼ down " : "") + money(Math.abs(n), currency);
};

// ------------------------------------------------------------------ the chip in the top bar
function renderChip() {
  const slot = $("account-switcher-slot");
  if (!slot) return;
  if (!st.data || !accountsList().length) {
    slot.hidden = true;
    slot.classList.remove("is-ready");
    return;
  }
  const a = byId(activeAccount());
  const chip = h("button", {
    type: "button", class: `acct-chip ${a ? colour(a.color) : ""}`, "aria-haspopup": "dialog", id: "acct-chip",
    title: "Choose which account to look at (Alt+A). This changes only what you see.", onclick: openSwitcher,
  },
  a ? h("span", { class: "acct-initial", "aria-hidden": "true" }, a.display_name.slice(0, 1).toUpperCase()) : icon("info"),
  h("span", { class: "acct-chip-name" }, a ? a.display_name : "All accounts"),
  modeBadge(a ? a.mode : st.data.mode),
  h("span", { class: "acct-state" }, a ? stateWord(a) : `${st.data.combined.accounts_counted} of ${st.data.combined.accounts_total} verified`),
  h("span", { class: "visually-hidden" }, ". Showing this. Choose another account."));
  slot.replaceChildren(chip);
  slot.hidden = false;
  slot.classList.add("is-ready");
}

// ------------------------------------------------------------------ the switcher sheet
function openSwitcher() {
  if (!st.data) return;
  const before = document.activeElement;
  const list = h("ul", { class: "acct-list", "aria-label": "Your accounts" });
  const search = accountsList().length > 5
    ? h("input", { class: "k-input", type: "search", placeholder: "Find an account", "aria-label": "Find an account", autocomplete: "off" })
    : null;
  const current = activeAccount();
  const row = (id, title, sub, side, cls = "") => h("li", {}, h("button", {
    type: "button", class: `acct-row ${cls}`, "aria-current": String(current === id), dataset: { account: id },
    onclick: () => { finish(); choose(id); },
  }, side.dot, h("span", { class: "acct-row-main" }, h("strong", {}, title), h("span", { class: "acct-muted" }, sub)), side.right));
  const paint = () => {
    const q = search ? search.value.trim().toLowerCase() : "";
    const items = [];
    if (!q) {
      items.push(row("all", "All accounts", `${st.data.combined.accounts_counted} of ${st.data.combined.accounts_total} counted in the total`,
        { dot: icon("info"), right: h("span", { class: "acct-row-side" }, Private(money(st.data.combined.equity_base, base()))) }));
    }
    for (const a of accountsList()) {
      if (q && !(`${a.display_name} ${a.broker} ${a.account_id}`.toLowerCase().includes(q))) continue;
      items.push(row(a.account_id, a.display_name, `${a.broker} · ${stateWord(a)}`, {
        dot: h("span", { class: `acct-dot ${colour(a.color)}`, "aria-hidden": "true" }),
        right: h("span", { class: "acct-row-side" }, modeBadge(a.mode),
          Private(a.equity_base !== null ? money(a.equity_base, base()) : "—"),
          h("span", { class: "acct-muted" }, a.change_today_base !== null ? signed(a.change_today_base, base()) : "")),
      }, colour(a.color)));
    }
    list.replaceChildren(...(items.length ? items : [h("li", { class: "acct-muted" }, "No account matches.")]));
  };
  if (search) search.addEventListener("input", paint);
  paint();
  const close = Button({ label: "Close", variant: "quiet" });
  const add = Button({ label: "Add account", icon: "up", variant: "quiet", onClick: () => { finish(); location.hash = "#/connect"; } });
  const overview = Button({ label: "See all accounts", variant: "quiet", onClick: () => { finish(); location.hash = "#/accounts"; } });
  const sheet = h("div", { class: "k-sheet acct-sheet", role: "dialog", "aria-modal": "true", "aria-labelledby": "acct-sheet-h" },
    h("div", { class: "k-sheet-grip", "aria-hidden": "true" }),
    h("h2", { id: "acct-sheet-h" }, "Which account to look at"),
    h("p", { class: "acct-muted" }, "This changes only what you see. Every order names its own accounts and asks you to confirm."),
    search, list, h("div", { class: "k-sheet-actions" }, add, overview, close));
  const scrim = h("div", { class: "k-scrim" }, sheet);
  const onKey = (e) => {
    if (e.key === "Escape") { e.preventDefault(); finish(); }
    if (e.key === "Tab") {
      const f = [...sheet.querySelectorAll("button, input")];
      if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
      else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
    }
  };
  function finish() { document.removeEventListener("keydown", onKey, true); scrim.remove(); if (before && before.focus) before.focus(); }
  close.addEventListener("click", finish);
  scrim.addEventListener("click", (e) => { if (e.target === scrim) finish(); });
  document.addEventListener("keydown", onKey, true);
  document.body.append(scrim);
  (search || list.querySelector('[aria-current="true"]') || list.querySelector("button")).focus();
}

async function choose(id) {
  try { await ctx.savePrefs({ active_account: id }); } catch (_) { toast("Couldn't save this choice.", { tone: "attention" }); return; }
  renderChip();
  const a = byId(id);
  toast(a ? `Now showing ${a.display_name}. Orders still name their accounts every time.` : "Now showing all accounts.", { tone: "done" });
  ctx.refresh();
  if (isAccountRoute()) route();
}

// ------------------------------------------------------------------ the views over every mode
function show(on) {
  const root = $("acct-views");
  document.body.classList.toggle("acct-route", on);
  root.hidden = !on;
  return root;
}

function paintAll() {
  const root = $("acct-body");
  if (!st.data && st.unavailable) {
    root.replaceChildren(EmptyState({ title: "Accounts aren't set up in this installation", body: "Connect a broker to get started." }));
    return;
  }
  if (!st.data) {
    root.replaceChildren(st.error
      ? ErrorState({ what: "Your accounts couldn't load.", fix: st.error, retry: async () => { await load(); paintAll(); } })
      : Skeleton({ lines: 6, label: "Loading your accounts" }));
    return;
  }
  const d = st.data, total = d.combined;
  const verified = d.accounts.filter((a) => a.verified && Number(a.equity_base) > 0);
  const sum = verified.reduce((s, a) => s + Number(a.equity_base), 0);
  const bar = h("div", { class: "acct-bar", role: "img",
    "aria-label": verified.map((a) => `${a.display_name} ${Math.round((Number(a.equity_base) / sum) * 100)}%`).join(", ") || "No verified account yet" },
  ...verified.map((a) => { const seg = h("i", { class: colour(a.color) }); seg.style.inlineSize = ((Number(a.equity_base) / sum) * 100).toFixed(2) + "%"; return seg; }));
  const cards = d.accounts.map((a) => h("a", { href: "#/account/" + encodeURIComponent(a.account_id), class: `acct-card ${colour(a.color)} ${a.verified ? "" : "is-unverified"}` },
    h("div", { class: "acct-card-top" }, h("strong", {}, a.display_name), modeBadge(a.mode)),
    h("div", { class: "acct-muted" }, `${a.broker} · `, stateIcon(a), " ", stateWord(a)),
    h("div", {}, Private(a.equity_base !== null ? money(a.equity_base, d.base_currency) : "Equity unknown")),
    h("div", { class: "acct-muted" }, a.change_today_base !== null ? `Today: ${signed(a.change_today_base, d.base_currency)}` : "Today: not known yet",
      ` · ${a.positions} open position${a.positions === 1 ? "" : "s"}`),
    a.verified ? null : h("p", { class: "acct-why" }, icon("attention"), " Not in the total: ", a.reason || "not verified")));
  const lim = d.portfolio.limits;
  const meters = h("div", { class: "acct-meters" },
    Meter({ label: "Today's loss limit used, all accounts", value: d.portfolio.daily_loss_pct, max: lim.max_daily_loss_pct, unit: "%" }),
    d.portfolio.gross_exposure_x !== null
      ? Meter({ label: "Gross exposure, all accounts", value: d.portfolio.gross_exposure_x, max: lim.max_gross_exposure_x, unit: "×" })
      : Meter({ label: "Gross exposure, all accounts", state: "error" }),
    ...d.accounts.filter((a) => a.verified).map((a) => Meter({ label: `Today's loss limit used, ${a.display_name}`, value: a.daily_loss_pct, max: lim.max_daily_loss_pct, unit: "%" })));
  const exposure = d.exposure.length
    ? h("table", { class: "acct-table" },
      h("caption", { class: "visually-hidden" }, "Combined exposure by instrument"),
      h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Instrument"), h("th", { scope: "col", class: "num" }, `Net (${d.base_currency})`), h("th", { scope: "col" }, "Where it is held"))),
      h("tbody", {}, ...d.exposure.map((r) => h("tr", {},
        h("td", {}, r.instrument, r.opposite ? h("div", { class: "acct-warn" }, icon("attention"), " Held both ways: an accidental hedge pays fees twice") : null),
        h("td", { class: "num" }, Private(r.complete ? fmt(r.net_base) : "not all known")),
        h("td", {}, h("details", {}, h("summary", {}, `${r.holders.length} account${r.holders.length === 1 ? "" : "s"}`),
          h("ul", {}, ...r.holders.map((x) => h("li", {}, `${(byId(x.account_id) || { display_name: x.account_id }).display_name}: ${fmt(x.quantity)}`,
            x.notional_base !== null ? h("span", { class: "acct-muted" }, " (", Private(money(x.notional_base, d.base_currency)), ")") : " (value not known)")))))))))
    : EmptyState({ title: "Nothing is held right now" });
  root.replaceChildren(
    h("section", { class: "k-card", "aria-labelledby": "acct-all-h" },
      h("div", { class: "acct-head" }, h("h2", { id: "acct-all-h" }, "All accounts"), modeBadge(d.mode),
        h("div", { class: "acct-actions" },
          h("a", { href: "#/trade", class: "k-btn k-btn-primary" }, "New trade"),
          h("a", { href: "#/connect", class: "k-btn k-btn-quiet" }, "Add account"))),
      h("p", { class: "acct-total" }, Private(total.equity_base !== null ? money(total.equity_base, d.base_currency) : "—")),
      h("p", { class: "acct-muted" }, `Today: ${d.portfolio.change_today_base !== null ? signed(d.portfolio.change_today_base, d.base_currency) : "not known yet"} · ${total.accounts_counted} of ${total.accounts_total} accounts in the total`),
      total.note ? h("p", { class: "acct-why" }, icon("attention"), " ", total.note) : null,
      bar,
      h("p", { class: "note small" }, `Only ${d.mode.toUpperCase()} accounts run here. LIVE and PAPER money are never added together.`)),
    h("section", { class: "acct-grid", "aria-label": "Each account" }, ...cards),
    h("section", { class: "k-card", "aria-labelledby": "acct-risk-h" }, h("h2", { id: "acct-risk-h" }, "Limits in use"), meters),
    h("section", { class: "k-card", "aria-labelledby": "acct-exp-h" }, h("h2", { id: "acct-exp-h" }, "What is held, across accounts"), exposure));
}

// ------------------------------------------------------------------ one account
async function paintDetail(id) {
  const root = $("acct-body");
  root.replaceChildren(Skeleton({ lines: 6, label: "Loading the account" }));
  let a;
  try { a = await ctx.api("/api/accounts/" + encodeURIComponent(id)); } catch (e) {
    root.replaceChildren(ErrorState({ what: "This account couldn't load.", fix: e.message, retry: () => paintDetail(id) }));
    return;
  }
  const cur = a.currency || base();
  const lim = a.portfolio_limits;
  const kill = async (action, scope, target) => {
    const flatten = action === "flatten";
    const where = scope === "broker" ? `every account at ${target}` : a.display_name;
    const r = await confirmSheet({
      title: flatten ? `Close every position at ${where}?` : `Freeze ${where}?`, tone: flatten ? "danger" : "freeze",
      confirmLabel: flatten ? "Close everything there" : "Freeze now",
      summary: flatten
        ? ["Every open position there is closed at the market price.", "Other accounts are not touched.", "Market orders can fill at a worse price than the one shown."]
        : ["Working orders there are cancelled and no new orders are sent until you re-arm it.", "Open positions stay open and keep their protective stops.", "Other accounts are not touched."],
    });
    if (!r.confirmed) return;
    try {
      const rep = await ctx.api("/api/kill", { body: { action, scope, target } });
      const rows = Object.values(rep.accounts).map((o) => `${o.account}: ${o.status}${o.reasons.length ? " (" + o.reasons.join("; ") + ")" : ""}`);
      toast(`${flatten ? "Flatten sent" : "Frozen"}. ${rows.join(", ")}`, { tone: rep.accounts && Object.values(rep.accounts).every((o) => o.status === "done") ? "done" : "attention", timeout: 9000 });
    } catch (e) { toast(e.message, { tone: "attention", timeout: 9000 }); }
    await load(); renderChip(); paintDetail(id);
  };
  const rearm = async () => {
    const r = await confirmSheet({ title: `Re-arm ${a.display_name}?`, needsCode: true, confirmLabel: "Re-arm",
      summary: ["The bot may send new orders there again, inside your limits.", "Your authenticator code is needed."] });
    if (!r.confirmed) return;
    try {
      const out = await ctx.api("/api/rearm/scope", { body: { scope: "account", target: id, code: r.code } });
      toast(out.ok ? "Re-armed." : "Not re-armed: the code was refused.", { tone: out.ok ? "done" : "attention" });
    } catch (e) { toast(e.message, { tone: "attention" }); }
    paintDetail(id);
  };
  const disconnect = async () => {
    const r = await confirmSheet({ title: `Disconnect ${a.display_name}?`, tone: "danger", confirmLabel: "Disconnect",
      summary: [
        "No new orders go to this account.",
        a.positions ? `Its ${a.positions} open position${a.positions === 1 ? " is" : "s are"} not closed: the protective stops stay where the broker holds them.` : "It has no open positions.",
        "You can connect it again later; trading there then needs your authenticator code to re-arm.",
      ] });
    if (!r.confirmed) return;
    try { await ctx.api(`/api/accounts/${encodeURIComponent(id)}/disable`, { body: { confirm_open_positions: true } }); toast("Disconnected.", { tone: "done" }); }
    catch (e) { toast(e.message, { tone: "attention", timeout: 9000 }); }
    await load(); renderChip(); paintDetail(id);
  };
  const reconnect = async () => {
    try { const out = await ctx.api(`/api/accounts/${encodeURIComponent(id)}/enable`, { body: {} }); toast(out.note || "Connected again.", { tone: out.note ? "attention" : "done", timeout: 9000 }); }
    catch (e) { toast(e.message, { tone: "attention", timeout: 9000 }); }
    await load(); renderChip(); paintDetail(id);
  };

  // names, colour, routing
  const nameIn = h("input", { class: "k-input", value: a.display_name, maxlength: "60", "aria-label": "Name shown for this account" });
  const colours = ["russet", "ember", "teal", "plum", "slate", "moss", "sand", "rose"];
  const colourIn = h("select", { class: "k-input", "aria-label": "Colour" }, ...colours.map((c) => h("option", { value: c, selected: a.color === c }, c)));
  const tagsIn = h("input", { class: "k-input", value: a.routing_tags.join(", "), "aria-label": "Routing rules", placeholder: "market:xnse, asset:equity" });
  const saveLook = Button({ label: "Save", variant: "quiet", onClick: async () => {
    try {
      await ctx.api("/api/accounts/" + encodeURIComponent(id), { body: { display_name: nameIn.value.trim(), color: colourIn.value, routing_tags: tagsIn.value.split(",").map((x) => x.trim()).filter(Boolean) } });
      toast("Saved.", { tone: "done" }); await load(); renderChip(); paintDetail(id);
    } catch (e) { toast(e.message, { tone: "attention" }); }
  } });

  // strategies with weights
  let known = [];
  try { known = (await ctx.api("/api/strategies")).map((s) => s.strategy_id); } catch (_) { /* the list just stays short */ }
  const assign = async (sid, weight) => {
    try { await ctx.api(`/api/accounts/${encodeURIComponent(id)}/strategies`, { body: { strategy_id: sid, weight } }); toast("Saved.", { tone: "done" }); paintDetail(id); }
    catch (e) { toast(e.message, { tone: "attention" }); }
  };
  const rows = a.strategies.map((s) => {
    const w = h("input", { class: "k-input", type: "number", min: "0.05", max: "1", step: "0.05", value: s.weight, "aria-label": `Share of ${s.strategy_id} signals sized here` });
    return h("li", { class: "acct-actions" }, h("strong", {}, s.strategy_id), w,
      Button({ label: "Save", variant: "quiet", onClick: () => assign(s.strategy_id, w.value) }),
      Button({ label: "Remove", variant: "quiet", onClick: () => assign(s.strategy_id, "") }));
  });
  const unassigned = known.filter((k) => !a.strategies.some((s) => s.strategy_id === k));
  const pick = h("select", { class: "k-input", "aria-label": "Strategy to add" }, ...unassigned.map((k) => h("option", { value: k }, k)));
  const live = a.mode === "live";
  root.replaceChildren(...[
    h("a", { href: "#/accounts", class: "see-details back" }, "‹ All accounts"),
    h("section", { class: `k-card ${colour(a.color)}`, "aria-labelledby": "acct-one-h" },
      h("div", { class: "acct-head" }, h("h2", { id: "acct-one-h" }, h("span", { class: `acct-dot ${colour(a.color)}`, "aria-hidden": "true" }), " ", a.display_name), modeBadge(a.mode)),
      h("p", { class: "acct-muted" }, `${a.broker} · `, stateIcon(a), " ", stateWord(a)),
      a.verified ? null : h("p", { class: "acct-why" }, icon("attention"), " ", a.reason || "not verified"),
      h("dl", { class: "kv" },
        h("dt", {}, "Account value"), h("dd", {}, Private(a.equity !== null ? money(a.equity, cur) : "not known")),
        h("dt", {}, "Today"), h("dd", {}, a.change_today_base !== null ? signed(a.change_today_base, base()) : "not known yet"),
        h("dt", {}, "Open positions"), h("dd", {}, String(a.positions)),
        h("dt", {}, "Broker login"), h("dd", {}, a.session),
        h("dt", {}, "Last check against the broker"), h("dd", {}, a.reconciliation),
        h("dt", {}, "Owner"), h("dd", {}, a.attestation ? `${a.attestation.who}, ${new Date(a.attestation.at).toLocaleString()}` : "practice account"),
        h("dt", {}, "Closed trades here"), h("dd", {}, a.performance ? `${a.performance.trades}: result `  : "none yet",
          a.performance ? Private(money(a.performance.realized_base, a.performance.currency)) : "",
          a.performance ? h("small", { class: "acct-muted" }, ` · costs ${money(a.performance.costs_base, a.performance.currency)} · slippage ${money(a.performance.slippage_base, a.performance.currency)}`) : ""))),
    h("section", { class: "k-card", "aria-labelledby": "acct-lim-h" }, h("h2", { id: "acct-lim-h" }, "Limits in use here"),
      h("div", { class: "acct-meters" },
        a.daily_loss_pct !== null ? Meter({ label: "Today's loss limit used", value: a.daily_loss_pct, max: lim.max_daily_loss_pct, unit: "%" }) : Meter({ label: "Today's loss limit used", state: "error" }),
        a.gross_exposure_x !== null ? Meter({ label: "Gross exposure", value: a.gross_exposure_x, max: lim.max_gross_exposure_x, unit: "×" }) : Meter({ label: "Gross exposure", state: "error" }))),
    h("section", { class: "k-card", "aria-labelledby": "acct-strat-h" }, h("h2", { id: "acct-strat-h" }, "Strategies sent here"),
      rows.length ? h("ul", { class: "acct-list" }, ...rows) : h("p", { class: "acct-muted" }, "No strategy sends its trades here yet."),
      unassigned.length ? h("div", { class: "acct-actions" }, pick, Button({ label: "Add", variant: "quiet", onClick: () => assign(pick.value, "1") })) : null,
      h("p", { class: "note small" }, "The share sizes each signal here from this account's own balance. It can only make trades smaller.")),
    h("section", { class: "k-card", "aria-labelledby": "acct-look-h" }, h("h2", { id: "acct-look-h" }, "Name and routing"),
      h("label", { class: "k-field" }, "Name", nameIn), h("label", { class: "k-field" }, "Colour", colourIn),
      h("label", { class: "k-field" }, "Routing rules", tagsIn),
      h("p", { class: "note small" }, "Leave empty to take any market. Examples: market:xnse (Indian stocks), asset:crypto, strategy:trend_following. A signal that no account takes is not sent anywhere."),
      saveLook),
    h("section", { class: "k-card", "aria-labelledby": "acct-stop-h" }, h("h2", { id: "acct-stop-h" }, "Stop or disconnect"),
      h("div", { class: "acct-actions" },
        a.kill_switch === "armed"
          ? Button({ label: "Freeze this account", sub: "stop new orders here", variant: "freeze", onClick: () => kill("freeze", "account", id) })
          : Button({ label: "Re-arm this account", sub: "needs your authenticator code", variant: "primary", onClick: rearm }),
        Button({ label: "Flatten this account", sub: "close every position here", variant: "danger", onClick: () => kill("flatten", "account", id) }),
        Button({ label: `Freeze all ${a.broker} accounts`, variant: "quiet", onClick: () => kill("freeze", "broker", a.broker) }),
        a.status === "disabled"
          ? Button({ label: "Connect again", variant: "quiet", onClick: reconnect })
          : Button({ label: "Disconnect", variant: "quiet", onClick: disconnect })),
      live ? h("p", { class: "note small" }, "The Stop trading button at the top still stops every account at once.") : null),
    a.baskets.length
      ? h("section", { class: "k-card", "aria-labelledby": "acct-bk-h" }, h("h2", { id: "acct-bk-h" }, "Recent trades sent to several accounts"),
        h("ul", { class: "acct-list" }, ...a.baskets.map((b) => h("li", {}, h("strong", {}, `${b.side} ${b.instrument}`), h("p", { class: "acct-muted" }, b.summary)))))
      : null,
  ].filter(Boolean));
}

// ------------------------------------------------------------------ the trade ticket
function ticketState() {
  if (!st.ticket) st.ticket = { key: "", side: "buy", limit: "", stop: "", target: "", chosen: new Set(), eligibility: null, preview: null, result: null, busy: false };
  return st.ticket;
}

async function loadEligibility() {
  const t = ticketState();
  t.eligibility = null; t.preview = null;
  if (!t.key) { paintTicket(); return; }
  try { t.eligibility = await ctx.api("/api/ticket/accounts?instrument=" + encodeURIComponent(t.key)); }
  catch (e) { t.eligibility = { error: e.message }; }
  for (const id of [...t.chosen]) if (!(Array.isArray(t.eligibility) && t.eligibility.some((x) => x.account_id === id && x.eligible))) t.chosen.delete(id);
  paintTicket();
}

function paintTicket() {
  const root = $("acct-body");
  const t = ticketState();
  const easy = document.body.dataset.uiMode === "easy";
  const keyIn = h("input", { class: "k-input", value: t.key, list: "ticket-instruments", autocomplete: "off", "aria-label": "Instrument", placeholder: "Search, for example AAPL" });
  const options = h("datalist", { id: "ticket-instruments" });
  let typing = null;
  keyIn.addEventListener("input", () => {
    clearTimeout(typing);
    typing = setTimeout(async () => {
      try { const found = await ctx.api("/api/instruments?q=" + encodeURIComponent(keyIn.value)); options.replaceChildren(...found.map((f) => h("option", { value: f.key }, `${f.symbol} · ${f.exchange}${f.name ? " · " + f.name : ""}`))); } catch (_) { /* no suggestions */ }
    }, 200);
  });
  keyIn.addEventListener("change", () => { t.key = keyIn.value.trim(); loadEligibility(); });
  const sideBtn = (value, label) => h("button", { type: "button", role: "radio", "aria-checked": String(t.side === value), onclick: () => { t.side = value; t.preview = null; paintTicket(); } }, label);
  const field = (label, prop, hint) => {
    const input = h("input", { class: "k-input", inputmode: "decimal", value: t[prop], "aria-label": label, autocomplete: "off" });
    input.addEventListener("input", () => { t[prop] = input.value.trim(); t.preview = null; });
    return h("label", { class: "k-field" }, label, input, hint ? h("small", { class: "acct-muted" }, hint) : null);
  };
  const usePrice = Button({ label: "Use the current price", variant: "quiet", onClick: async () => {
    if (!t.key) { toast("Choose the instrument first.", { tone: "attention" }); return; }
    try {
      const q = await ctx.api("/api/quote?instrument=" + encodeURIComponent(t.key));
      if (!q.available) { toast("No current price for this instrument right now.", { tone: "attention" }); return; }
      t.limit = String((t.side === "buy" ? q.ask : q.bid) || q.last); t.preview = null; paintTicket();
    } catch (e) { toast(e.message, { tone: "attention" }); }
  } });

  // who it can go to: nothing is ticked until you tick it
  let targets;
  if (!t.key) targets = h("p", { class: "acct-muted" }, "Choose an instrument to see which accounts can take it.");
  else if (!t.eligibility) targets = Skeleton({ lines: 2, label: "Checking your accounts" });
  else if (t.eligibility.error) targets = ErrorState({ what: "Your accounts couldn't be checked.", fix: t.eligibility.error, retry: loadEligibility });
  else {
    targets = h("div", { class: "ticket-targets", role: "group", "aria-label": easy ? "Where should this go?" : "Send to" },
      ...t.eligibility.map((x) => {
        const box = h("input", { type: "checkbox", checked: t.chosen.has(x.account_id), disabled: !x.eligible, "aria-describedby": "why-" + x.account_id });
        box.addEventListener("change", () => { box.checked ? t.chosen.add(x.account_id) : t.chosen.delete(x.account_id); t.preview = null; paintTicket(); });
        return h("label", { class: `ticket-target ${colour(x.color)} ${x.eligible ? "" : "is-ineligible"}` }, box, modeBadge(x.mode),
          h("span", {}, h("strong", {}, x.display_name), h("span", { id: "why-" + x.account_id, class: "acct-muted" }, x.eligible ? " · can take this order" : ` · can't take it: ${x.reason}`)));
      }));
  }
  const goes = t.chosen.size
    ? `This order will go to: ${[...t.chosen].map((id) => { const x = (t.eligibility || []).find((e) => e.account_id === id); return x ? `${x.display_name} (${x.mode.toUpperCase()})` : id; }).join(", ")}.`
    : "No account chosen yet: this order goes nowhere until you tick at least one.";
  const preview = Button({ label: "Check the order", variant: "primary", disabled: t.busy || !t.chosen.size, onClick: runPreview });
  const form = h("div", { class: "ticket-form" },
    h("label", { class: "k-field" }, "Instrument", keyIn, options),
    h("div", { class: "ticket-side", role: "radiogroup", "aria-label": "Buy or sell" }, sideBtn("buy", "Buy"), sideBtn("sell", "Sell")),
    h("div", { class: "ticket-row" }, field("Limit price", "limit"), field("Stop price", "stop", "Required: where the position is closed if the price goes against it")),
    h("div", { class: "acct-actions" }, usePrice),
    easy
      ? h("details", {}, h("summary", {}, "More options"), field("Target price (optional)", "target"))
      : field("Target price (optional)", "target"),
    h("h3", {}, easy ? "Where should this go?" : "Send to"), targets,
    h("p", { class: "ticket-goes", role: "status" }, goes),
    preview);
  root.replaceChildren(
    h("a", { href: "#/accounts", class: "see-details back" }, "‹ All accounts"),
    h("section", { class: "k-card", "aria-labelledby": "ticket-h" }, h("div", { class: "acct-head" }, h("h2", { id: "ticket-h" }, "New trade"), st.data ? modeBadge(st.data.mode) : null),
      h("p", { class: "acct-muted" }, "Each account gets its own order, sized from its own balance, with its own stop. If one account can't take it, it is not moved to another."),
      form),
    ...[t.preview ? previewCard(t.preview) : null, t.result ? resultCard(t.result) : null].filter(Boolean));  // never the word "null"
}

async function runPreview() {
  const t = ticketState();
  t.busy = true; t.result = null; paintTicket();
  try {
    t.preview = await ctx.api("/api/ticket/preview", { body: { instrument_key: t.key, side: t.side, limit_price: t.limit, stop_price: t.stop, target_price: t.target || null, accounts: [...t.chosen] } });
  } catch (e) { t.preview = null; toast(e.message, { tone: "attention", timeout: 9000 }); }
  t.busy = false; paintTicket();
}

function previewCard(p) {
  const rows = p.accounts.map((r) => h("tr", {},
    h("th", { scope: "row" }, r.display_name, " ", modeBadge(r.mode)),
    h("td", {}, r.would_send ? h("span", { class: "outcome-filled" }, icon("check"), " will be sent") : h("span", { class: "outcome-rejected" }, icon("attention"), " won't be sent")),
    h("td", { class: "num" }, r.quantity ?? "—"),
    h("td", { class: "num" }, r.risk_at_stop !== null ? Private(money(r.risk_at_stop, p.currency)) : "—"),
    h("td", { class: "num" }, r.notional !== null ? Private(money(r.notional, p.currency)) : "—"),
    h("td", {}, r.reason ? h("span", {}, r.reason, r.plain ? h("small", { class: "acct-muted" }, " ", r.plain) : null) : "")));
  const send = Button({ label: `Send to ${p.send_to.length} account${p.send_to.length === 1 ? "" : "s"}`, variant: p.live ? "danger" : "primary", disabled: !p.ticket_id, onClick: () => confirmSend(p) });
  return h("section", { class: "k-card", "aria-labelledby": "ticket-pv-h" },
    h("h2", { id: "ticket-pv-h" }, "Before anything is sent"),
    h("p", { class: "acct-muted" }, "These are the real safety checks, run without sending anything."),
    h("div", { class: "scroll", tabindex: "0", role: "region", "aria-label": "The check for each account" }, h("table", { class: "acct-table" },
      h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Account"), h("th", { scope: "col" }, "Result"), h("th", { scope: "col", class: "num" }, "Size"),
        h("th", { scope: "col", class: "num" }, "Loss if the stop is hit"), h("th", { scope: "col", class: "num" }, "Order value"), h("th", { scope: "col" }, "Why"))),
      h("tbody", {}, ...rows))),
    h("p", {}, "Total loss if every stop is hit: ", Private(money(p.total_risk, p.currency)), "."),
    ...p.warnings.map((w) => h("p", { class: "acct-warn" }, icon("attention"), " ", w)),
    p.note ? h("p", { class: "acct-why" }, p.note) : null,
    p.ticket_id ? h("p", { class: "note small" }, `This check is good for ${Math.round(p.expires_in_seconds / 60 * 10) / 10} minutes.`) : null,
    send);
}

async function confirmSend(p) {
  const t = ticketState();
  const lines = p.accounts.filter((r) => r.would_send).map((r) => `${r.display_name} (${r.mode.toUpperCase()}): ${r.quantity} at ${t.limit}, stop ${t.stop}.`);
  const r = await confirmSheet({
    title: `${p.side === "BUY" ? "Buy" : "Sell"} ${p.instrument} at ${lines.length} account${lines.length === 1 ? "" : "s"}?`,
    tone: p.live ? "danger" : "quiet", needsCode: p.live, confirmLabel: p.live ? "Send LIVE orders" : "Send practice orders",
    summary: [...lines, `If every stop is hit, the loss is about ${money(p.total_risk, p.currency)} in total.`,
      "Each account gets its own order and its own stop. A refused order is not moved to another account.",
      p.live ? "These are LIVE orders with real money." : "These are practice orders."],
  });
  if (!r.confirmed) return;
  t.busy = true; paintTicket();
  try {
    t.result = await ctx.api("/api/ticket/send", { body: { ticket_id: p.ticket_id, code: r.code || null } });
    t.preview = null;
  } catch (e) { toast(e.message, { tone: "attention", timeout: 9000 }); }
  t.busy = false; paintTicket(); load().then(renderChip);
}

function resultCard(b) {
  return h("section", { class: "k-card", "aria-labelledby": "ticket-res-h", role: "status" },
    h("h2", { id: "ticket-res-h" }, "What happened"),
    h("p", {}, b.summary),
    ...b.legs.map((l) => h("div", { class: "ticket-result-row" },
      h("span", {}, h("strong", {}, (byId(l.account_id) || { display_name: l.account_id }).display_name), l.reason ? h("small", { class: "acct-muted" }, " · " + l.reason) : null),
      h("span", { class: `outcome-${l.outcome.split(" ")[0]}` }, l.outcome))),
    h("a", { href: "#/activity", class: "see-details" }, "What happened?", " ›"));
}

// ------------------------------------------------------------------ routing
async function route() {
  if (!isAccountRoute()) { show(false); return; }
  show(true);
  window.scrollTo(0, 0);
  const hash = location.hash;
  if (!st.data && !st.loading) await load();
  if (hash.startsWith("#/accounts")) paintAll();
  else if (hash.startsWith("#/account/")) paintDetail(decodeURIComponent(hash.slice("#/account/".length)));
  else if (hash.startsWith("#/trade")) paintTicket();
}

export async function initAccounts() {
  await load();
  renderChip();
  window.addEventListener("hashchange", route);
  document.addEventListener("keydown", (e) => {
    if (e.altKey && !e.ctrlKey && !e.metaKey && (e.key === "a" || e.key === "A" || e.code === "KeyA")) { e.preventDefault(); openSwitcher(); }
  });
  route();
  setInterval(async () => { if (!document.hidden) { await load(); renderChip(); if (location.hash.startsWith("#/accounts")) paintAll(); } }, 30000);
}
