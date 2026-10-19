// Kestrel component library (Task 8, Phase 2). Dependency-free ES module; see DESIGN.md and the gallery at /design.
// Rules every component keeps: text is set with textContent (never parsed as markup), every control is keyboard operable with a
// visible focus ring and a 44 px target, status is an icon plus a word (never colour alone), and motion comes from tokens so
// prefers-reduced-motion turns it off. Data components accept state: "ready" | "loading" | "empty" | "error".
import { t, locale as activeLocale, language, currencyFormat } from "/static/i18n.js";

// ------------------------------------------------------------------ building blocks
export function h(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "dataset") Object.assign(node.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === undefined || kid === null || kid === false || kid === "") continue;
    node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return node;
}

const SVG_NS = "http://www.w3.org/2000/svg"; // the SVG namespace identifier (no request is ever made to it)
export function s(tag, attrs, ...kids) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  for (const kid of kids.flat()) if (kid) node.append(kid);
  return node;
}

// Line icons on a 24 px grid (DESIGN.md §6). One meaning per icon.
const ICONS = {
  running: [["circle", { cx: 12, cy: 12, r: 5, class: "fill" }]],
  paused: [["path", { d: "M9 6v12M15 6v12" }]],
  stopped: [["rect", { x: 7, y: 7, width: 10, height: 10, rx: 1.5, class: "fill" }]],
  attention: [["path", { d: "M12 4 21 19H3Z" }], ["path", { d: "M12 10v4M12 16.5v.5" }]],
  power: [["path", { d: "M12 3v9" }], ["path", { d: "M6.3 7.2a8 8 0 1 0 11.4 0" }]],
  up: [["path", { d: "M12 6 18 14H6Z", class: "fill" }]],
  down: [["path", { d: "M12 18 6 10h12Z", class: "fill" }]],
  help: [["circle", { cx: 12, cy: 12, r: 9 }], ["path", { d: "M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.3-1 .9-1 1.7M12 17v.5" }]],
  eye: [["path", { d: "M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6S2 12 2 12Z" }], ["circle", { cx: 12, cy: 12, r: 3 }]],
  eyeOff: [["path", { d: "M3 3l18 18M10.6 6.1A10 10 0 0 1 12 6c6.5 0 10 6 10 6a17 17 0 0 1-3 3.6M6.6 6.6A16 16 0 0 0 2 12s3.5 6 10 6a9.6 9.6 0 0 0 4.2-.9" }]],
  check: [["path", { d: "M5 12.5 10 17 19 7" }]],
  close: [["path", { d: "M6 6l12 12M18 6 6 18" }]],
  chevron: [["path", { d: "M9 6l6 6-6 6" }]],
  info: [["circle", { cx: 12, cy: 12, r: 9 }], ["path", { d: "M12 11v6M12 7.5v.5" }]],
  ask: [["path", { d: "M4 5h16v11H9l-5 4Z" }]],
};

export function icon(name, label) {
  const parts = ICONS[name] || ICONS.info;
  const node = s("svg", { viewBox: "0 0 24 24", class: "icon", "aria-hidden": label ? undefined : "true", role: label ? "img" : undefined, "aria-label": label },
    parts.map(([tag, attrs]) => s(tag, attrs)));
  return node;
}

let uid = 0;
const nextId = (prefix) => `${prefix}-${++uid}`;

// ------------------------------------------------------------------ Button
// variant: "primary" | "quiet" | "danger" | "freeze". setBusy(true) shows progress and blocks double submits.
export function Button({ label, sub, variant = "quiet", onClick, icon: iconName, disabled, type = "button", ariaLabel } = {}) {
  const node = h("button", { type, class: `k-btn k-btn-${variant}`, disabled, "aria-label": ariaLabel, onclick: onClick },
    iconName ? icon(iconName) : null, h("span", { class: "k-btn-label" }, label), sub ? h("small", {}, sub) : null);
  node.setBusy = (busy) => { node.disabled = !!busy; node.setAttribute("aria-busy", busy ? "true" : "false"); node.classList.toggle("is-busy", !!busy); };
  return node;
}

// ------------------------------------------------------------------ Card and Panel
export function Card({ title, actions, body, state = "ready", empty, error, variant } = {}) {
  const id = nextId("card");
  const head = title || actions ? h("div", { class: "k-card-head" }, title ? h("h2", { id }, title) : null, actions ? h("div", { class: "k-card-actions" }, actions) : null) : null;
  let content = body;
  if (state === "loading") content = Skeleton({ lines: 3 });
  else if (state === "empty") content = EmptyState(empty || { title: "Nothing here yet" });
  else if (state === "error") content = ErrorState(error || {});
  // the heading names the card for anyone navigating by headings; the card itself isn't a landmark, so repeated titles never clash
  return h("section", { class: `k-card${variant ? " k-card-" + variant : ""}`, "aria-busy": state === "loading" ? "true" : undefined }, head, content);
}

export function Panel({ title, body } = {}) {
  return h("div", { class: "k-panel" }, title ? h("h3", {}, title) : null, body);
}

// ------------------------------------------------------------------ StatusCard: one sentence about the bot, one action
const STATUS = {
  calm: { icon: "running", word: "Running" },
  paused: { icon: "paused", word: "Paused" },
  stopped: { icon: "stopped", word: "Stopped" },
  attention: { icon: "attention", word: "Needs attention" },
};
export function StatusCard({ tone = "calm", title, detail, action, state = "ready" } = {}) {
  if (state === "loading") return h("section", { class: "k-status k-status-loading", "aria-busy": "true" }, Skeleton({ lines: 2 }));
  if (state === "error") return ErrorState({ what: "Can't reach your bot right now.", fix: "Check that the computer it runs on is on and connected. This page retries by itself." });
  const meta = STATUS[tone] || STATUS.calm;
  return h("section", { class: `k-status k-status-${tone}`, role: "status" },
    h("div", { class: "k-status-word" }, icon(meta.icon), h("span", {}, meta.word)),
    h("p", { class: "k-status-title" }, title),
    detail ? h("p", { class: "k-status-detail" }, detail) : null,
    action ? Button({ label: action.label, onClick: action.onClick, variant: action.variant || "quiet" }) : null);
}

// ------------------------------------------------------------------ Meter and Gauge (risk limit used)
function limitWord(pct) {
  return pct >= 100 ? "at the limit" : pct >= 90 ? "very near the limit" : pct >= 70 ? "getting close" : "well within the limit";
}
export function Meter({ label, value, max, unit = "", hint, state = "ready" } = {}) {
  if (state === "loading") return h("div", { class: "k-meter", "aria-busy": "true" }, Skeleton({ lines: 1 }));
  if (state === "error") return h("div", { class: "k-meter" }, h("span", { class: "k-muted" }, label + ": not available right now"));
  const v = Number(value), m = Number(max);
  const pct = Number.isFinite(v) && Number.isFinite(m) && m > 0 ? Math.max(0, Math.min(100, (v / m) * 100)) : 0;
  const band = pct >= 90 ? "high" : pct >= 70 ? "mid" : "low";
  const fill = h("i", { class: "k-meter-fill" });
  fill.style.inlineSize = pct.toFixed(1) + "%";
  return h("div", { class: `k-meter k-meter-${band}` },
    h("div", { class: "k-meter-top" }, h("span", { class: "k-meter-label" }, label), h("span", { class: "k-meter-num" }, `${fmt(v)} of ${fmt(m)}${unit}`)),
    h("div", { class: "k-meter-bar", role: "meter", "aria-label": label, "aria-valuemin": 0, "aria-valuemax": m, "aria-valuenow": v, "aria-valuetext": `${Math.round(pct)}% used, ${limitWord(pct)}` }, fill),
    h("div", { class: "k-meter-word" }, `${Math.round(pct)}% used · ${limitWord(pct)}`, hint ? " · " + hint : ""));
}
export function Gauge({ label, value, max, unit = "" } = {}) {
  const v = Number(value), m = Number(max);
  const pct = m > 0 ? Math.max(0, Math.min(1, v / m)) : 0;
  const r = 34, c = 2 * Math.PI * r;
  const arc = s("circle", { cx: 40, cy: 40, r, class: "k-gauge-arc", "stroke-dasharray": `${(pct * c).toFixed(1)} ${c.toFixed(1)}` });
  return h("figure", { class: `k-gauge k-meter-${pct >= 0.9 ? "high" : pct >= 0.7 ? "mid" : "low"}` },
    s("svg", { viewBox: "0 0 80 80", role: "img", "aria-label": `${label}: ${Math.round(pct * 100)}% used, ${limitWord(pct * 100)}` },
      s("circle", { cx: 40, cy: 40, r, class: "k-gauge-track" }), arc),
    h("figcaption", {}, h("strong", {}, `${Math.round(pct * 100)}%`), h("span", {}, label), h("span", { class: "k-muted" }, `${fmt(v)} of ${fmt(m)}${unit}`)));
}

// ------------------------------------------------------------------ Toggle and ModeBanner
export function Toggle({ label, checked = false, onChange, description } = {}) {
  const id = nextId("toggle");
  const sw = h("button", { type: "button", class: "k-toggle", role: "switch", "aria-checked": String(!!checked), "aria-labelledby": id },
    h("span", { class: "k-toggle-thumb" }));
  sw.addEventListener("click", () => {
    const now = sw.getAttribute("aria-checked") !== "true";
    sw.setAttribute("aria-checked", String(now));
    if (onChange) onChange(now);
  });
  return h("div", { class: "k-toggle-row" }, h("span", { id, class: "k-toggle-label" }, label, description ? h("small", {}, description) : null), sw);
}

export function ModeBanner({ mode } = {}) {
  const live = mode === "live";
  const text = live ? "LIVE · real money" : mode === "paper" ? "PAPER · practice money" : "Mode unknown";
  return h("div", { class: `k-mode-banner k-mode-${live ? "live" : mode === "paper" ? "paper" : "unknown"}`, role: "status" },
    h("strong", {}, text));
}

// ------------------------------------------------------------------ StepCard (wizards)
export function StepCard({ step, total, title, why, body, status = "current" } = {}) {
  const word = status === "done" ? "Done" : status === "current" ? "Now" : "Next";
  return h("section", { class: `k-step k-step-${status}`, "aria-current": status === "current" ? "step" : undefined },
    h("div", { class: "k-step-num", "aria-hidden": "true" }, status === "done" ? icon("check") : String(step)),
    h("div", { class: "k-step-main" },
      h("p", { class: "k-step-meta" }, `Step ${step} of ${total} · ${word}`),
      h("h3", {}, title),
      why ? h("p", { class: "k-step-why" }, h("strong", {}, "Why this matters: "), why) : null,
      body || null));
}

// ------------------------------------------------------------------ Term: jargon that explains itself (hover, focus or tap)
export function Term({ term, definition, label } = {}) {
  const id = nextId("term");
  const tip = h("span", { id, class: "k-term-tip", role: "tooltip" }, h("strong", {}, term), " ", definition);
  const btn = h("button", { type: "button", class: "k-term", "aria-describedby": id, "aria-expanded": "false" }, label || term);
  const wrap = h("span", { class: "k-term-wrap" }, btn, tip);
  const place = () => {  // keep the open tooltip on screen: flip it to the other side when it would run off the edge
    tip.classList.remove("is-end");
    const r = tip.getBoundingClientRect();
    if (r.width && (r.right > document.documentElement.clientWidth - 8 || r.left < 8)) tip.classList.add("is-end");
  };
  const set = (open) => { btn.setAttribute("aria-expanded", String(open)); wrap.classList.toggle("is-open", open); if (open) place(); };
  wrap.addEventListener("mouseenter", place);
  let pointer = false;  // a tap or click toggles; keyboard focus opens (so a click doesn't open and then close it)
  btn.addEventListener("pointerdown", () => { pointer = true; });
  btn.addEventListener("focus", () => { if (!pointer) set(true); });
  btn.addEventListener("click", () => { set(btn.getAttribute("aria-expanded") !== "true"); pointer = false; });
  btn.addEventListener("keydown", (e) => { if (e.key === "Escape") set(false); });
  btn.addEventListener("blur", () => { set(false); pointer = false; });
  return wrap;
}

// ------------------------------------------------------------------ Toast (announced politely; never for trading results)
let toastHost = null;
export function toast(message, { tone = "info", timeout = 5000 } = {}) {
  if (!toastHost) { toastHost = h("div", { class: "k-toasts", role: "status", "aria-live": "polite" }); document.body.append(toastHost); }
  const close = h("button", { type: "button", class: "k-toast-close", "aria-label": "Dismiss" }, icon("close"));
  const node = h("div", { class: `k-toast k-toast-${tone}` }, icon(tone === "attention" ? "attention" : tone === "done" ? "check" : "info"), h("span", {}, message), close);
  let timer = null;
  const remove = () => { clearTimeout(timer); node.classList.add("is-leaving"); setTimeout(() => node.remove(), 220); };
  const arm = () => { if (timeout) timer = setTimeout(remove, timeout); };
  close.addEventListener("click", remove);
  node.addEventListener("mouseenter", () => clearTimeout(timer));
  node.addEventListener("mouseleave", arm);
  toastHost.append(node);
  arm();
  return node;
}

// ------------------------------------------------------------------ ConfirmSheet: plain-language summary, explicit confirm
// Resolves to { confirmed: boolean, code?: string }. Focus is trapped while open and returned afterwards; Escape cancels.
export function confirmSheet({ title, summary = [], confirmLabel = "Confirm", cancelLabel = "Cancel", tone = "quiet", needsCode = false } = {}) {
  return new Promise((resolve) => {
    const before = document.activeElement;
    const titleId = nextId("sheet");
    const code = needsCode ? h("input", { class: "k-input", inputmode: "numeric", maxlength: "6", autocomplete: "one-time-code", "aria-label": "6-digit code from your authenticator app", placeholder: "6-digit code" }) : null;
    const ok = Button({ label: confirmLabel, variant: tone === "danger" ? "danger" : tone === "freeze" ? "freeze" : "primary" });
    const cancel = Button({ label: cancelLabel, variant: "quiet" });
    const sheet = h("div", { class: "k-sheet", role: "dialog", "aria-modal": "true", "aria-labelledby": titleId },
      h("div", { class: "k-sheet-grip", "aria-hidden": "true" }),
      h("h2", { id: titleId }, title),
      h("ul", { class: "k-sheet-summary" }, summary.map((line) => h("li", {}, line))),
      code ? h("label", { class: "k-field" }, "Authenticator code", code) : null,
      h("div", { class: "k-sheet-actions" }, cancel, ok));
    const scrim = h("div", { class: "k-scrim" }, sheet);
    const finish = (result) => {
      scrim.classList.add("is-leaving");
      document.removeEventListener("keydown", onKey, true);
      setTimeout(() => { scrim.remove(); if (before && before.focus) before.focus(); resolve(result); }, 180);
    };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); finish({ confirmed: false }); }
      if (e.key === "Tab") {
        const focusables = [...sheet.querySelectorAll("button, input")].filter((n) => !n.disabled);
        const first = focusables[0], last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    };
    ok.addEventListener("click", () => {
      if (code && !/^\d{6}$/.test(code.value)) { code.setAttribute("aria-invalid", "true"); code.focus(); return; }
      finish({ confirmed: true, code: code ? code.value : undefined });
    });
    cancel.addEventListener("click", () => finish({ confirmed: false }));
    scrim.addEventListener("click", (e) => { if (e.target === scrim) finish({ confirmed: false }); });
    document.addEventListener("keydown", onKey, true);
    document.body.append(scrim);
    (code || cancel).focus();  // the safe choice gets focus first
  });
}

// ------------------------------------------------------------------ Skeleton, EmptyState, ErrorState
export function Skeleton({ lines = 3, label = "Loading" } = {}) {
  return h("div", { class: "k-skeleton", role: "status", "aria-label": label },
    Array.from({ length: lines }, (_, i) => h("span", { class: "k-skeleton-line", dataset: { w: String([92, 76, 60, 84][i % 4]) } })));
}
export function EmptyState({ title, body, action } = {}) {
  return h("div", { class: "k-empty" }, h("p", { class: "k-empty-title" }, title), body ? h("p", { class: "k-muted" }, body) : null,
    action ? Button({ label: action.label, onClick: action.onClick, variant: "quiet" }) : null);
}
export function ErrorState({ what = "Something didn't work.", fix = "Try again in a moment.", retry } = {}) {
  return h("div", { class: "k-error", role: "alert" },
    h("p", { class: "k-error-what" }, icon("attention"), h("span", {}, what)),
    h("p", { class: "k-error-fix" }, h("strong", {}, "How to fix it: "), fix),
    retry ? Button({ label: "Try again", onClick: retry, variant: "quiet" }) : null);
}

// ------------------------------------------------------------------ Tabs (WAI-ARIA tabs, arrow keys move between tabs)
export function Tabs({ tabs, selected, label = "Sections", onChange } = {}) {
  const list = h("div", { class: "k-tabs-list", role: "tablist", "aria-label": label });
  const panels = h("div", { class: "k-tabs-panels" });
  const buttons = [];
  const panelOf = new Map();
  const select = (id, focus) => {
    for (const b of buttons) {
      const on = b.dataset.id === id;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
      panelOf.get(b).hidden = !on;
      if (on && focus) b.focus();
    }
    if (onChange) onChange(id);
  };
  for (const t of tabs) {
    const tabId = nextId("tab"), panelId = nextId("panel");
    const b = h("button", { type: "button", role: "tab", id: tabId, class: "k-tab", "aria-controls": panelId, dataset: { id: t.id } }, t.label);
    b.addEventListener("click", () => select(t.id, false));
    b.addEventListener("keydown", (e) => {
      const i = buttons.indexOf(b);
      const step = { ArrowRight: 1, ArrowLeft: -1, Home: -i, End: buttons.length - 1 - i }[e.key];
      if (step === undefined) return;
      e.preventDefault();
      const rtl = getComputedStyle(list).direction === "rtl" && (e.key === "ArrowRight" || e.key === "ArrowLeft") ? -1 : 1;
      select(buttons[(i + step * rtl + buttons.length) % buttons.length].dataset.id, true);
    });
    buttons.push(b);
    list.append(b);
    const panel = h("div", { role: "tabpanel", id: panelId, class: "k-tab-panel", "aria-labelledby": tabId, tabindex: "0" }, t.panel);
    panelOf.set(b, panel);
    panels.append(panel);
  }
  const root = h("div", { class: "k-tabs" }, list, panels);
  select(selected || tabs[0].id, false);
  root.select = select;
  return root;
}

// ------------------------------------------------------------------ DataTable: sortable, one card per row on a phone
export function DataTable({ columns, rows = [], caption, sortKey, sortDir = "asc", state = "ready", empty, error, rowKey } = {}) {
  let key = sortKey, dir = sortDir;
  const table = h("table", { class: "k-table" });
  const wrap = h("div", { class: "k-table-wrap" }, table);
  const render = () => {
    table.replaceChildren();
    if (caption) table.append(h("caption", { class: "visually-hidden" }, caption));
    const head = h("tr", {}, columns.map((c) => {
      const sorted = c.key === key;
      const th = h("th", { scope: "col", class: c.align === "end" ? "k-end" : undefined, "aria-sort": c.sortable === false ? undefined : sorted ? (dir === "asc" ? "ascending" : "descending") : "none" });
      if (c.sortable === false) th.append(c.label);
      else th.append(h("button", { type: "button", class: "k-sort", onclick: () => { dir = key === c.key && dir === "asc" ? "desc" : "asc"; key = c.key; render(); } },
        c.label, h("span", { class: "k-sort-mark", "aria-hidden": "true" }, sorted ? (dir === "asc" ? "▲" : "▼") : "↕")));
      return th;
    }));
    table.append(h("thead", {}, head));
    const body = h("tbody", {});
    if (state === "loading") body.append(h("tr", {}, h("td", { colspan: columns.length }, Skeleton({ lines: 3 }))));
    else if (state === "error") body.append(h("tr", {}, h("td", { colspan: columns.length }, ErrorState(error || {}))));
    else if (!rows.length) body.append(h("tr", {}, h("td", { colspan: columns.length }, EmptyState(empty || { title: "Nothing to show yet." }))));
    else {
      const col = columns.find((c) => c.key === key);
      const sortedRows = col ? [...rows].sort((a, b) => compare(a[key], b[key]) * (dir === "asc" ? 1 : -1)) : rows;
      for (const r of sortedRows) {
        body.append(h("tr", { dataset: rowKey ? { key: String(r[rowKey]) } : undefined }, columns.map((c) => {
          const v = c.render ? c.render(r) : c.format ? c.format(r[c.key]) : r[c.key];
          return h("td", { "data-label": c.label, class: [c.align === "end" ? "k-end" : "", c.actions ? "k-actions" : ""].join(" ").trim() || undefined }, v ?? "—");
        })));
      }
    }
    table.append(body);
  };
  render();
  wrap.update = (next) => { rows = next.rows ?? rows; state = next.state ?? "ready"; render(); };
  return wrap;
}
function compare(a, b) {
  const na = Number(a), nb = Number(b);
  if (Number.isFinite(na) && Number.isFinite(nb)) return na - nb;
  return String(a ?? "").localeCompare(String(b ?? ""));
}

// ------------------------------------------------------------------ EquityChart and Sparkline (dataviz rules: one series,
// direct labels, no gridline clutter, a text summary for screen readers, "illustrative" when the data is not the customer's)
export function EquityChart({ points = [], currency = "", label = "Account value", illustrative = false, state = "ready", locale } = {}) {
  if (state === "loading") return h("figure", { class: "k-chart", "aria-busy": "true" }, Skeleton({ lines: 4, label: "Loading chart" }));
  if (state === "error") return h("figure", { class: "k-chart" }, ErrorState({ what: "The chart couldn't load.", fix: "It will try again with the next update." }));
  if (points.length < 2) return h("figure", { class: "k-chart" }, EmptyState({ title: "Not enough history yet", body: "The chart starts once there are a few readings." }));
  const W = 600, H = 200, P = 8;
  const vs = points.map((p) => Number(p.v));
  const lo = Math.min(...vs), hi = Math.max(...vs), span = hi - lo || 1;
  const x = (i) => P + (i / (points.length - 1)) * (W - 2 * P);
  const y = (v) => H - P - ((v - lo) / span) * (H - 2 * P);
  const d = points.map((p, i) => (i ? "L" : "M") + x(i).toFixed(1) + "," + y(Number(p.v)).toFixed(1)).join(" ");
  const first = vs[0], last = vs[vs.length - 1];
  const summary = `${label} went from ${fmt(first, locale)} to ${fmt(last, locale)} ${currency} over ${points.length} readings; lowest ${fmt(lo, locale)}, highest ${fmt(hi, locale)}.`;
  return h("figure", { class: "k-chart" },
    illustrative ? h("p", { class: "k-illustrative" }, "Illustrative data, not your account") : null,
    s("svg", { viewBox: `0 0 ${W} ${H}`, class: "k-chart-svg", role: "img", "aria-label": summary, preserveAspectRatio: "none" },
      s("path", { d: d + ` L${x(points.length - 1)},${H} L${x(0)},${H} Z`, class: "k-chart-area" }),
      s("path", { d, class: "k-chart-line" }),
      s("circle", { cx: x(points.length - 1), cy: y(last), r: 4, class: "k-chart-end" })),
    h("div", { class: "k-chart-labels" }, h("span", {}, `${fmt(first, locale)}`), h("span", {}, h("strong", {}, `${fmt(last, locale)} ${currency}`))),
    h("figcaption", { class: "k-muted" }, summary));
}
export function Sparkline({ values = [], label = "Trend" } = {}) {
  if (values.length < 2) return h("span", { class: "k-spark k-muted" }, "—");
  const lo = Math.min(...values), hi = Math.max(...values), span = hi - lo || 1;
  const d = values.map((v, i) => (i ? "L" : "M") + ((i / (values.length - 1)) * 100).toFixed(1) + "," + (22 - ((v - lo) / span) * 20).toFixed(1)).join(" ");
  return s("svg", { viewBox: "0 0 100 24", class: "k-spark", role: "img", "aria-label": `${label}: from ${fmt(values[0])} to ${fmt(values[values.length - 1])}`, preserveAspectRatio: "none" },
    s("path", { d, class: "k-chart-line" }));
}

// ------------------------------------------------------------------ GateView: the order path (static here; Phase 6 animates it)
// items: [{ id, label, outcome: "approved" | "rejected" | "pending", reason }]
export function GateView({ items = [], state = "ready" } = {}) {
  if (state === "loading") return h("figure", { class: "k-gate", "aria-busy": "true" }, Skeleton({ lines: 3 }));
  if (state === "error") return h("figure", { class: "k-gate" }, ErrorState({ what: "The gate view couldn't load.", fix: "The bot is unaffected; this view retries by itself." }));
  if (!items.length) return h("figure", { class: "k-gate" }, EmptyState({ title: "No orders yet today", body: "Each order the bot wants to send will appear here as it meets the gate." }));
  const lane = (outcome) => items.filter((i) => i.outcome === outcome);
  const chip = (i) => h("li", { class: `k-gate-item k-gate-${i.outcome}` },
    icon(i.outcome === "approved" ? "check" : i.outcome === "rejected" ? "stopped" : "paused"),
    h("span", {}, i.label), i.reason ? h("small", {}, i.reason) : null);
  return h("figure", { class: "k-gate" }, h("div", { class: "k-gate-inner" },
    h("div", { class: "k-gate-col" }, h("h3", {}, "Waiting"), h("ul", {}, lane("pending").map(chip))),
    h("div", { class: "k-gate-bar", role: "img", "aria-label": "The gate: every order is checked against your limits here" }, h("span", {}, "Risk check")),
    h("div", { class: "k-gate-col" }, h("h3", {}, "Passed"), h("ul", {}, lane("approved").map(chip))),
    h("div", { class: "k-gate-col" }, h("h3", {}, "Stopped at the gate"), h("ul", {}, lane("rejected").map(chip)))),
    h("figcaption", { class: "visually-hidden" }, `${lane("approved").length} passed, ${lane("rejected").length} stopped, ${lane("pending").length} waiting.`));
}

// ------------------------------------------------------------------ Mascot: the kestrel guide as a small inline vector
// It blinks now and then and can hop once when something good for set-up happens. Both stop under prefers-reduced-motion
// (components.css). Colours come from the tokens, so it follows the theme.
export function Mascot({ size = 56 } = {}) {
  const svg = s("svg", { viewBox: "0 0 100 100", class: "k-mascot", width: size, height: size, "aria-hidden": "true", focusable: "false" },
    s("ellipse", { cx: 50, cy: 91, rx: 22, ry: 4, class: "m-shadow" }),
    s("path", { d: "M42 14 L45 24 M50 11 L50 23 M58 14 L55 24", class: "m-crest" }),
    s("g", { class: "m-body" },
      s("ellipse", { cx: 50, cy: 58, rx: 34, ry: 31, class: "m-fur" }),
      s("path", { d: "M18 46 Q50 14 82 46 Q50 34 18 46Z", class: "m-cap" }),
      s("ellipse", { cx: 50, cy: 64, rx: 22, ry: 22, class: "m-belly" }),
      s("ellipse", { cx: 19, cy: 62, rx: 8, ry: 15, class: "m-wing m-wing-l" }),
      s("ellipse", { cx: 81, cy: 62, rx: 8, ry: 15, class: "m-wing m-wing-r" }),
      s("g", { class: "m-eyes" },
        s("circle", { cx: 38, cy: 54, r: 7, class: "m-eye" }), s("circle", { cx: 62, cy: 54, r: 7, class: "m-eye" }),
        s("circle", { cx: 40, cy: 52, r: 2, class: "m-glint" }), s("circle", { cx: 64, cy: 52, r: 2, class: "m-glint" }),
        s("rect", { x: 29, y: 45, width: 18, height: 18, rx: 9, class: "m-lid m-lid-l" }), s("rect", { x: 53, y: 45, width: 18, height: 18, rx: 9, class: "m-lid m-lid-r" })),
      s("path", { d: "M46 62 L54 62 L50 69Z", class: "m-beak" })),
    s("path", { d: "M40 88 l-3 6 M46 89 l-1 6 M60 88 l3 6 M54 89 l1 6", class: "m-feet" }));
  svg.hop = () => { svg.classList.remove("is-hopping"); void svg.getBoundingClientRect(); svg.classList.add("is-hopping"); };
  return svg;
}

// ------------------------------------------------------------------ GuideBubble: the kestrel guide speaks (hideable, never blocks)
export function GuideBubble({ text, basedOn = [], onHide, firstOfSession = false, tone = "calm" } = {}) {
  const hide = onHide ? h("button", { type: "button", class: "k-guide-hide", "aria-label": "Hide the guide", onclick: onHide }, icon("close")) : null;
  return h("div", { class: `k-guide k-guide-${tone}`, role: "group", "aria-label": "Guide" },  // a labelled group, not a landmark: it sits inside pages
    Mascot({ size: 56 }),
    h("div", { class: "k-guide-body" },
      h("p", {}, text),
      basedOn.length ? h("p", { class: "k-guide-source" }, "based on: ", basedOn.map((b, i) => [i ? ", " : "", b.href ? h("a", { href: b.href }, b.label) : b.label])) : null,
      firstOfSession ? h("p", { class: "k-guide-note" }, "This is an explanation, not investment advice.") : null),
    hide);
}

// ------------------------------------------------------------------ PrivacyMask: blurs amounts on screen (and hides them from screen readers)
export function setPrivacy(on) {
  document.documentElement.classList.toggle("privacy-on", !!on);
  for (const n of document.querySelectorAll(".k-private")) n.setAttribute("aria-hidden", on ? "true" : "false");
  for (const n of document.querySelectorAll(".k-private-alt")) n.hidden = !on;
}
export function Private(value) {
  return h("span", { class: "k-private-group" }, h("span", { class: "k-private" }, value), h("span", { class: "k-private-alt visually-hidden", hidden: true }, "hidden"));
}
export function PrivacyToggle({ on = false, onChange } = {}) {
  const b = h("button", { type: "button", class: "k-btn k-btn-quiet k-privacy", "aria-pressed": String(on), "aria-label": t("bar.hide") },
    icon(on ? "eyeOff" : "eye"), h("span", { class: "k-privacy-text" }, on ? t("bar.show") : t("bar.hide")));
  b.addEventListener("click", () => {
    const now = b.getAttribute("aria-pressed") !== "true";
    b.setAttribute("aria-pressed", String(now));
    b.replaceChildren(icon(now ? "eyeOff" : "eye"), h("span", { class: "k-privacy-text" }, now ? t("bar.show") : t("bar.hide")));
    setPrivacy(now);
    if (onChange) onChange(now);
  });
  return b;
}

// ------------------------------------------------------------------ formatting (display only; the bot keeps exact decimals)
export function fmt(v, locale) {
  const n = Number(v);
  if (!Number.isFinite(n)) return v === undefined || v === null ? "—" : String(v);
  return n.toLocaleString(locale || activeLocale(), { minimumFractionDigits: Math.abs(n) < 100 && n % 1 ? 2 : 0, maximumFractionDigits: 2 });
}
export function money(v, currency, locale) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  if (currency && language() !== "en" && !locale) return currencyFormat(n, currency);  // the language's own money format
  const text = n.toLocaleString(locale || activeLocale(), { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return currency ? `${text} ${currency}` : text;
}
// Direction as words, in the same calm tone for gains and losses (DESIGN.md §1).
export function Change(v, currency, locale) {
  const n = Number(v);
  if (!Number.isFinite(n) || n === 0) return h("span", { class: "k-change" }, "no change");
  return h("span", { class: "k-change" }, icon(n > 0 ? "up" : "down"), h("span", {}, `${n > 0 ? "up" : "down"} ${money(Math.abs(n), currency, locale)}`));
}
