(() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e); return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none"; };
  const labelledBy = (e) => (e.getAttribute("aria-labelledby") || "").split(" ").map((id) => document.getElementById(id)?.textContent || "").join(" ").trim();
  const label = (e) => (e.getAttribute("aria-label") || labelledBy(e) || e.labels?.[0]?.textContent || e.textContent || e.getAttribute("placeholder") || e.title || "").trim().slice(0, 40);
  const desc = (e) => e.tagName.toLowerCase() + (e.id ? "#" + e.id : "") + (e.className && typeof e.className === "string" ? "." + e.className.split(" ").join(".") : "");
  const controls = [...document.querySelectorAll("button, a[href], input, select, textarea")].filter(vis);
  const small = controls.filter((e) => { const r = e.getBoundingClientRect(); return e.type !== "checkbox" && (r.height < 43.5 || r.width < 43.5)  /* half a pixel of slack for animated panels */; })
    .map((e) => { const r = e.getBoundingClientRect(); return desc(e) + " '" + label(e) + "' " + Math.round(r.width) + "x" + Math.round(r.height); });
  const unnamed = controls.filter((e) => !label(e) && !(e.closest("label"))).map(desc);
  const parse = (c) => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(",").map(Number); return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }; };
  const lum = ({ r, g, b }) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }; return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  const bgOf = (e) => { for (let n = e; n; n = n.parentElement) { const s = getComputedStyle(n); const c = parse(s.backgroundColor); if (c && c.a > 0.5) return c; if (s.backgroundImage && s.backgroundImage !== "none") return null; } return parse(getComputedStyle(document.body).backgroundColor); };
  const low = [];
  const seen = new Set();
  for (const e of document.querySelectorAll("body *")) {
    if (!vis(e) || !e.childNodes.length) continue;
    const text = [...e.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent.trim()).join(" ").trim();
    if (!text) continue;
    const s = getComputedStyle(e); const fg = parse(s.color); const bg = bgOf(e);
    if (!fg || !bg) continue;
    const L1 = lum(fg), L2 = lum(bg); const ratio = (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05);
    const size = parseFloat(s.fontSize); const bold = Number(s.fontWeight) >= 700;
    const need = size >= 24 || (bold && size >= 18.66) ? 3 : 4.5;
    const key = desc(e) + text.slice(0, 20);
    if (ratio < need && !seen.has(key)) { seen.add(key); low.push(desc(e) + " '" + text.slice(0, 30) + "' " + ratio.toFixed(2) + " (needs " + need + ")"); }
  }
  const overflow = document.documentElement.scrollWidth > innerWidth + 1;
  const wide = [...document.querySelectorAll("body *")].filter((e) => vis(e) && e.getBoundingClientRect().right > innerWidth + 1 && !e.closest(".scroll")).slice(0, 10).map(desc);
  const headings = [...document.querySelectorAll("h1,h2,h3")].filter(vis).map((h) => h.tagName + ":" + h.textContent.trim().slice(0, 30));
  return JSON.stringify({ width: innerWidth, smallTargets: small, unnamedControls: unnamed, lowContrast: low.slice(0, 40), pageOverflowsX: overflow, widerThanViewport: wide, headings, landmarks: [...document.querySelectorAll("header,main,nav,footer,[role]")].map(desc).slice(0, 20) });
})()
