/* Spoken replies.  Order of preference:
 *   1. a voice installed in the browser for the language (private, free, works offline);
 *   2. the server voice (/api/tts) -- for devices with no Tamil/Telugu/Hindi/Kannada/Malayalam voice, if the operator enabled it
 *      and the patient did not switch "online voice" off;
 *   3. nothing: callers show the text (that is the only thing a patient with no voice at all ever loses).
 * Never throws.  speak() resolves when the speech has finished, so hands-free mode can open the microphone straight afterwards. */
import { voicePref, flag } from "./prefs.js";
import * as api from "./api.js";

export const supported = typeof window !== "undefined" && "speechSynthesis" in window && "SpeechSynthesisUtterance" in window;
let voices = [];
let serverEnabled = false;                 // /api/bootstrap says the server has an engine
let serverDownUntil = 0;                   // a failed request pauses the server voice for a minute instead of failing every sentence
let token = 0;                             // bumped by every speak()/stop(): an older speech notices and gives up
let audioEl = null;
let current = null;                        // the utterance being spoken (keeps a reference: some browsers drop `onend` otherwise)

export function configure({ server }) { serverEnabled = Boolean(server); }
export const serverUsable = () => serverEnabled && Date.now() >= serverDownUntil && flag("online_voice", true);

function refresh() { voices = supported ? window.speechSynthesis.getVoices() : []; return voices; }

export function ready() {
  if (!supported) return Promise.resolve([]);
  if (refresh().length) return Promise.resolve(voices);
  return new Promise((resolve) => {
    const done = () => resolve(refresh());
    window.speechSynthesis.addEventListener("voiceschanged", done, { once: true });
    setTimeout(done, 1500);                          // some browsers never fire the event
  });
}

function score(v, tag) {
  const lang = (v.lang || "").replace("_", "-").toLowerCase();
  const want = tag.toLowerCase();
  const primary = want.split("-")[0];
  let s = 0;
  if (lang === want) s += 100;
  else if (lang.split("-")[0] === primary) s += 50;
  else return -1;
  if (/natural|neural|online|google|enhanced|premium/i.test(v.name)) s += 10;
  if (v.default) s += 3;
  if (v.localService) s += 1;
  return s;
}

/** Voices that can speak ``tag`` (e.g. ``ta-IN``), best first. */
export function voicesFor(tag) {
  return refresh().map((v) => [score(v, tag), v]).filter(([s]) => s >= 0).sort((a, b) => b[0] - a[0]).map(([, v]) => v);
}

export function bestVoice(tag) {
  const list = voicesFor(tag);
  const saved = voicePref(tag);
  return list.find((v) => v.name === saved) || list[0] || null;
}

/** "server" | "browser" | null -- prefer one server voice across Chrome and Edge.
 * This avoids relying on each browser/Windows installation having the same Indian-language voices. */
export function route(tag) {
  const pref = voicePref(tag);
  if (pref === "__server__" && serverUsable()) return "server";
  if (pref && pref !== "__server__" && voicesFor(tag).some((v) => v.name === pref)) return "browser";
  if (serverUsable()) return "server";
  return bestVoice(tag) ? "browser" : null;
}
export const canSpeak = (tag) => route(tag) !== null;

/** Sentences of at most ``max`` characters: long utterances are cut off by some browser voices, and shorter requests start sooner. */
export function chunks(text, max = 220) {
  const out = [];
  for (const piece of String(text || "").replace(/\s+/g, " ").trim().match(/[^.!?।॥]+[.!?।॥]*\s*/gu) || []) {
    const part = piece.trim();
    if (!/[\p{L}\p{N}]/u.test(part)) continue;                  // "..." or "-" alone: nothing to say
    let rest = part;
    while (rest.length > max) {
      let cut = rest.lastIndexOf(",", max); if (cut < max * 0.4) cut = rest.lastIndexOf(" ", max); if (cut < max * 0.4) cut = max;
      out.push(rest.slice(0, cut + 1).trim()); rest = rest.slice(cut + 1).trim();
    }
    if (rest) out.push(rest);
  }
  return out;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function speakBrowser(parts, tag, mine) {
  const voice = bestVoice(tag);
  return new Promise((resolve) => {
    let i = 0;
    const next = () => {
      if (mine !== token) return resolve("cancelled");
      if (i >= parts.length) return resolve("spoken");
      const text = parts[i++];
      const u = new SpeechSynthesisUtterance(text);
      u.voice = voice; u.lang = voice.lang || tag; u.rate = 0.95;
      let settled = false;
      const done = () => { if (settled) return; settled = true; clearTimeout(watchdog); current = null; next(); };
      const watchdog = setTimeout(done, 3000 + text.length * 120);        // `onend` never fires in some browsers: never leave the conversation hanging
      u.onend = u.onerror = done;
      current = u;
      window.speechSynthesis.speak(u);
    };
    next();
  });
}

async function fetchClip(text, lang) {
  return URL.createObjectURL(await api.postBlob("/api/tts", { text, lang }));
}

async function speakServer(parts, lang, mine) {
  audioEl ||= new Audio();
  const clips = [];
  const load = (i) => (clips[i] ||= fetchClip(parts[i], lang));
  load(0);
  for (let i = 0; i < parts.length; i++) {
    let url;
    try { url = await clips[i]; } catch { serverDownUntil = Date.now() + 60000; return i ? "spoken" : "error"; }
    if (i + 1 < parts.length) load(i + 1).catch(() => {});                // fetch the next sentence while this one plays
    if (mine !== token) { URL.revokeObjectURL(url); return "cancelled"; }
    const result = await new Promise((resolve) => {
      const a = audioEl;
      const finish = (r) => { a.onended = a.onerror = null; clearTimeout(guard); resolve(r); };
      const guard = setTimeout(() => finish("spoken"), 30000);
      a.onended = () => finish("spoken");
      a.onerror = () => finish("error");
      a.src = url;
      a.play().catch((e) => finish(e && e.name === "NotAllowedError" ? "blocked" : "error"));
    });
    URL.revokeObjectURL(url);
    if (result !== "spoken" || mine !== token) return mine !== token ? "cancelled" : result;
  }
  return "spoken";
}

/** Speak ``text``.  Resolves to "spoken" | "cancelled" | "blocked" (autoplay refused) | "error" | "none" (no voice available). */
export async function speak(text, { tag, lang }) {
  const parts = chunks(text);
  if (!parts.length) return "none";
  const way = route(tag);
  if (!way) return "none";
  const wasSpeaking = supported && window.speechSynthesis.speaking;
  stop();
  const mine = token;
  if (wasSpeaking) await sleep(60);                    // Chrome drops a speak() issued in the same tick as cancel()
  if (mine !== token) return "cancelled";
  if (way === "browser") return speakBrowser(parts, tag, mine);
  const serverResult = await speakServer(parts, lang, mine);
  // If the online service is temporarily unavailable, use a matching installed browser voice.
  if (serverResult === "error" && mine === token && bestVoice(tag)) return speakBrowser(parts, tag, mine);
  return serverResult;
}

export function stop() {
  token++;
  if (supported) { try { window.speechSynthesis.cancel(); } catch { /* ignore */ } }
  if (audioEl) { try { audioEl.pause(); audioEl.removeAttribute("src"); audioEl.load(); } catch { /* ignore */ } }
  current = null;
}

export const speaking = () => (supported && window.speechSynthesis.speaking) || Boolean(audioEl && !audioEl.paused && audioEl.currentTime > 0);

/** Call from a tap/click: iOS and Safari only allow sound that follows a gesture, and the later (automatic) speech inherits it. */
export function unlock() {
  try {
    audioEl ||= new Audio();
    const wav = new Uint8Array([82,73,70,70,36,0,0,0,87,65,86,69,102,109,116,32,16,0,0,0,1,0,1,0,64,31,0,0,128,62,0,0,2,0,16,0,100,97,116,97,0,0,0,0]);
    audioEl.src = URL.createObjectURL(new Blob([wav], { type: "audio/wav" }));
    audioEl.play().catch(() => {});
    if (supported && !window.speechSynthesis.speaking) window.speechSynthesis.speak(Object.assign(new SpeechSynthesisUtterance(""), { volume: 0 }));
  } catch { /* unlock is best effort */ }
}
