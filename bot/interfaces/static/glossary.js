// The glossary: a searchable list of words, and the definitions behind every Term tooltip in the interface.
// The words are a data file (glossary.json) so the seller can edit them.
import { seeDetails } from "/static/shell.js";
import { h, Term, ErrorState, Skeleton } from "/static/components.js";

const $ = (id) => document.getElementById(id);
const content = { terms: new Map(), ready: false, failed: false };

export async function loadContent() {
  if (content.ready || content.failed) return;
  try {
    const glossary = await fetch("/static/glossary.json").then((r) => r.json());
    content.terms = new Map(glossary.terms.map((t) => [t.id, t]));
    content.ready = true;
  } catch (_) {
    content.failed = true;
  }
}

// A jargon word that explains itself; falls back to plain text if the glossary hasn't loaded or the id is unknown.
export function T(id, label) {
  const t = content.terms.get(id);
  return t ? Term({ term: t.term, definition: t.definition, label }) : document.createTextNode(label || id);
}

function glossaryView(query) {
  const q = query.trim().toLowerCase();
  const all = [...content.terms.values()].sort((a, b) => a.term.localeCompare(b.term));
  const hits = q ? all.filter((t) => (t.term + " " + t.definition).toLowerCase().includes(q)) : all;
  const input = h("input", { type: "search", class: "k-input glossary-search", placeholder: "Search words", "aria-label": "Search the glossary", value: query });
  const list = h("dl", { class: "glossary-list" }, hits.length ? hits.flatMap((t) => [h("dt", {}, t.term), h("dd", {}, t.definition)]) : [h("dd", {}, "No word matches that.")]);
  input.addEventListener("input", () => { glossaryState.q = input.value; const fresh = glossaryView(input.value); $("easy-learn").replaceChildren(fresh); $("easy-learn").querySelector(".glossary-search").focus(); const el = $("easy-learn").querySelector(".glossary-search"); el.setSelectionRange(el.value.length, el.value.length); });
  return h("section", { class: "k-card", "aria-labelledby": "gloss-h" }, h("h2", { id: "gloss-h" }, "Glossary"), input, list,
    h("div", {}, h("a", { href: "#sec-overview", class: "see-details", onclick: (e) => { e.preventDefault(); seeDetails("sec-overview"); } }, "See the details", " ›")));
}
const glossaryState = { q: "" };

export function renderGlossary() {
  const root = $("easy-learn");
  if (!content.ready) { root.replaceChildren(h("section", { class: "k-card" }, content.failed ? ErrorState({ what: "The glossary couldn't load.", fix: "Check your connection and reopen the page." }) : Skeleton({ lines: 4 }))); return; }
  root.replaceChildren(glossaryView(glossaryState.q));
}

export function initGlossary() {
  window.addEventListener("hashchange", () => { if (location.hash.startsWith("#/learn")) { renderGlossary(); window.scrollTo(0, 0); } });
  loadContent().then(renderGlossary);
}
