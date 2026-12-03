/* Document panel: drag-drop upload with progress, polling, and patient review of extracted findings. */
import { upload, get, patch, del, ApiError } from "./api.js";
import { el, icon, toast, $ } from "./dom.js";
import { t } from "./i18n.js";
import { flagBadge } from "./result.js";

const ACCEPT = /\.(pdf|docx?)$/i;
const MAX_FILES = 10;

export class DocsPanel {
  constructor({ list, drop, fileInput, getSession, onResult, onBusy }) {
    this.list = list; this.drop = drop; this.getSession = getSession; this.onResult = onResult; this.onBusy = onBusy;
    this.items = new Map();             // id or temp key -> {node, doc}
    $("#file-btn").addEventListener("click", () => fileInput.click());
    $("#attach-btn").addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => { this.add([...fileInput.files]); fileInput.value = ""; });
    ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("is-over"); }));
    ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("is-over"); }));
    drop.addEventListener("drop", (e) => this.add([...(e.dataTransfer?.files || [])]));
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("drop", (e) => e.preventDefault());
  }

  reset() { this.items.clear(); this.list.replaceChildren(); }

  async restore(docs) { this.reset(); docs.forEach((d) => this.render(d)); docs.filter((d) => d.status === "extracting").forEach((d) => this.poll(d.id)); }

  async add(files) {
    const sid = this.getSession();
    if (!sid) return;
    for (const file of files.slice(0, MAX_FILES)) {
      if (!ACCEPT.test(file.name)) { toast(t("error_file_type"), { error: true }); continue; }
      const key = "tmp-" + Math.random().toString(36).slice(2);
      const node = this.placeholder(file);
      this.list.prepend(node);
      try {
        const res = await upload(`/api/session/${sid}/documents`, file, (p) => this.progress(node, p));
        node.remove();
        this.render(res.document);
        if (res.document.status === "extracting") this.poll(res.document.id);
        else this.afterReady(res.document);
      } catch (e) {
        node.querySelector(".docitem__status").textContent = e instanceof ApiError ? e.message : t("error_network");
        node.querySelector(".docitem__status").classList.add("is-failed");
        node.querySelector(".bar")?.remove();
        node.querySelector(".docitem__actions").replaceChildren(this.removeBtn(() => node.remove()));
      }
    }
  }

  placeholder(file) {
    const thumb = el("div", { class: "thumb" });
    if (file.type.startsWith("image/")) {
      const img = el("img", { alt: "" }); img.src = URL.createObjectURL(file); img.onload = () => URL.revokeObjectURL(img.src); thumb.append(img);
    } else thumb.append(icon("file"));
    return el("li", { class: "docitem" },
      el("div", { class: "docitem__head" }, thumb,
        el("div", {}, el("div", { class: "docitem__name" }, file.name), el("div", { class: "docitem__status", role: "status" }, t("upload_uploading")),
          el("div", { class: "bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": "0", "aria-label": t("upload_uploading") }, el("i"))),
        el("div", { class: "docitem__actions" })));
  }

  progress(node, p) {
    const bar = node.querySelector(".bar");
    bar.querySelector("i").style.width = `${Math.round(p * 100)}%`;
    bar.setAttribute("aria-valuenow", String(Math.round(p * 100)));
    if (p >= 1) { node.querySelector(".docitem__status").textContent = t("upload_extracting"); bar.classList.add("is-indeterminate"); }
  }

  removeBtn(fn) { return el("button", { type: "button", class: "btn btn--quiet btn--small", onclick: fn, "aria-label": t("upload_remove") }, icon("trash"), t("upload_remove")); }

  render(doc) {
    const prev = this.items.get(doc.id);
    const node = el("li", { class: "docitem", dataset: { id: doc.id } });
    const status = el("div", { class: "docitem__status" });
    const bar = el("div", { class: "bar is-indeterminate", role: "progressbar", "aria-label": t("upload_extracting") }, el("i"));
    const head = el("div", { class: "docitem__head" }, el("div", { class: "thumb" }, icon("file")),
      el("div", {}, el("div", { class: "docitem__name", title: doc.filename }, doc.filename), status), el("div", { class: "docitem__actions" }, this.removeBtn(() => this.remove(doc.id))));
    node.append(head);
    if (doc.status === "extracting") { status.textContent = t("upload_extracting"); head.children[1].append(bar); }
    else if (doc.status === "failed") { status.textContent = doc.error?.message || t("upload_failed"); status.classList.add("is-failed"); }
    else {
      status.textContent = t("upload_done"); status.classList.add("is-done");
      doc.warnings.forEach((w) => node.append(el("p", { class: "warn" }, w.message)));
      node.append(this.findings(doc));
    }
    if (prev) prev.node.replaceWith(node); else this.list.append(node);
    this.items.set(doc.id, { node, doc });
    return node;
  }

  findings(doc) {
    const wrap = el("div", { class: "findings" });
    const rows = doc.findings.filter((f) => !f.removed);
    if (!rows.length) { wrap.append(el("p", { class: "findings__help" }, t("findings_none"))); return wrap; }
    wrap.append(el("h3", {}, t("findings_title")), el("p", { class: "findings__help" }, t("findings_review")));
    const order = (f) => (["critical_high", "critical_low", "high", "low"].includes(f.flag) ? 0 : f.kind === "lab" || f.kind === "vital" ? 1 : 2);
    const boxes = [];
    rows.slice().sort((a, b) => order(a) - order(b)).forEach((f) => {
      const id = `f-${f.uid}`;
      const cb = el("input", { type: "checkbox", id, "aria-label": `${t("use_finding")}: ${f.name}` });
      cb.checked = f.confirmed || (f.confidence >= 0.7 && f.flag !== "unknown" && !f.implausible);
      cb.dataset.uid = f.uid;
      boxes.push(cb);
      const value = [f.value, f.unit].filter((x) => x !== null && x !== undefined && x !== "").join(" ");
      const main = el("div", { class: "frow__main" }, el("div", { class: "frow__name" }, f.name),
        el("div", { class: "frow__val" }, value, f.flag && f.flag !== "unknown" ? flagBadge(f.flag, f.flag_label) : "",
          f.confidence < 0.5 || f.unit_assumed || f.implausible ? el("span", { class: "frow__check" }, t("edit") + "?") : ""));
      const row = el("div", { class: "frow" }, cb, main,
        el("button", { type: "button", class: "btn btn--quiet btn--small", "aria-label": `${t("edit")}: ${f.name}`, onclick: () => this.edit(doc, f, row, main) }, icon("edit")));
      wrap.append(row);
    });
    const actions = el("div", { class: "findings__actions" },
      el("button", { type: "button", class: "btn btn--primary", onclick: () => this.apply(doc, boxes) }, t("findings_use")));
    wrap.append(actions);
    return wrap;
  }

  edit(doc, f, row, main) {
    const input = el("input", { type: "text", value: f.value ?? "", "aria-label": `${t("value_label")}: ${f.name}`, inputmode: "decimal" });
    const save = el("button", { type: "button", class: "btn btn--primary btn--small" }, t("save"));
    const cancel = el("button", { type: "button", class: "btn btn--small" }, t("cancel"));
    const holder = el("div", { class: "frow__val" }, input, save, cancel);
    const old = main.children[1]; old.replaceWith(holder); input.focus();
    cancel.addEventListener("click", () => { holder.replaceWith(old); });
    save.addEventListener("click", async () => {
      await this.send(doc.id, [{ uid: f.uid, action: "edit", value: input.value }]);
    });
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") save.click(); if (e.key === "Escape") cancel.click(); });
  }

  async apply(doc, boxes) {
    const edits = boxes.map((b) => ({ uid: b.dataset.uid, action: b.checked ? "confirm" : "unconfirm" }));
    await this.send(doc.id, edits, true);
  }

  async send(docId, edits, announce = false) {
    this.onBusy?.(true);
    try {
      const res = await patch(`/api/session/${this.getSession()}/documents/${docId}/findings`, { edits });
      this.render(res.document);
      if (announce) toast(t("findings_used"));
      if (res.result) this.onResult?.(res.reply);
    } catch (e) { toast(e.message || t("error_generic"), { error: true }); } finally { this.onBusy?.(false); }
  }

  async remove(id) {
    const entry = this.items.get(id);
    try {
      const res = await del(`/api/session/${this.getSession()}/documents/${id}`);
      entry?.node.remove(); this.items.delete(id);
      toast(t("deleted"));
      if (res.reply) this.onResult?.(res.reply);
    } catch (e) { toast(e.message || t("error_generic"), { error: true }); }
  }

  afterReady(doc) { if (doc.status === "failed") toast(t("error_file_failed", { file: doc.filename }), { error: true }); }

  async poll(id, tries = 0) {
    if (tries > 90) return;
    await new Promise((r) => setTimeout(r, tries < 5 ? 600 : 1500));
    try {
      const { documents } = await get(`/api/session/${this.getSession()}/documents`);
      const doc = documents.find((d) => d.id === id);
      if (!doc) return;
      if (doc.status === "extracting") return this.poll(id, tries + 1);
      this.render(doc); this.afterReady(doc);
    } catch { /* transient: try again */ this.poll(id, tries + 1); }
  }
}
