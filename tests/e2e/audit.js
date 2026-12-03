// Dependency-free accessibility audit (WCAG 2.1 AA subset).  Used when axe-core is not available offline.
// Returns a list of violations: {rule, node, detail}.
(() => {
  const out = [];
  const label = (el) => (el.id ? "#" + el.id : el.tagName.toLowerCase() + (el.className && typeof el.className === "string" ? "." + el.className.split(" ")[0] : ""));
  const visible = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none"; };
  const add = (rule, el, detail = "") => out.push({ rule, node: label(el), detail });

  // language + title + landmarks
  if (!document.documentElement.lang) add("html-lang", document.documentElement);
  if (!document.title.trim()) add("document-title", document.documentElement);
  if (!document.querySelector("main")) add("landmark-main", document.body);
  if (document.querySelectorAll("h1").length !== 1) add("single-h1", document.body, String(document.querySelectorAll("h1").length));

  // accessible names
  const nameOf = (el) => {
    const lb = el.getAttribute("aria-labelledby");
    if (lb) return lb.split(" ").map((id) => document.getElementById(id)?.textContent || "").join(" ").trim();
    return (el.getAttribute("aria-label") || (el.labels && [...el.labels].map((l) => l.textContent).join(" ")) || el.textContent || el.getAttribute("title") || el.getAttribute("placeholder") || "").trim();
  };
  document.querySelectorAll("button, a[href], input:not([type=hidden]), select, textarea, [role=button]").forEach((el) => {
    if (!visible(el) && !el.classList.contains("sr-only")) return;
    if (!nameOf(el)) add("accessible-name", el);
  });
  document.querySelectorAll("img").forEach((img) => { if (!img.hasAttribute("alt")) add("img-alt", img); });
  document.querySelectorAll("svg:not([aria-hidden=true])").forEach((s) => { if (!s.getAttribute("aria-label") && !s.querySelector("title") && visible(s)) add("svg-name", s); });

  // duplicate ids
  const ids = {}; document.querySelectorAll("[id]").forEach((e) => { ids[e.id] = (ids[e.id] || 0) + 1; });
  Object.entries(ids).forEach(([id, n]) => { if (n > 1) add("duplicate-id", document.getElementById(id), id); });

  // touch targets >= 44px (WCAG 2.5.5 / mobile guidance); inline links in text are exempt
  document.querySelectorAll("button, a.btn, input[type=checkbox], select, summary").forEach((el) => {
    if (!visible(el) || el.closest(".sr-only") || el.classList.contains("sr-only")) return;
    const target = el.type === "checkbox" ? (el.closest("label, .frow") || el) : el;
    const r = target.getBoundingClientRect();
    if (r.width < 43.5 || r.height < 43.5) add("target-size", el, `${Math.round(r.width)}x${Math.round(r.height)}`);
  });

  // colour contrast (text only)
  const parse = (c) => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(",").map((x) => parseFloat(x)); return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }; };
  const lum = ({ r, g, b }) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); }; return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b); };
  const blend = (top, bottom) => ({ r: top.r * top.a + bottom.r * (1 - top.a), g: top.g * top.a + bottom.g * (1 - top.a), b: top.b * top.a + bottom.b * (1 - top.a), a: 1 });
  const bgOf = (el) => {
    const stack = []; for (let e = el; e; e = e.parentElement) { const c = parse(getComputedStyle(e).backgroundColor); if (c && c.a > 0) { stack.push(c); if (c.a === 1) break; } }
    let base = { r: 255, g: 255, b: 255, a: 1 }; if (!stack.length || stack[stack.length - 1].a < 1) base = parse(getComputedStyle(document.body).backgroundColor) || base;
    return stack.reverse().reduce((acc, c) => blend(c, acc), base);
  };
  const seen = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!n.textContent.trim()) continue;
    const el = n.parentElement; if (!el || seen.has(el) || !visible(el) || el.closest(".sr-only, dialog:not([open]), [hidden], .dlg:not([open])")) continue;
    seen.add(el);
    const st = getComputedStyle(el); if (parseFloat(st.opacity) < 1 && el.closest("[disabled]")) continue;
    const fg = parse(st.color); if (!fg) continue;
    const bg = bgOf(el); const text = blend(fg, bg);
    const l1 = lum(text), l2 = lum(bg); const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const px = parseFloat(st.fontSize), bold = parseInt(st.fontWeight, 10) >= 700;
    const need = px >= 24 || (px >= 18.66 && bold) ? 3 : 4.5;
    if (ratio < need) add("color-contrast", el, `${ratio.toFixed(2)} < ${need} (${st.color} on ${bg.r | 0},${bg.g | 0},${bg.b | 0})`);
  }
  return out;
})();
