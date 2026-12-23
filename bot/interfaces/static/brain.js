// Choosing the AI brain. A key is sent once, to the bot, and never read back.
const $ = (id) => document.getElementById(id);
const first = new URLSearchParams(location.search).has("first");  // shown right after first sign-in
const SKIPPED = "brain-skipped";
let csrf = "";
let options = null;
let picked = null;  // the service being connected
let pending = null;

async function api(path, body) {
  const request = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, request);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(data.detail || "That did not work."), { status: res.status });
  return data;
}

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v);
  }
  el.append(...children);
  return el;
}

function say(id, text, good) {
  $(id).textContent = text;
  $(id).className = `result ${good ? "good" : "bad"}`;
}

function link(id, url, text) {
  $(id).hidden = !url;
  $(id).textContent = text;
  if (url) $(id).href = url;
}

const appName = () => document.querySelector(".brand").textContent;
const saidNow = (p, done) => done.needs_broker
  ? `${p.label} is saved. One thing left: connect a practice account for your broker.`
  : done.restart_needed
    ? `${p.label} is saved. Restart ${appName()} to use it.`
    : `Now using ${p.label}. Auto trading stays OFF until you press ON.`;

// with no broker yet, the next step is to connect one
function onwards(done) {
  $("back").hidden = false;
  $("back").textContent = done.needs_broker ? "Connect a broker" : "Open the desk";
  $("back").href = done.needs_broker ? "/#/connect" : "/hamza";
  if (done.needs_broker) $("skip").hidden = true;
}

function choices() {
  const current = options.current.enabled ? options.current.provider : null;
  $("choices").replaceChildren(...options.providers.map((p) => {
    const using = p.key === current;
    const state = using ? `In use, ${p.model || p.suggested}` : p.connected ? "Connected" : "";
    // chosen before any broker, and the broker listed no instruments: they have to be typed once
    const unfinished = !current && options.accounts.length > 0 && !options.current.instruments.length
      && !options.accounts.some((a) => a.instruments.length);
    const ready = p.connected && !unfinished;
    const action = using ? "Change" : ready ? "Use" : p.connected ? "Set up" : "Connect";
    const button = h("button", { type: "button", "aria-label": `${action} ${p.label}`,
      onclick: () => (!using && ready ? use(p) : open(p)) }, action);
    button.disabled = Boolean(options.blocked);
    return h("li", { class: using ? "using" : "", "data-provider": p.key },
      h("div", {}, h("b", {}, p.label), h("span", {}, p.blurb), h("small", {}, state)), button);
  }));
}

async function use(p) {
  say("said", "", true);
  try {
    const done = await api("/api/brain/use", { provider: p.key });
    await load();
    say("said", saidNow(p, done), true);
    onwards(done);
  } catch (e) { say("said", e.message, false); }
}

// a tested connection belongs to what was typed; changing anything asks for a new test
function forget() {
  pending = null;
  $("anyway").hidden = true;
  $("result").textContent = "";
  link("fix-link", "", "");
}

async function open(p) {
  picked = p;
  const c = options.current;
  const same = c.provider === p.key;
  const address = p.key === "custom" || p.key === "local";
  $("connect-title").textContent = `Connect ${p.label}`;
  $("blurb").textContent = p.blurb;
  link("keys-link", p.keys_url, p.key === "claude_code" ? "Get Claude Code" : `Get a key from ${p.label}`);
  $("url-row").hidden = !address;
  $("base-url").required = address;
  $("base-url").value = same ? c.base_url : "";
  $("model").value = p.model || p.suggested;
  $("key-row").hidden = p.key === "claude_code" || p.key === "local";
  $("key").value = "";
  $("key").required = p.key_needed && !p.has_key;
  $("key-note").textContent = p.key === "claude_code" ? "No key needed. It uses the Claude Code sign-in on this computer."
    : p.key === "local" ? "No key needed." : p.has_key ? "A key is already saved. Leave this empty to keep it."
    : p.key_needed ? "Kept in this computer's secure storage, sent only to this service and never shown again."
    : "Leave empty if your server needs none.";
  $("price-in").value = same && c.price_per_million ? c.price_per_million.input : "";
  $("price-out").value = same && c.price_per_million ? c.price_per_million.output : "";
  $("terms").textContent = p.terms;
  link("terms-link", p.terms_url, "Read the terms");
  $("accepted").checked = false;
  $("code").value = "";
  $("found").replaceChildren();
  $("models").replaceChildren();
  const trades = options.accounts.length > 0;
  $("trading").hidden = !trades;
  $("instruments").required = trades;
  $("more-title").textContent = trades ? "Model, cost and what it trades" : "Model and cost";
  // open the details only when something in them still has to be filled in
  $("more").open = !$("model").value || (trades && !$("instruments").value) || p.key === "custom";
  forget();
  $("said").textContent = "";
  $("choices").hidden = true;
  $("skip").hidden = true;
  $("connect").hidden = false;
  $("connect").scrollIntoView();
  if (p.key === "local") await findLocal();
}

async function findLocal() {
  $("found").replaceChildren(h("p", { class: "muted" }, "Looking for Ollama and LM Studio…"));
  const found = await api("/api/brain/local").catch(() => []);
  if (!found.length) {
    $("found").replaceChildren(h("p", { class: "muted" }, "Neither is running. Install Ollama (ollama.com) or LM Studio (lmstudio.ai), download a model, start it, then "),
      h("button", { type: "button", onclick: findLocal }, "Look again"));
    return;
  }
  const pick = h("select", { "aria-label": "Model on this computer" },
    ...found.flatMap((s) => s.models.map((m) => h("option", { value: `${s.base_url} ${m}` }, `${m} (${s.name})`))));
  const take = () => {
    const [url, model] = pick.value.split(" ");
    $("base-url").value = url;
    $("model").value = model;
    forget();
  };
  pick.addEventListener("change", take);
  $("found").replaceChildren(h("label", {}, "Model on this computer", pick));
  $("url-row").hidden = true;
  take();
}

function close() {
  picked = null;
  $("connect").hidden = true;
  $("choices").hidden = false;
  $("skip").hidden = !first;
}

function price() {
  const input = $("price-in").value.trim();
  const output = $("price-out").value.trim();
  return input || output ? { input, output } : null;
}

async function save() {
  const p = picked;
  try {
    const done = await api("/api/brain/save", {
      pending, account: $("account").value, timeframe: $("timeframe").value,
      instruments: $("instruments").value.split(",").map((s) => s.trim()).filter(Boolean),
      accepted_terms: $("accepted").checked,
    });
    $("key").value = "";
    close();
    await load();
    say("said", saidNow(p, done), true);
    onwards(done);
    window.scrollTo(0, 0);
  } catch (e) {
    say("result", e.message, false);
  }
}

$("connect").addEventListener("submit", async (event) => {
  event.preventDefault();
  forget();
  $("go").disabled = true;
  say("result", "Testing…", true);
  try {
    const result = await api("/api/brain/test", {
      provider: picked.key, model: $("model").value, base_url: $("base-url").value,
      api_key: $("key").value, price: price(), code: $("code").value,
    });
    if (!result.ok) {
      say("result", result.detail, false);
      link("fix-link", result.link, result.link_text);
    } else {
      pending = result.pending;
      if (result.detail) {  // it answered, but the desk may not be able to read it
        say("result", result.detail, false);
        $("anyway").hidden = false;
      } else await save();
    }
  } catch (e) {
    say("result", e.message, false);
  }
  $("code").value = "";
  $("go").disabled = false;
});
// a field the browser wants filled may be folded away
$("connect").addEventListener("invalid", () => { $("more").open = true; }, true);
$("anyway").addEventListener("click", save);
$("cancel").addEventListener("click", close);
$("skip").addEventListener("click", () => localStorage.setItem(SKIPPED, "1"));
for (const id of ["model", "base-url", "key", "price-in", "price-out"]) $(id).addEventListener("input", forget);

function gate(text, label) {
  $("gate").replaceChildren(h("p", {}, `${text} `, ...(label ? [h("a", { href: "/" }, label)] : [])));
}

async function load() {
  options = await api("/api/brain");
  if (!options.available) throw Object.assign(new Error("Choosing a model from this page isn't available here."), { status: 501 });
  const c = options.current;
  $("account").replaceChildren(...options.accounts.map((a) => h("option", { value: a.name }, a.name)));
  if (options.accounts.some((a) => a.name === c.account)) $("account").value = c.account;
  $("timeframe").replaceChildren(...options.timeframes.map((t) => h("option", { value: t }, t)));
  $("timeframe").value = c.timeframe;
  const account = options.accounts.find((a) => a.name === $("account").value);
  $("instruments").value = (c.instruments.length ? c.instruments : account?.instruments ?? []).join(", ");
  if (options.blocked) say("said", `To change the brain, ${options.blocked}.`, false);
  choices();
}

async function start() {
  $("step").hidden = !first;
  if (first) $("back").hidden = true;
  try {
    const session = await api("/api/session");
    if (!session.authenticated) throw Object.assign(new Error("Sign in first."), { status: 401 });
    csrf = session.csrf;
    await load();
  } catch (e) {
    if (e.status === 401) gate("Sign in on the main dashboard, then come back here.", "Sign in");
    else gate(e.status ? e.message : "The bot is not answering.", "Open the main dashboard");
    return;
  }
  $("skip").hidden = !first;
}

start();
