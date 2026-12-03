/* Fetch wrapper: CSRF header, JSON, one automatic token refresh, typed errors, XHR upload with progress. */
let csrf = null;

export class ApiError extends Error {
  constructor(code, status, message) { super(message || code); this.code = code; this.status = status; }
}

export function setCsrf(token) { csrf = token; }

async function request(method, url, body, retried = false) {
  const headers = { Accept: "application/json" };
  if (csrf) headers["X-CSRF-Token"] = csrf;
  let payload;
  if (body instanceof FormData) payload = body;
  else if (body !== undefined) { headers["Content-Type"] = "application/json"; payload = JSON.stringify(body); }
  let res;
  try { res = await fetch(url, { method, headers, body: payload, credentials: "same-origin" }); }
  catch { throw new ApiError("network", 0); }
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 403 && data?.error?.code === "csrf" && !retried) {
      await refreshCsrf();
      return request(method, url, body, true);
    }
    if (res.status === 401 && data?.error?.code === "login_required") window.dispatchEvent(new Event("vh:login-required"));
    throw new ApiError(data?.error?.code || "error", res.status, data?.error?.message);
  }
  return data;
}

export async function refreshCsrf(lang) {
  const q = lang ? `?lang=${encodeURIComponent(lang)}` : "";
  const data = await request("GET", "/api/bootstrap" + q, undefined, true);
  csrf = data.csrf;
  return data;
}

/** POST JSON, expect a binary answer (audio).  Same CSRF and sign-in handling as ``request``. */
export async function postBlob(url, body) {
  let res;
  try { res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf || "" }, body: JSON.stringify(body), credentials: "same-origin" }); }
  catch { throw new ApiError("network", 0); }
  if (!res.ok) {
    const data = await res.json().catch(() => null);
    if (res.status === 403 && data?.error?.code === "csrf") { await refreshCsrf(); return postBlob(url, body); }
    if (res.status === 401 && data?.error?.code === "login_required") window.dispatchEvent(new Event("vh:login-required"));
    throw new ApiError(data?.error?.code || "error", res.status, data?.error?.message);
  }
  return res.blob();
}

export const get = (url) => request("GET", url);
export const post = (url, body = {}) => request("POST", url, body);
export const patch = (url, body = {}) => request("PATCH", url, body);
export const del = (url) => request("DELETE", url);

/** Upload one file with progress events (fetch cannot report upload progress). */
export function upload(url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.setRequestHeader("Accept", "application/json");
    if (csrf) xhr.setRequestHeader("X-CSRF-Token", csrf);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress?.(e.loaded / e.total); };
    xhr.onerror = () => reject(new ApiError("network", 0));
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch { /* not json */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new ApiError(data?.error?.code || "error", xhr.status, data?.error?.message));
    };
    const form = new FormData();
    form.append("file", file, file.name);
    xhr.send(form);
  });
}
