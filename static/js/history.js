/* History page: list saved consultations, open the printable summary, delete one or everything. */
import * as api from "./api.js";
import * as I from "./i18n.js";
import { $, el, icon, toast, confirmDialog } from "./dom.js";

const LEVEL_ICON = { Low: "ok", Medium: "alert", High: "siren" };

function fmtDate(ts) {
  try { return new Intl.DateTimeFormat(document.documentElement.lang, { dateStyle: "medium", timeStyle: "short" }).format(new Date(ts * 1000)); }
  catch { return new Date(ts * 1000).toLocaleString(); }
}

async function load() {
  const { sessions } = await api.get(`/api/history?lang=${I.current()}`);
  const ul = $("#hist"); ul.replaceChildren();
  $("#hist-empty").hidden = sessions.length > 0;
  $("#delete-all").hidden = sessions.length === 0;
  sessions.forEach((s) => {
    const meta = el("div", { class: "hist__meta" }, el("span", { class: "hist__date" }, fmtDate(s.updated_at)));
    if (s.level) meta.append(el("span", { class: `lvlbadge lvl--${s.level.toLowerCase().split(" ")[0]}` }, icon(LEVEL_ICON[s.level] || "info"), s.level_label));
    const acts = el("div", { class: "hist__acts" },
      s.level ? el("a", { class: "btn btn--small", href: `/summary/${s.id}` }, I.t("view")) : "",
      el("button", { type: "button", class: "btn btn--small btn--danger", "aria-label": `${I.t("delete")} ${fmtDate(s.updated_at)}`, onclick: () => remove(s.id) }, icon("trash"), I.t("delete")));
    ul.append(el("li", {}, meta, acts, s.symptoms.length ? el("div", { class: "hist__sym" }, s.symptoms.join(", ")) : ""));
  });
}

async function remove(id) {
  if (!(await confirmDialog(I.t("delete_confirm"), I.t("delete"), I.t("cancel")))) return;
  try { await api.del(`/api/session/${id}`); toast(I.t("deleted")); await load(); } catch (e) { toast(e.message, { error: true }); }
}

window.addEventListener("vh:login-required", () => { location.href = "/app"; });

async function main() {
  const boot = await api.refreshCsrf();
  if (boot.auth.required && !boot.auth.user) { location.href = "/app"; return; }              // sign in first
  const code = I.browserLanguage(Object.keys(boot.languages));
  if (code === boot.lang) I.seed(code, boot.ui, boot.meta, boot.disclaimer_short); else await I.load(code);
  document.documentElement.dataset.closeLabel = I.t("close");
  I.apply();
  $("#disclaimer-text").textContent = I.disclaimer();
  $("#delete-all").addEventListener("click", async () => {
    if (!(await confirmDialog(I.t(boot.auth.user ? "delete_account_confirm" : "delete_all_confirm"), I.t("delete"), I.t("cancel")))) return;
    try {
      const r = await api.del("/api/me/data"); api.setCsrf(r.csrf); toast(I.t("deleted"));
      if (boot.auth.user) { setTimeout(() => { location.href = "/app"; }, 700); return; }                // the account is gone: back to sign-in
      await load();
    } catch (e) { toast(e.message, { error: true }); }
  });
  await load();
}
main().catch((e) => toast(e.message || "error", { error: true }));
