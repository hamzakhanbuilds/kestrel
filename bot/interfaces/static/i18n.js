// Languages (Task 8, Phase 7.1). Messages live in msg-<lang>.json; English is complete and is the fallback for anything a draft
// language doesn't have. Arabic and Hindi are drafts marked "needs native review", and they deliberately leave out every `risk.*`
// message: safety and legal wording is never shown in a machine-drafted translation, so it always appears in English.
// Numbers, money and dates follow the language's locale. The layout is right-to-left for Arabic.

const LANGS = { en: { dir: "ltr" }, ar: { dir: "rtl" }, hi: { dir: "ltr" } };
export const LANGUAGES = [["en", "English"], ["ar", "العربية (draft)"], ["hi", "हिन्दी (draft)"]];
const HINT = "kestrel.lang";

let lang = "en";
let messages = {};
let fallback = {};
let meta = {};

export function savedLanguage() {
  try { const v = localStorage.getItem(HINT); return v in LANGS ? v : "en"; } catch (_) { return "en"; }
}
export function rememberLanguage(code) {
  try { localStorage.setItem(HINT, code); } catch (_) { /* storage blocked: the saved preference still applies after sign-in */ }
}

// Without the words every label would show as its key, so a failed fetch is tried again before giving up.
async function load(code, tries = 5) {
  let res = null;
  try { res = await fetch(`/static/msg-${code}.json`); } catch (_) { /* tried again below */ }
  if ((!res || res.status === 429 || res.status >= 500) && tries > 1) {
    await new Promise((again) => setTimeout(again, 1500));
    return load(code, tries - 1);
  }
  if (!res) throw new Error(`no messages for ${code}`);
  if (!res.ok) throw new Error(`no messages for ${code}`);
  return res.json();
}

export async function initI18n(code = savedLanguage()) {
  lang = code in LANGS ? code : "en";
  try { fallback = await load("en"); } catch (_) { fallback = {}; }
  messages = fallback;
  meta = fallback._meta || {};
  if (lang !== "en") {
    try { messages = { ...fallback, ...(await load(lang)) }; meta = messages._meta || {}; } catch (_) { lang = "en"; messages = fallback; }
  }
  document.documentElement.lang = lang;
  document.documentElement.dir = LANGS[lang].dir;
  applyStatic();
  return lang;
}

export const language = () => lang;
export const isDraft = () => meta.status === "draft";

// t("home.status.running"), t("offline.stale", { time: "10:41" }). A missing key falls back to English, then to the key itself.
export function t(key, vars) {
  const raw = messages[key] ?? fallback[key] ?? key;
  return vars ? raw.replace(/\{(\w+)\}/g, (m, name) => (name in vars ? String(vars[name]) : m)) : raw;
}

// Static markup: data-i18n="key" sets the text; data-i18n-attr="placeholder:key, aria-label:key" sets attributes.
export function applyStatic(root = document) {
  for (const el of root.querySelectorAll("[data-i18n]")) el.textContent = t(el.dataset.i18n);
  for (const el of root.querySelectorAll("[data-i18n-attr]")) {
    for (const pair of el.dataset.i18nAttr.split(",")) {
      const [attr, key] = pair.split(":").map((x) => x.trim());
      if (attr && key) el.setAttribute(attr, t(key));
    }
  }
}

// ------------------------------------------------------------------ locale-aware numbers, money and dates
export function locale() {
  if (lang === "ar") return "ar-AE-u-nu-latn";  // Western digits, as is usual for money in the region
  if (lang === "hi") return "hi-IN";  // lakh and crore grouping
  const nav = (typeof navigator !== "undefined" && navigator.language) || "en-US";
  return nav.startsWith("en") ? nav : "en-US";
}

export function number(value, { min = 0, max = 2 } = {}) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toLocaleString(locale(), { minimumFractionDigits: min, maximumFractionDigits: max }) : String(value ?? "—");
}

// Real currencies (AED, INR, USD, EUR, ...) use the locale's own money format; anything Intl doesn't know (USDT, a crypto code)
// is written as a number followed by its code.
export function currencyFormat(value, code) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  if (code && /^[A-Z]{3}$/.test(code)) {
    try { return new Intl.NumberFormat(locale(), { style: "currency", currency: code }).format(n); } catch (_) { /* not an ISO code */ }
  }
  return number(n, { min: 2, max: 2 }) + (code ? ` ${code}` : "");
}

export const formatTime = (d) => new Date(d).toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });
export const formatDateTime = (d) => new Date(d).toLocaleString(locale(), { dateStyle: "medium", timeStyle: "short" });
