// The Ask panel (Task 8, Phase 4.4): a calm chat with the guide, reachable from every screen. It explains; it can't act. Each
// answer says what it is based on, and says plainly when it is the standard explanation instead of an AI answer.
import { h, icon, Button, GuideBubble, Skeleton } from "/static/components.js";
import { ctx } from "/static/shell.js";

const SUGGESTIONS = {
  home: ["Walk me through today", "Why did the bot stop?", "What happens if my internet drops?"],
  activity: ["Walk me through today", "What does drawdown mean?", "Why do orders get refused?"],
  learn: ["What does drawdown mean?", "What is a stop-loss?", "What is paper mode?"],
  safety: ["What is a risk profile?", "What happens if my computer turns off?", "What does the kill switch do?"],
  connect: ["Is my money safe?", "What is an API key?", "What is paper mode?"],
  details: ["Walk me through today", "What does drawdown mean?", "Is my money safe?"],
};
let seenFooter = false;  // the "explanation, not advice" line is shown on the first answer of each visit

function screen() {
  if (document.body.dataset.uiMode !== "easy") return "details";
  const m = location.hash.match(/^#\/(home|activity|learn|safety|connect)/);
  return m ? m[1] : "home";
}

export function openAsk({ eventSeq = null, prefill = "" } = {}) {
  const before = document.activeElement;
  const log = h("div", { class: "ask-log", role: "log", "aria-live": "polite", "aria-label": "Conversation" });
  const input = h("input", { class: "k-input ask-input", placeholder: "Ask about your account or a word", maxlength: "400", "aria-label": "Your question", value: prefill, autocomplete: "off" });
  const send = Button({ label: "Ask", variant: "primary" });
  const recap = Button({ label: "Walk me through today", variant: "quiet" });
  const close = h("button", { type: "button", class: "ask-close", "aria-label": "Close" }, icon("close"));
  const chips = h("div", { class: "ask-chips" }, SUGGESTIONS[screen()].map((q) => h("button", { type: "button", class: "feed-filter", onclick: () => ask(q) }, q)));
  const panel = h("div", { class: "k-sheet ask-panel", role: "dialog", "aria-modal": "true", "aria-labelledby": "ask-title" },
    h("div", { class: "ask-head" }, h("h2", { id: "ask-title" }, "Ask Kestrel"), close),
    h("p", { class: "k-muted ask-sub" }, "I explain what your bot is doing. I can't give investment advice, and I can't change anything."),
    log, chips, h("div", { class: "ask-form" }, input, send), recap);
  const scrim = h("div", { class: "k-scrim ask-scrim" }, panel);
  const finish = () => { document.removeEventListener("keydown", onKey, true); scrim.remove(); if (before && before.focus) before.focus(); };
  const onKey = (e) => {
    if (e.key === "Escape") { e.preventDefault(); finish(); }
    if (e.key === "Tab") {
      const f = [...panel.querySelectorAll("button, input")].filter((n) => !n.disabled);
      if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
      else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
    }
  };

  async function ask(text, body = {}) {
    const q = (text ?? input.value).trim();
    if (!q && !body.kind) return;
    if (q) log.append(h("p", { class: "ask-you" }, h("span", { class: "visually-hidden" }, "You: "), q));
    input.value = "";
    const waiting = h("div", { class: "ask-wait" }, Skeleton({ lines: 2, label: "The guide is answering" }));
    log.append(waiting);
    scrim.querySelectorAll("button, input").forEach((n) => { if (n !== close) n.disabled = true; });
    let reply;
    try {
      reply = await ctx.api("/api/guide/ask", { body: { question: q, event_seq: eventSeq, lang: (ctx.getPrefs().language || "en"), ...body } });
    } catch (e) {
      reply = { answer: "I couldn't answer that just now. " + e.message, source: "template", based_on: [] };
    }
    waiting.remove();
    scrim.querySelectorAll("button, input").forEach((n) => { n.disabled = false; });
    const first = !seenFooter; seenFooter = true;
    const bubble = GuideBubble({ text: reply.answer, basedOn: (reply.based_on || []).map((b) => ({ label: b.label, href: b.href })), firstOfSession: first });
    log.append(bubble);
    bubble.querySelector(".k-mascot")?.hop?.();  // a small reaction to an answer arriving (stops under reduced motion)
    if (reply.note) log.append(h("p", { class: "note small ask-note" }, reply.note));
    if (reply.needs_native_review) log.append(h("p", { class: "note small ask-note" }, "Draft translation: needs native review. Risk wording is not final."));
    log.lastElementChild.scrollIntoView({ block: "nearest" });
    input.focus();
  }
  send.addEventListener("click", () => ask());
  recap.addEventListener("click", () => ask("", { kind: "recap" }));
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); ask(); } });
  close.addEventListener("click", finish);
  scrim.addEventListener("click", (e) => { if (e.target === scrim) finish(); });
  document.addEventListener("keydown", onKey, true);
  document.body.append(scrim);
  input.focus();
  if (eventSeq) ask("Explain this to me.", {});
  return { close: finish };
}
