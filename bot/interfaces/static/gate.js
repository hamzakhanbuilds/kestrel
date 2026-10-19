// "Watch the gate" (Task 8, Phase 6): the order path as a picture. Every real decision the Risk Engine makes arrives on the left,
// meets the ember gate, and either passes through or stops there with its reason in plain words. It reads the same data as the
// Activity feed. Under prefers-reduced-motion nothing travels: each decision simply appears in its lane.
import { h, icon, EmptyState, ErrorState, Skeleton } from "/static/components.js";
import { ctx } from "/static/shell.js";

const $ = (id) => document.getElementById(id);
const MAX_PER_LANE = 6;
const reduced = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches || typeof Element.prototype.animate !== "function";
const st = { ready: false, error: false, maxSeq: 0, passed: [], stopped: [], busy: Promise.resolve(), timer: null };

export const isDecision = (i) => i.event_type === "risk_decision";
const outcome = (i) => (i.tone === "ok" ? "approved" : "rejected");
function label(i) {
  return i.summary.replace(/^Approved /, "").replace(/\.$/, "").replace(/^Didn't /, "").replace(/:.*$/, "");
}
function reason(i) {
  const said = (i.facts || []).find(([k]) => k === "The check said");
  return outcome(i) === "approved" ? "within every limit" : (said ? said[1] : i.summary.replace(/^[^:]*: /, "").replace(/\.$/, ""));
}

function chip(i) {
  const ok = outcome(i) === "approved";
  return h("li", { class: `k-gate-item k-gate-${ok ? "approved" : "rejected"}`, dataset: { seq: String(i.seq) } },
    icon(ok ? "check" : "stopped"), h("span", {}, ok ? i.summary.replace(/\.$/, "") : i.summary.replace(/:.*$/, "")),
    h("small", {}, ok ? "passed every check" : "Stopped at the gate: " + reason(i)));
}

function skeleton() {
  return h("figure", { class: "k-gate gate-live", "aria-labelledby": "gate-h" },
    h("div", { class: "k-gate-inner", id: "gate-inner" },
      h("div", { class: "k-gate-col", id: "gate-wait" }, h("h3", {}, "Arriving"), h("ul", {})),
      h("div", { class: "k-gate-bar", id: "gate-bar", role: "img", "aria-label": "The gate: every order is checked against your limits here" }, h("span", {}, "Risk check")),
      h("div", { class: "k-gate-col", id: "gate-pass" }, h("h3", {}, "Passed"), h("ul", { id: "gate-pass-list" })),
      h("div", { class: "k-gate-col", id: "gate-stop" }, h("h3", {}, "Stopped at the gate"), h("ul", { id: "gate-stop-list" }))));
}

function summaryText() {
  return `${st.passed.length} passed, ${st.stopped.length} stopped at the gate.`;
}

function settle(i) {
  const ok = outcome(i) === "approved";
  const list = $(ok ? "gate-pass-list" : "gate-stop-list");
  const items = ok ? st.passed : st.stopped;
  items.unshift(i);
  items.length = Math.min(items.length, MAX_PER_LANE);
  list.prepend(chip(i));
  while (list.children.length > MAX_PER_LANE) list.lastElementChild.remove();
  $("gate-summary").textContent = summaryText();
}

async function travel(i) {
  const inner = $("gate-inner");
  if (!inner || reduced()) return settle(i);
  const ok = outcome(i) === "approved";
  const box = inner.getBoundingClientRect();
  const at = (el) => { const r = el.getBoundingClientRect(); return { x: r.left + r.width / 2 - box.left, y: r.top + 56 - box.top }; };
  const from = at($("gate-wait")), gate = at($("gate-bar")), to = at($(ok ? "gate-pass" : "gate-stop"));
  gate.y = from.y + (gate.y - from.y);  // along the lane that the layout gives us
  const dot = h("div", { class: `gate-traveller ${ok ? "is-ok" : "is-stop"}`, "aria-hidden": "true" }, icon(ok ? "check" : "stopped"));
  dot.style.left = "0"; dot.style.top = "0";
  inner.append(dot);
  const move = (p) => `translate(${p.x - 14}px, ${p.y - 14}px)`;
  const total = Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--m-gate")) || 900;
  const toGate = dot.animate([{ transform: move(from), opacity: 0 }, { transform: move(from), opacity: 1, offset: 0.15 }, { transform: move(gate), opacity: 1 }], { duration: total * 0.55, easing: "cubic-bezier(.2,.7,.2,1)", fill: "forwards" });
  await toGate.finished.catch(() => {});
  if (ok) await dot.animate([{ transform: move(gate) }, { transform: move(to), opacity: 1 }, { transform: move(to), opacity: 0 }], { duration: total * 0.45, easing: "cubic-bezier(.2,.7,.2,1)", fill: "forwards" }).finished.catch(() => {});
  else {  // it stops: a short settle against the gate, then it drops into its lane
    await dot.animate([{ transform: move(gate) }, { transform: move({ x: gate.x - 6, y: gate.y }) }, { transform: move(gate) }], { duration: total * 0.2, fill: "forwards" }).finished.catch(() => {});
    await dot.animate([{ transform: move(gate), opacity: 1 }, { transform: move(to), opacity: 0 }], { duration: total * 0.25, fill: "forwards" }).finished.catch(() => {});
  }
  dot.remove();
  settle(i);
}

export async function refreshGate() {
  const root = $("easy-gate");
  if (!root || root.hidden) return;
  let items;
  try {
    items = (await ctx.api("/api/activity?limit=60&include_hidden=true")).items.filter(isDecision);
    st.error = false;
  } catch (e) {
    if (e.message === "signed out") return;
    st.error = true;
  }
  if (st.error) { paint(); return; }
  const fresh = items.filter((i) => i.seq > st.maxSeq).sort((a, b) => a.seq - b.seq);
  if (!st.ready) {  // the first picture is the recent past, shown at rest
    st.ready = true;
    paint();
    for (const i of fresh.slice(-MAX_PER_LANE * 2)) settle(i);
    st.maxSeq = Math.max(st.maxSeq, ...items.map((i) => i.seq), 0);
    if (!st.passed.length && !st.stopped.length) emptyNote();
    return;
  }
  st.maxSeq = Math.max(st.maxSeq, ...fresh.map((i) => i.seq), 0);
  $("gate-empty")?.remove();
  st.busy = st.busy.then(async () => { for (const i of fresh) { await travel(i); live(i); } });
}

function live(i) {
  const ok = outcome(i) === "approved";
  $("gate-live").textContent = ok ? `Passed: ${i.summary}` : `Stopped at the gate: ${i.summary}`;
}

function emptyNote() {
  if ($("gate-empty")) return;
  $("easy-gate").querySelector("figure").after(h("div", { id: "gate-empty" }, EmptyState({ title: "No orders yet today", body: "Each order the bot wants to send will appear here as it meets the gate." })));
}

function paint() {
  const root = $("easy-gate");
  const body = st.error ? ErrorState({ what: "The gate view couldn't load.", fix: "The bot is unaffected; this view retries by itself.", retry: refreshGate })
    : !st.ready ? Skeleton({ lines: 4, label: "Loading the gate" }) : skeleton();
  root.replaceChildren(h("section", { class: "k-card gate-card", "aria-labelledby": "gate-h" },
    h("a", { href: "#/activity", class: "see-details back" }, "‹ What happened"),
    h("h2", { id: "gate-h" }, "Watch the gate"),
    h("p", { class: "k-muted" }, "Every order the bot wants to send meets the gate first. It passes only if it clears every one of your limits. This is the same activity as the feed, as a picture."),
    body,
    h("p", { id: "gate-summary", class: "check-summary", role: "status" }, st.ready ? summaryText() : ""),
    h("p", { id: "gate-live", class: "visually-hidden", "aria-live": "polite" }),
    h("p", { class: "note small" }, "Decisions are shown the same way whichever way they go.")));
}

export function initGate() {
  const arrive = () => {
    if (location.hash.startsWith("#/gate")) { if (!st.ready) { paint(); } refreshGate(); if (!st.timer) st.timer = setInterval(() => { if (!document.hidden && location.hash.startsWith("#/gate")) refreshGate(); }, 3000); }
    else if (st.timer) { clearInterval(st.timer); st.timer = null; }
  };
  window.addEventListener("hashchange", arrive);
  arrive();
}
