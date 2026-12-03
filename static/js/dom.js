/* Tiny DOM helpers.  Text is always set with textContent / text nodes: nothing from the server is ever parsed as HTML. */
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k === "class") node.className = v;
    else if (k === "dataset") Object.assign(node.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) if (c != null && c !== false) node.append(c.nodeType ? c : document.createTextNode(String(c)));
  return node;
}

export function icon(name, cls = "") {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "ic " + cls); svg.setAttribute("aria-hidden", "true"); svg.setAttribute("focusable", "false");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

let toastTimer = null;
export function toast(message, { error = false, ms = 6000 } = {}) {
  const box = document.getElementById("toasts"); if (!box) return;
  box.replaceChildren();
  const closeLabel = document.documentElement.dataset.closeLabel || "×";
  const node = el("div", { class: "toast" + (error ? " toast--error" : "") }, el("span", {}, message),
    el("button", { type: "button", "aria-label": closeLabel, onclick: () => node.remove() }, "×"));
  box.append(node);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.remove(), ms);
}

export function confirmDialog(title, yesLabel, noLabel) {
  const dlg = document.getElementById("ask-dlg");
  return new Promise((resolve) => {
    dlg.querySelector("#ask-h").textContent = title;
    const yes = dlg.querySelector("#ask-yes"), no = dlg.querySelector("#ask-no");
    yes.textContent = yesLabel;
    no.textContent = noLabel;
    let answer = false;
    const onYes = (e) => { e.preventDefault(); answer = true; dlg.close(); };
    const onNo = () => { answer = false; dlg.close(); };
    const onClose = () => { yes.removeEventListener("click", onYes); no.removeEventListener("click", onNo); resolve(answer); };   // Esc closes with answer=false
    yes.addEventListener("click", onYes);
    no.addEventListener("click", onNo);
    dlg.addEventListener("close", onClose, { once: true });
    dlg.showModal();
    no.focus();                                                                        // the safe choice has focus
  });
}
