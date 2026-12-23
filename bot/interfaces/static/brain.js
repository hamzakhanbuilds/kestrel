// Choosing your own model. The key is sent once, to the bot, and never read back.
const $ = (id) => document.getElementById(id);
let csrf = "";
let options = null;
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

const chosen = () => options.providers.find((p) => p.key === $("provider").value);
const option = (value, text) => Object.assign(document.createElement("option"), { value, textContent: text });

function say(id, text, good) {
  $(id).textContent = text;
  $(id).className = `result ${good ? "good" : "bad"}`;
}

// a tested connection belongs to what was typed; changing anything asks for a new test
function forget() {
  pending = null;
  $("save").hidden = true;
  $("test-result").textContent = "";
  $("save-result").textContent = "";
}

function show() {
  const p = chosen();
  const c = options.current;
  const same = c.provider === p.key;
  $("url-row").hidden = p.key !== "custom";
  $("base-url").required = p.key === "custom";
  $("base-url").value = same ? c.base_url : "";
  $("model").value = same && c.model ? c.model : p.default_model;
  $("model").placeholder = p.default_model || "as the service writes it";
  $("key").value = "";
  $("key").required = p.key_needed && !p.has_key;
  $("key-note").textContent = p.has_key
    ? "A key is already saved. Leave this empty to keep it."
    : p.key_needed ? "Kept on this computer and sent only to this service." : "Leave empty if your server needs none.";
  $("price-in").value = same && c.price_per_million ? c.price_per_million.input : "";
  $("price-out").value = same && c.price_per_million ? c.price_per_million.output : "";
  $("terms").textContent = p.terms;
  $("terms-link").hidden = !p.terms_url;
  if (p.terms_url) $("terms-link").href = p.terms_url;
  $("accepted").checked = false;
  forget();
}

function price() {
  const input = $("price-in").value.trim();
  const output = $("price-out").value.trim();
  return input || output ? { input, output } : null;
}

$("test").addEventListener("submit", async (event) => {
  event.preventDefault();
  forget();
  $("test-button").disabled = true;
  say("test-result", "Testing…", true);
  try {
    const result = await api("/api/brain/test", {
      provider: $("provider").value, model: $("model").value, base_url: $("base-url").value,
      api_key: $("key").value, price: price(), code: $("code").value,
    });
    if (result.ok) {
      pending = result.pending;
      $("save").hidden = false;
      say("test-result", result.detail || `${result.model} answered.`, !result.detail);
    } else {
      say("test-result", `The service did not accept it: ${result.detail}`, false);
    }
  } catch (e) {
    say("test-result", e.message, false);
  }
  $("code").value = "";
  $("test-button").disabled = false;
});

$("save").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/brain/save", {
      pending, account: $("account").value, timeframe: $("timeframe").value,
      instruments: $("instruments").value.split(",").map((s) => s.trim()).filter(Boolean),
      accepted_terms: $("accepted").checked,
    });
    $("key").value = "";
    pending = null;
    say("save-result", "Saved. Restart the bot, then open the desk. Auto trading starts OFF.", true);
  } catch (e) {
    say("save-result", e.message, false);
  }
});

function gate(text, link) {
  const p = Object.assign(document.createElement("p"), { textContent: `${text} ` });
  if (link) p.append(Object.assign(document.createElement("a"), { href: "/", textContent: link }));
  $("gate").replaceChildren(p);
}

async function start() {
  try {
    const session = await api("/api/session");
    if (!session.authenticated) throw Object.assign(new Error("Sign in first."), { status: 401 });
    csrf = session.csrf;
    options = await api("/api/brain");
  } catch (e) {
    if (e.status === 401) gate("Sign in on the main dashboard, then come back here.", "Sign in");
    else gate(e.status ? e.message : "The bot is not answering.", "Open the main dashboard");
    return;
  }
  const c = options.current;
  const using = options.providers.find((p) => p.key === c.provider);
  $("now").textContent = c.enabled && using ? `Set up now: ${using.label}, ${c.model || using.default_model}.` : "No model is set up yet.";
  if (!options.accounts.length) {
    gate("Connect a practice account for your broker first.", "Connect a broker");
    return;
  }
  $("provider").replaceChildren(...options.providers.map((p) => option(p.key, p.label)));
  if (using) $("provider").value = using.key;
  $("account").replaceChildren(...options.accounts.map((a) => option(a.name, a.name)));
  if (options.accounts.some((a) => a.name === c.account)) $("account").value = c.account;
  $("timeframe").replaceChildren(...options.timeframes.map((t) => option(t, t)));
  $("timeframe").value = c.timeframe;
  const account = options.accounts.find((a) => a.name === $("account").value);
  $("instruments").value = (c.instruments.length ? c.instruments : account.instruments).join(", ");
  $("test").hidden = false;
  show();
}

$("provider").addEventListener("change", show);
for (const id of ["model", "base-url", "key", "price-in", "price-out"]) $(id).addEventListener("input", forget);
start();
