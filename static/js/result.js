/* Renders the assessment sheet and the emergency banner from the server's localised payload. */
import { el, icon } from "./dom.js";
import { t } from "./i18n.js";

const LEVEL_ICON = { Low: "ok", Medium: "alert", High: "siren", "Insufficient Information": "info" };
const FLAG_ICON = { high: "alert", critical_high: "siren", low: "alert", critical_low: "siren", normal: "ok", unknown: "info" };

function list(items, cls) { return el("ul", { class: cls }, items.map((x) => el("li", {}, x))); }
function section(title, body) { return el("section", {}, el("h3", {}, title), body); }

export function flagBadge(flag, label) {
  return el("span", { class: `flagbadge flag--${flag}` }, icon(FLAG_ICON[flag] || "info"), label || "");
}

export function renderEmergency(em) {
  const btns = el("div", { class: "emergency__btns" },
    el("a", { class: "btn btn--call", href: em.call.tel }, icon("phone"), em.call.label));
  for (const key of ["ambulance", "helpline"]) if (em[key]) btns.append(el("a", { class: "btn", href: em[key].tel }, icon("phone"), em[key].label));
  btns.append(el("a", { class: "btn", href: em.hospital.url, target: "_blank", rel: "noopener noreferrer" }, icon("pin"), em.hospital.label));
  return el("section", { class: "emergency", role: "alert", "aria-labelledby": "em-h" },
    el("div", { class: "emergency__head" }, icon("siren"), el("h2", { id: "em-h" }, em.title)),
    el("p", {}, em.body), btns);
}

export function renderResult(r, { onSpeak, onPrint } = {}) {
  const levelKey = r.level.toLowerCase().split(" ")[0];
  const sheet = el("article", { class: `sheet lvl--${levelKey}`, tabindex: "-1", "aria-labelledby": "res-h" });
  sheet.append(el("div", { class: "sheet__band" }, icon(LEVEL_ICON[r.level] || "info"),
    el("div", {}, el("div", { class: "sheet__title", id: "res-h" }, t("result_title")), el("div", { class: "sheet__level" }, r.level_label))));
  const body = el("div", { class: "sheet__body" });
  body.append(el("p", { class: "headline" }, r.headline));
  if (r.summary) body.append(el("p", {}, r.summary));
  if (r.explanation) body.append(section(r.explanation.title, el("p", {}, r.explanation.text)));
  if (r.red_flags?.length) body.append(section(r.red_flags_title || t("red_flags_title"),
    el("ul", { class: "flags" }, r.red_flags.map((f) => el("li", {}, icon("alert"), f.label)))));
  if (r.why?.length) body.append(section(t("why_title"), list(r.why)));
  if (r.next_steps?.length) {
    const ul = el("ul", { class: "steps" });
    r.next_steps.forEach((s, i) => ul.append(el("li", {}, el("label", {}, el("input", { type: "checkbox", id: `step-${i}` }), el("span", {}, s)))));
    body.append(section(t("next_steps_title"), ul));
  }
  if (r.home_care?.length) body.append(section(r.home_care_title, list(r.home_care)));
  if (r.warning_signs?.length) body.append(section(t("watch_title"), list(r.warning_signs)));
  if (r.see_doctor?.length) body.append(list(r.see_doctor));
  if (r.findings?.length) {
    const tbl = el("table", { class: "tbl" }, el("tbody", {}, r.findings.map((f) =>
      el("tr", {}, el("th", { scope: "row" }, f.name), el("td", {}, f.value), el("td", {}, f.flag !== "unknown" ? flagBadge(f.flag, f.flag_label) : "")))));
    body.append(section(t("findings_title"), tbl));
  }
  if (r.would_change?.length) body.append(section(r.would_change_intro, list(r.would_change)));
  body.append(el("p", { class: "sheet__confidence" }, r.confidence_label));
  if (r.notes?.length) r.notes.forEach((n) => body.append(el("p", { class: "sheet__confidence" }, n)));
  const foot = el("div", { class: "sheet__foot" });
  const actions = el("div", { class: "sheet__actions" });
  if (onSpeak) actions.append(el("button", { type: "button", class: "btn", onclick: () => onSpeak(r.speak) }, icon("speaker"), t("speak")));
  if (onPrint) actions.append(el("a", { class: "btn", href: onPrint, target: "_blank", rel: "noopener" }, icon("print"), t("print_summary")));
  foot.append(actions);
  if (r.sources?.length) foot.append(el("div", { class: "sources" }, el("strong", {}, t("sources_title") + ": "),
    r.sources.map((s, i) => [i ? "; " : "", s.url ? el("a", { href: s.url, target: "_blank", rel: "noopener noreferrer" }, `${s.title} (${s.publisher || ""})`) : s.title])));
  foot.append(el("p", {}, el("strong", {}, r.no_diagnosis + " "), r.disclaimer));
  body.append(foot);
  sheet.append(body);
  return sheet;
}
