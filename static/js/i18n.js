/* UI strings: bundles come from /api/i18n/<code>; elements are tagged with data-i18n / data-i18n-attr. */
import { get } from "./api.js";

const cache = new Map();
const state = { lang: document.documentElement.dataset.lang || "en", bundle: {}, meta: {}, params: {}, disclaimer: "" };

export const current = () => state.lang;
export const meta = () => state.meta;
export const disclaimer = () => state.disclaimer;

export function setParams(p) { Object.assign(state.params, p); }

export function t(key, params = {}) {
  const raw = state.bundle[key] ?? key;
  const all = { ...state.params, ...params };
  return raw.replace(/\{(\w+)\}/g, (m, k) => (k in all ? String(all[k]) : m));
}

export async function load(code) {
  if (!cache.has(code)) cache.set(code, await get(`/api/i18n/${code}`));
  const b = cache.get(code);
  state.lang = code; state.bundle = b.ui; state.meta = b.meta; state.disclaimer = b.disclaimer_short;
  document.documentElement.lang = b.meta.html_lang;
  document.documentElement.dataset.lang = code;
  return b;
}

export function seed(code, bundle, metaObj, disclaimerShort) {          // bootstrap already carried the bundle
  cache.set(code, { lang: code, ui: bundle, meta: metaObj, disclaimer_short: disclaimerShort });
  state.lang = code; state.bundle = bundle; state.meta = metaObj; state.disclaimer = disclaimerShort;
}

export function apply(root = document) {
  root.querySelectorAll("[data-i18n]").forEach((el) => { el.textContent = t(el.dataset.i18n); });
  root.querySelectorAll("[data-i18n-attr]").forEach((el) => {
    el.dataset.i18nAttr.split(";").forEach((pair) => {
      const [attr, key] = pair.split(":");
      if (attr && key) el.setAttribute(attr, t(key));
    });
  });
}

/** Pick the UI language from the browser's preferences (cosmetic only: the conversation language is detected). */
export function browserLanguage(supported) {
  for (const tag of navigator.languages || [navigator.language || "en"]) {
    const base = String(tag).toLowerCase().split("-")[0];
    if (supported.includes(base)) return base;
  }
  return "en";
}
