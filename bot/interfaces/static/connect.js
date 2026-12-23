// "Connect a broker" (Task 8, Phase 4.2): pick where you trade, follow a beginner's steps, enter the details in masked fields,
// test the connection (nothing is saved by a test), then confirm and save. The details are never kept in the page after a good
// test, never put in the address bar, local storage or a cookie, and never sent anywhere but this bot.
import { h, icon, Button, StepCard, EmptyState, ErrorState, Skeleton, confirmSheet, toast } from "/static/components.js";
import { ctx } from "/static/shell.js";
import { celebrate } from "/static/moments.js";

const $ = (id) => document.getElementById(id);
const REGIONS = [["all", "All"], ["india", "India"], ["us", "United States"], ["global", "Global"], ["forex", "Forex"], ["crypto", "Crypto"]];
const NEEDS = {
  daily_login: "Needs a login each trading day", weekly_login: "Needs a fresh login about every 7 days", static_ip: "Needs a registered static IP address",
  algo_id: "May need an exchange Algo-ID per strategy", terminal: "Needs a program running on your computer", local_app: "Needs TWS or Gateway running",
  oauth_outside: "You get a token on the broker's site, then paste it here",
};
const STATUS = { pass: ["check", "Passed"], warn: ["attention", "Worth a look"], fail: ["attention", "Needs fixing"] };

const st = { draft: {}, brokers: null, error: null, region: "all", query: "", broker: null, step: 0, live: false, label: "", test: null, busy: false, ip: null, saved: null, names: [] };

async function loadCatalog() {
  try { st.brokers = await ctx.api("/api/brokers/catalog"); st.error = null; } catch (e) { st.error = e.message; }
  render(false);
}

function route() { const m = location.hash.match(/^#\/connect(?:\/([a-z0-9_]+))?/); return m ? m[1] || "" : null; }

// ------------------------------------------------------------------ 1. where do you trade?
function chooser() {
  if (st.error) return ErrorState({ what: "The list of brokers couldn't load.", fix: st.error, retry: loadCatalog });
  if (!st.brokers) return Skeleton({ lines: 5 });
  const q = st.query.trim().toLowerCase();
  const shown = st.brokers.filter((b) => (st.region === "all" || b.regions.includes(st.region)) && (!q || (b.name + " " + b.summary).toLowerCase().includes(q)));
  const search = h("input", { type: "search", class: "k-input", placeholder: "Search brokers", "aria-label": "Search brokers", value: st.query });
  search.addEventListener("input", () => { st.query = search.value; render(); $("easy-connect").querySelector("input[type=search]").focus(); });
  const chips = h("div", { class: "feed-filters", role: "group", "aria-label": "Region" }, REGIONS.map(([id, label]) => h("button", { type: "button", class: "feed-filter", "aria-pressed": String(st.region === id), onclick: () => { st.region = id; render(); } }, label)));
  return h("section", { class: "k-card" }, h("h2", {}, "Where do you trade?"), h("p", { class: "k-muted" }, "Pick your broker. Only brokers this bot can really connect to are listed."), search, chips,
    shown.length ? h("ul", { class: "broker-list" }, shown.map((b) => h("li", {}, h("a", { class: "broker-card", href: "#/connect/" + b.id },
      h("strong", {}, b.name), h("span", { class: "k-muted" }, b.summary),
      b.needs.length ? h("span", { class: "need-chips" }, b.needs.map((n) => h("span", { class: "need-chip" }, NEEDS[n] || n))) : null)))) : EmptyState({ title: "No broker matches that", body: "Try another region or a shorter search." }));
}

// ------------------------------------------------------------------ 2. one broker: steps, details, test, save
function wipe() { st.draft = {}; for (const i of document.querySelectorAll("#easy-connect [data-cred]")) i.value = ""; }
// what has been typed so far (kept in memory only, so a repaint never loses it; wiped after a good test or a save)
function values() { return Object.fromEntries(Object.entries(st.draft).map(([k, v]) => [k, v.trim()])); }

function field(b, f) {
  const input = h("input", {
    class: "k-input cred", type: f.secret ? "password" : "text", dataset: { cred: f.name }, autocomplete: "off", autocapitalize: "none", autocorrect: "off", spellcheck: "false",
    "data-lpignore": "true", "data-1p-ignore": "true", "aria-describedby": "help-" + f.name, "aria-required": String(f.required), placeholder: f.secret ? "Paste it here" : "",
  });
  input.value = st.draft[f.name] || "";
  input.addEventListener("input", () => { st.draft[f.name] = input.value; });
  const hint = h("p", { class: "note small", id: "hint-" + f.name }, "");
  if (f.soft_pattern) input.addEventListener("input", () => { hint.textContent = input.value && !new RegExp(f.soft_pattern).test(input.value.trim()) ? f.soft_hint : ""; });
  const paste = Button({ label: "Paste", variant: "quiet", ariaLabel: `Paste ${f.label}`, onClick: async () => {
    try { input.value = (await navigator.clipboard.readText()).trim(); input.dispatchEvent(new Event("input")); }
    catch (_) { toast("Your browser didn't allow pasting from the clipboard. Press Cmd+V (or Ctrl+V) in the box instead.", { tone: "info" }); }
  } });
  return h("div", { class: "cred-field" }, h("label", { class: "k-field" }, h("span", {}, f.label, f.required ? "" : " (optional)"), h("span", { class: "cred-row" }, input, paste)),
    h("p", { class: "note small", id: "help-" + f.name }, f.help || ""), hint);
}

function steps(b) {
  return h("div", { class: "step-list" }, b.steps.map((s, i) => StepCard({
    step: i + 1, total: b.steps.length, title: s.title, why: s.why, status: i < st.step ? "done" : i === st.step ? "current" : "next",
    body: i === st.step ? h("div", {}, h("p", {}, s.body), Button({ label: i === b.steps.length - 1 ? "I'm ready to enter the details" : "I've done this", variant: "primary", onClick: () => { st.step = Math.min(b.steps.length, st.step + 1); render(); } })) : null,  // finished steps shrink to their title
  })));
}

async function findAddress() {
  try { st.ip = (await ctx.api("/api/public-ip")).ip || "not available"; } catch (_) { st.ip = "not available"; }
  render();
}

// A second account at the same broker needs its own name, or it would replace the first.
function freeName(id) {
  const taken = new Set(st.names);
  let name = id;
  for (let n = 2; taken.has(name); n += 1) name = `${id}-${n}`;
  return name;
}

async function loadNames() {
  try { st.names = ((await ctx.api("/api/accounts")).accounts || []).map((a) => a.account_id); } catch (_) { st.names = []; }
  render(false);
}

function nameField(b) {
  const input = h("input", { id: "conn-name", class: "k-input", maxlength: "32", autocomplete: "off", autocapitalize: "none", spellcheck: "false" });
  input.value = st.label || freeName(b.id);
  const replaces = h("p", { class: "note small", role: "status" });
  const warn = () => { replaces.textContent = st.names.includes(input.value.trim().toLowerCase()) ? "You already have an account with this name. Saving replaces its details." : ""; };
  input.addEventListener("input", () => { st.label = input.value; st.test = null; warn(); });
  warn();
  return h("div", { class: "cred-field" }, h("label", { class: "k-field" }, "Name for this account", input),
    h("p", { class: "note small" }, "Letters, numbers, - and _ only. It tells your accounts apart."), replaces);
}

async function runTest(b) {
  const code = $("conn-code").value.trim();
  if (!/^\d{6}$/.test(code)) { $("conn-code").setAttribute("aria-invalid", "true"); $("conn-code").focus(); return; }
  st.busy = true; st.test = null; render();
  try {
    st.test = await ctx.api("/api/brokers/test", { body: { adapter: b.id, label: st.label.trim() || freeName(b.id), live: st.live, credentials: values(), code } });
    if (st.test.ok) wipe();  // the server holds the tested details for a few minutes; the page doesn't need them any more
  } catch (e) { st.test = { ok: false, checks: [{ name: "request", title: "The test couldn't run", status: "fail", detail: e.message, how: "" }], pending: null }; }
  st.busy = false; render();
}

async function save(b) {
  const instruments = ($("conn-instruments").value || "").split(",").map((x) => x.trim()).filter(Boolean);
  const r = await confirmSheet({
    title: `Save the ${b.name} connection?`, confirmLabel: st.test.live ? "It's my account: save" : "Save connection",
    summary: [`Your details are stored safely on this computer (in the system keychain or an owner-only file), never in the settings file.`,
      `${b.name} (${st.test.live ? "real money" : "practice money"}, account ${st.test.account_hint}) is added to your set-up.`,
      st.test.live ? "Saving does not turn on live trading. That needs the start-up check, your authenticator code and a typed acknowledgement." : "Practice uses simulated money. Nothing real is at stake.",
      ...(st.test.live ? ["By saving you confirm this account is yours and you are trading your own money. This is recorded with the time."] : []),
      "Restart the bot afterwards to start using it."],
  });
  if (!r.confirmed) return;
  try {
    st.saved = await ctx.api("/api/brokers/connect", { body: { pending: st.test.pending, instruments, owner_attested: Boolean(st.test.live) } });
    st.test = null; wipe();
    celebrate("broker");
  } catch (e) { toast(e.message, { tone: "attention", timeout: 9000 }); }
  ctx.refresh(); render();
}

function checklist() {
  if (st.busy) return Skeleton({ lines: 4, label: "Testing the connection" });
  if (!st.test) return null;
  return h("div", { class: "conn-result" },
    h("p", { class: "check-summary", role: "status" }, st.test.ok ? "The connection works." : "The connection needs fixing before it can be saved."),
    h("ul", { class: "check-list" }, st.test.checks.map((c) => {
      const [ic, word] = STATUS[c.status] || STATUS.warn;
      return h("li", { class: `check-row check-${c.status}` }, h("span", { class: "check-status" }, icon(ic), h("span", {}, word)),
        h("div", { class: "check-main" }, h("strong", {}, c.title), c.detail ? h("span", {}, c.detail) : null, c.how ? h("span", { class: "check-how" }, h("strong", {}, "What to do: "), c.how) : null,
          c.raw ? h("details", {}, h("summary", {}, "The broker's exact message"), h("code", {}, c.raw)) : null));
    })));
}

function flow(b) {
  const india = b.needs.includes("static_ip");
  const entering = st.step >= b.steps.length;
  const body = [
    h("a", { href: "#/connect", class: "see-details back" }, "‹ All brokers"),
    h("h2", { class: "lesson-title" }, b.name),
    h("p", { class: "k-muted" }, b.summary),
    b.needs.length ? h("p", { class: "need-chips" }, b.needs.map((n) => h("span", { class: "need-chip" }, NEEDS[n] || n))) : null,
    h("p", { class: "note maturity" }, h("strong", {}, "Good to know: "), b.maturity),
    entering ? null : Button({ label: "I already have my key: skip to the form", variant: "quiet", onClick: () => { st.step = b.steps.length; render(); } }),
    steps(b),
  ];
  if (entering) {
    body.push(h("section", { class: "k-card conn-form", "aria-labelledby": "conn-h" },
      h("h3", { id: "conn-h" }, "Enter your details"),
      nameField(b),
      h("fieldset", { class: "env-choice" }, h("legend", {}, "Which account?"),
        h("label", { class: "env-opt" }, h("input", { type: "radio", name: "env", checked: !st.live, onchange: () => { st.live = false; st.test = null; render(); } }), h("span", {}, h("strong", {}, "Practice with fake money first"), h("small", {}, "Recommended. Uses your broker's practice account. Nothing real is at stake."))),
        h("label", { class: "env-opt" }, h("input", { type: "radio", name: "env", checked: st.live, onchange: () => { st.live = true; st.test = null; render(); } }), h("span", {}, h("strong", {}, "Real money"), h("small", {}, "Uses your real account. Connecting doesn't start live trading: that needs the start-up check, your authenticator code and a typed acknowledgement.")))),
      india ? h("div", { class: "ip-box" }, Button({ label: "Find this computer's public address", variant: "quiet", onClick: findAddress }),
        st.ip ? h("p", { role: "status" }, "Your public address is ", h("strong", {}, st.ip), ". Register exactly this with your broker.") : h("p", { class: "note small" }, "This asks an outside service (api.ipify.org) for your address, only when you press the button.")) : null,
      b.fields.length ? b.fields.map((f) => field(b, f)) : h("p", { class: "k-muted" }, "This broker needs no key. The bot connects to a program on this computer."),
      h("p", { class: "note small" }, "Keys are hidden as you type and are sent only to this bot. Never share them, and never type a broker password here."),
      h("label", { class: "k-field" }, "Your authenticator code", h("input", { id: "conn-code", class: "k-input", inputmode: "numeric", maxlength: "6", autocomplete: "one-time-code", placeholder: "6 digits" })),
      Button({ label: st.busy ? "Testing" : "Test connection", variant: "primary", disabled: st.busy, onClick: () => runTest(b) }),
      checklist(),
      st.test && st.test.ok ? h("div", { class: "conn-save" },
        h("label", { class: "k-field" }, "Instruments to trade (separated by commas)", h("input", { id: "conn-instruments", class: "k-input", placeholder: "XNAS:AAPL,XNAS:MSFT", autocomplete: "off" })),
        Button({ label: "Save and connect", variant: "primary", onClick: () => save(b) })) : null));
  }
  return h("section", { class: "k-card lesson" }, body);
}

function done() {
  return h("section", { class: "k-card" }, h("h2", {}, "Broker connected"),
    h("p", {}, `${st.saved.label} is saved.${st.saved.mode_set_to_paper ? " The bot is set to practice mode." : ""}`),
    h("p", { class: "check-how" }, h("strong", {}, "One more step: "), "restart the bot so it uses the new connection. In Kestrel Desk choose Bot, Stop Bot, then Bot, Start Paper Bot."),
    h("a", { href: "#/safety", class: "see-details" }, "Run the start-up check in Safety", " ›"));
}

// user actions repaint at once; only the background catalogue load (force = false) waits if someone is typing a detail
export function render(force = true) {
  const root = $("easy-connect");
  if (!root) return;
  const r = route();
  if (r === null) return;
  const active = document.activeElement;
  if (!force && active && active.matches && active.matches("[data-cred], #conn-code, #conn-instruments") && root.contains(active)) return;
  if (st.saved) { root.replaceChildren(done()); return; }
  const b = r && st.brokers ? st.brokers.find((x) => x.id === r) : null;
  if (r && st.brokers && !b) { root.replaceChildren(h("section", { class: "k-card" }, EmptyState({ title: "That broker isn't in the list" }), h("a", { href: "#/connect", class: "see-details" }, "‹ All brokers"))); return; }
  if (b && st.broker !== b.id) { Object.assign(st, { broker: b.id, step: 0, live: false, test: null, ip: null, label: "", draft: {} }); loadNames(); }
  root.replaceChildren(b ? flow(b) : chooser());
}

export function initConnect() {
  let asked = false;
  const ensure = () => { if (!asked && route() !== null) { asked = true; loadCatalog(); } };  // the list is fetched only when the screen is opened
  window.addEventListener("hashchange", () => {
    if (route() === null) return;
    ensure();
    if (route() === "") st.broker = null;
    render();
    window.scrollTo(0, 0);
  });
  ensure();
}
