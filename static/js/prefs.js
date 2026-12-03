/* Per-viewer conveniences only (theme, text size).  Every access is wrapped: storage may be blocked. */
const STEPS = [0.9, 1, 1.15, 1.3, 1.5];

function get(key) { try { return localStorage.getItem(key); } catch { return null; } }
function set(key, val) { try { localStorage.setItem(key, val); } catch { /* ignore */ } }

export function theme() { const t = get("vh_theme"); return t === "light" || t === "dark" ? t : "auto"; }
export function setTheme(t) {
  const root = document.documentElement;
  if (t === "light" || t === "dark") { root.setAttribute("data-theme", t); set("vh_theme", t); }
  else { root.removeAttribute("data-theme"); set("vh_theme", "auto"); }
}
export function scale() { const s = parseFloat(get("vh_fs")); return STEPS.includes(s) ? s : 1; }
export function bump(dir) {
  const i = Math.max(0, Math.min(STEPS.length - 1, STEPS.indexOf(scale()) + dir));
  document.documentElement.style.setProperty("--fs", String(STEPS[i]));
  set("vh_fs", String(STEPS[i]));
  return STEPS[i];
}
export function voicePref(tag) { return get("vh_voice_" + tag); }
export function setVoicePref(tag, name) { set("vh_voice_" + tag, name); }

/* Hands-free conversation and the online voice: on unless the patient turned them off. */
export function flag(name, fallback = true) { const v = get("vh_" + name); return v === null ? fallback : v === "1"; }
export function setFlag(name, on) { set("vh_" + name, on ? "1" : "0"); }
