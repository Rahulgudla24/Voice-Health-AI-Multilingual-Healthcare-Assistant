/* Sign in / create account dialog.  Shown before consent when the server requires an account (REQUIRE_LOGIN).
 * Credentials go only to /api/auth/*; the server keeps them in the database (encrypted e-mail, hashed password). */
import * as api from "./api.js";
import * as I from "./i18n.js";
import { $, el } from "./dom.js";

const EMAIL_OK = /^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s.]{2,63}$/;

/** Resolve with the signed-in user ({name, email}) or null when guests are allowed and the dialog is not needed. */
export function ensureSignedIn(boot, { onLanguage } = {}) {
  if (boot.auth.user) return Promise.resolve(boot.auth.user);
  if (!boot.auth.required) return Promise.resolve(null);
  const dlg = $("#auth-dlg"), form = $("#auth-form");
  let mode = "signin";

  const err = (text) => { const p = $("#auth-err"); p.hidden = !text; p.textContent = text || ""; };
  const invalid = (input, on) => input && (on ? input.setAttribute("aria-invalid", "true") : input.removeAttribute("aria-invalid"));

  function render() {
    const reg = mode === "register";
    $("#auth-h").textContent = I.t(reg ? "auth_title_register" : "auth_title_signin");
    $("#auth-submit").textContent = I.t(reg ? "auth_register" : "auth_signin");
    $("#auth-switch").textContent = I.t(reg ? "auth_to_signin" : "auth_to_register");
    $("#auth-name-row").hidden = !reg;
    $("#auth-hint").hidden = !reg;
    $("#auth-pw").autocomplete = reg ? "new-password" : "current-password";
    $("#auth-guest").hidden = boot.auth.required;
    $("#auth-toggle-text").textContent = I.t($("#auth-toggle").checked ? "auth_hide" : "auth_show");
    $("#auth-sos-text").textContent = I.t("auth_emergency", { number: boot.emergency_default });
    $("#auth-sos").setAttribute("href", `tel:${boot.emergency_default}`);
    $("#auth-lang").value = I.current();
    err("");
  }

  const sel = $("#auth-lang");
  if (!sel.options.length) {
    Object.entries(boot.languages).forEach(([code, info]) => sel.append(el("option", { value: code, lang: info.html_lang || code }, info.native || info.name || code)));
  }
  sel.onchange = async () => { await I.load(sel.value); onLanguage?.(); I.apply(); render(); };

  $("#auth-switch").onclick = () => { mode = mode === "signin" ? "register" : "signin"; render(); $(mode === "register" ? "#auth-name" : "#auth-email").focus(); };
  $("#auth-toggle").onchange = (e) => {
    $("#auth-pw").type = e.target.checked ? "text" : "password";
    $("#auth-toggle-text").textContent = I.t(e.target.checked ? "auth_hide" : "auth_show");
  };

  return new Promise((resolve) => {
    dlg.addEventListener("cancel", (e) => e.preventDefault());               // cannot be dismissed with Escape
    $("#auth-guest").onclick = () => { dlg.close(); resolve(null); };
    form.onsubmit = async (e) => {
      e.preventDefault();
      const name = $("#auth-name").value.trim(), email = $("#auth-email").value.trim(), password = $("#auth-pw").value;
      [$("#auth-name"), $("#auth-email"), $("#auth-pw")].forEach((i) => invalid(i, false));
      const reg = mode === "register";
      if (reg && !name) { invalid($("#auth-name"), true); err(I.t("error_name_required")); $("#auth-name").focus(); return; }
      if (!EMAIL_OK.test(email)) { invalid($("#auth-email"), true); err(I.t("error_invalid_email")); $("#auth-email").focus(); return; }
      if (reg ? password.length < 8 : !password) { invalid($("#auth-pw"), true); err(I.t(reg ? "error_weak_password" : "error_invalid_credentials")); $("#auth-pw").focus(); return; }
      const submit = $("#auth-submit");
      submit.disabled = true; err("");
      try {
        const res = await api.post(`/api/auth/${reg ? "register" : "login"}?lang=${encodeURIComponent(I.current())}`, reg ? { name, email, password } : { email, password });
        api.setCsrf(res.csrf);
        $("#auth-pw").value = "";
        boot.auth.user = res.user;
        dlg.close();
        resolve(res.user);
      } catch (e2) {
        err(e2.code === "network" ? I.t("error_network") : e2.message || I.t("error_generic"));
        if (e2.code === "email_taken" || e2.code === "invalid_email") invalid($("#auth-email"), true);
        if (e2.code === "invalid_credentials" || e2.code === "weak_password") invalid($("#auth-pw"), true);
      } finally { submit.disabled = false; }
    };
    render();
    dlg.showModal();
    $("#auth-email").focus();
  });
}

export async function signOut() {
  const res = await api.post("/api/auth/logout", {});
  api.setCsrf(res.csrf);
}
