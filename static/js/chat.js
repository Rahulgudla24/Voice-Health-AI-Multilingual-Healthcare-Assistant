/* Chat controller: consent -> session -> text / voice / quick replies -> result, documents, language, preferences. */
import * as api from "./api.js";
import * as I from "./i18n.js";
import * as tts from "./tts.js";
import * as prefs from "./prefs.js";
import { Recorder, supported as micSupported } from "./recorder.js";
import { DocsPanel } from "./docs.js";
import { ensureSignedIn, signOut } from "./auth.js";
import * as stt from "./stt.js";
import { renderResult, renderEmergency } from "./result.js";
import { $, $$, el, icon, toast, confirmDialog } from "./dom.js";

const header = $(".top");
const syncTop = () => document.documentElement.style.setProperty("--top-h", header.offsetHeight + "px");
new ResizeObserver(syncTop).observe(header); syncTop();

const S = { serverVoiceDown: false, sttNoted: false, sid: null, boot: null, uiLang: "en", convoLang: "en", via: "text", busy: false, recorder: null, coords: null, spokeNotice: false, question: null,
  hands: false, misses: 0, resumeTimer: null, quiet: false, langAsked: false, locked: false };
const log = $("#log"), msg = $("#msg"), chips = $("#chips"), mic = $("#mic"), micWrap = $(".micwrap"), statusEl = $("#status");

/* ------------------------------------------------------------------ helpers */
const say = (text) => { statusEl.textContent = ""; setTimeout(() => { statusEl.textContent = text; }, 30); };
const ttsTag = () => I.meta().tts || "en-IN";
/** Voice tag of the language being spoken *now*.  Read from the bootstrap list, not from the UI bundle, which is still loading right after an automatic language switch. */
const spokenTag = () => S.boot?.languages?.[S.convoLang]?.tts || ttsTag();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** Speak ``text`` in the conversation language; a note explains when the browser blocks sound. */
async function speakAloud(text) {
  const r = await tts.speak(text, { tag: spokenTag(), lang: S.convoLang });
  if (r === "blocked" && !S.tapNoted) { S.tapNoted = true; addNote(I.t("tts_tap")); }
  return r;
}
const scrollEnd = () => { const last = log.lastElementChild; last?.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" }); };

function setBusy(on) {
  S.busy = on;
  $("#composer").setAttribute("aria-busy", String(on));
  $("#send").disabled = on; $("#assess-btn").disabled = on;
  $$("button", chips).forEach((b) => { b.disabled = on; });
}

function errMsg(e) {
  if (e instanceof api.ApiError) return e.code === "network" ? I.t("error_network") : e.message || I.t("error_generic");
  return I.t("error_generic");
}

function addMessage(role, text, { speak = true } = {}) {
  const li = el("li", { class: `msg msg--${role}` });
  if (role === "assistant") li.append(el("span", { class: "sr-only" }, I.t("reply_label") + ": "));
  if (role === "user") li.append(el("span", { class: "sr-only" }, I.t("you_label") + ": "));
  li.append(el("span", { class: "msg__text" }, text));
  if (role === "assistant" && speak && tts.canSpeak(spokenTag())) {
    li.append(el("div", { class: "msg__tools" }, el("button", { type: "button", class: "btn btn--quiet btn--small", onclick: () => { S.quiet = false; speakAloud(text); } }, icon("speaker"), I.t("speak"))));
  }
  log.append(li);
  scrollEnd();
  return li;
}
const addNote = (text) => { if (!text) return; log.append(el("li", { class: "msg msg--note" }, text)); scrollEnd(); };

function typing(on) {
  $("#typing")?.remove();
  if (on) { log.append(el("li", { class: "msg msg--assistant msg--typing", id: "typing" }, el("span", { class: "sr-only" }, I.t("thinking")), el("span", { "aria-hidden": "true" }, I.t("thinking")))); scrollEnd(); }
}

/* ------------------------------------------------------------------ language / chrome */
async function switchUi(code) {
  if (code === I.current() && Object.keys(I.meta()).length) { chrome(); return; }
  await I.load(code);
  chrome();
  tts.ready().then(() => { fillVoices(); voiceNotice(); });
}

function chrome() {
  I.setParams({ number: S.boot.emergency_default, days: S.boot.limits.retention_days, max_mb: S.boot.limits.max_upload_mb, max_seconds: Math.round(S.boot.limits.max_audio_seconds) });
  I.apply();
  document.documentElement.dataset.closeLabel = I.t("close");
  $("#lang-chip-text").textContent = I.meta().native || I.current();
  $("#lang-chip").setAttribute("aria-label", `${I.t("language_label")}: ${I.meta().native}. ${I.t("language_change")}`);
  $("#menu-btn").setAttribute("aria-label", I.t("theme") + " / " + I.t("text_size"));
  $("#disclaimer-text").textContent = I.disclaimer();
  $("#drop-hint").textContent = I.t("upload_hint");
  $("#consent-b").textContent = I.t("consent_body");
  $("#rec-cancel").textContent = I.t("record_cancel");
  micLabel();
  chips.setAttribute("aria-label", S.question?.text || "");
  S.convoLang = I.current();
  $$("#theme-seg .seg__b").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.themeSet === prefs.theme())));
  showAccount(S.boot.auth?.user);
}

function fillStt() {
  const sel = $("#stt-select"), row = $("#stt-row");
  const both = S.boot.features.voice && !S.serverVoiceDown && micSupported && stt.supported;              // only worth asking when there is a choice
  row.hidden = !both;
  sel.replaceChildren();
  for (const v of ["auto", "server", "browser"]) sel.append(el("option", { value: v, selected: sttPref.get() === v }, I.t("stt_" + v)));
}
$("#stt-select").addEventListener("change", (e) => sttPref.set(e.target.value));

function micLabel() {
  const recording = mic.getAttribute("aria-pressed") === "true";
  mic.setAttribute("aria-label", recording ? I.t("mic_stop") : S.hands ? I.t("mic_pause") : I.t("mic_start"));
}

function langInfo(info) {
  if (!info) return;
  S.convoLang = info.code;
  S.locked = info.locked;
  if (info.code !== I.current()) return switchUi(info.code);
}

let langWaiter = null, langBusy = false;
/** Browser speech recognition cannot identify a language, so the first time it is used the patient says which one they will speak. */
function pickSpokenLanguage() {
  return new Promise((resolve) => { langWaiter = resolve; openLangDialog(true); });
}
$("#lang-dlg").addEventListener("close", () => setTimeout(() => { if (langWaiter && !langBusy) { langWaiter(); langWaiter = null; } }, 0));

function openLangDialog(forSpeaking = false) {
  const list = $("#lang-list"); list.replaceChildren();
  for (const [code, l] of Object.entries(S.boot.languages)) {
    list.append(el("button", { type: "button", lang: code, "aria-pressed": String(S.locked && code === S.convoLang), onclick: () => chooseLanguage(code) }, l.native, el("small", {}, l.name)));
  }
  $("#lang-detected").textContent = forSpeaking ? I.t("lang_pick_speak") : S.locked ? "" : I.t("language_detected", { language: I.meta().native });
  $("#lang-dlg").showModal();
}

async function chooseLanguage(code) {
  langBusy = true;
  $("#lang-dlg").close();
  try { await applyLanguage(code); } finally { langBusy = false; langWaiter?.(); langWaiter = null; }
}

async function applyLanguage(code) {
  if (!S.sid) { if (code !== "auto") { await I.load(code); chrome(); } return; }
  try {
    const res = await api.patch(`/api/session/${S.sid}`, { language: code });
    S.locked = res.language.locked;
    await I.load(res.language.code); chrome();
    if (res.question) setQuestion(res.question);
    if (res.result) showResult(res.result, false);
    say(I.t("language_detected", { language: I.meta().native }));
  } catch (e) { toast(errMsg(e), { error: true }); }
}

/* ------------------------------------------------------------------ voices */
function fillVoices() {
  const sel = $("#voice-select"), row = $("#voice-row");
  sel.replaceChildren();
  const tag = spokenTag();
  const voices = tts.supported ? tts.voicesFor(tag) : [];
  const saved = prefs.voicePref(tag);
  if (tts.serverUsable()) {
    const serverOption = el("option", { value: "__server__" }, `Nivaran AI Neural Voice (${S.boot.languages[S.convoLang]?.native || S.convoLang} · online)`);
    serverOption.selected = saved === "__server__" || !saved;
    sel.append(serverOption);
  }
  const best = tts.bestVoice(tag);
  voices.forEach((v) => {
    const o = el("option", { value: v.name }, `${v.name} (${v.lang})`);
    if (saved === v.name || (!saved && !tts.serverUsable() && best && v.name === best.name)) o.selected = true;
    sel.append(o);
  });
  row.hidden = sel.options.length === 0;
}
$("#voice-select").addEventListener("change", (e) => { prefs.setVoicePref(spokenTag(), e.target.value); });

/** Tell the patient how replies will be spoken in this language: nothing to say for a device voice, a privacy note for the online voice, a text-only note otherwise. */
function voiceNotice() {
  const tag = spokenTag();
  if (S.noticeFor === tag + tts.route(tag)) return;
  S.noticeFor = tag + tts.route(tag);
  const way = tts.route(tag);
  if (way === "server") addNote(I.t("tts_online_notice", { language: S.boot.languages[S.convoLang]?.native || "" }));
  else if (!way) addNote(I.t("tts_missing"));
}

function fillToggles() {
  $("#hands-toggle").checked = prefs.flag("handsfree", true);
  $("#online-row").hidden = !S.boot.features.tts;
  $("#online-toggle").checked = prefs.flag("online_voice", true);
}
$("#hands-toggle").addEventListener("change", (e) => { prefs.setFlag("handsfree", e.target.checked); if (!e.target.checked) endHands(); });
$("#online-toggle").addEventListener("change", (e) => { prefs.setFlag("online_voice", e.target.checked); S.noticeFor = null; if (!e.target.checked) tts.stop(); voiceNotice(); });

/* ------------------------------------------------------------------ questions, chips, facts */
function setQuestion(q) {
  S.question = q;
  chips.replaceChildren();
  chips.setAttribute("aria-label", q?.text || "");
  if (!q) return;
  (q.quick_replies || []).forEach((r) => chips.append(el("button", { type: "button", onclick: () => send({ choice: r.choice, label: r.label }) }, r.label)));
  if (q.can_skip && !(q.quick_replies || []).some((r) => r.choice === "skip")) chips.append(el("button", { type: "button", onclick: () => send({ choice: "skip", label: I.t("dont_know") }) }, I.t("dont_know")));
}

function showProgress(turns) {
  const p = $("#progressline");
  if (!turns || !turns.used || !S.question) { p.hidden = true; return; }
  p.hidden = false;
  p.textContent = I.t("progress", { n: Math.min(turns.used, turns.max), max: turns.max });
}

function showFacts(rows) {
  const dl = $("#facts"); dl.replaceChildren();
  (rows || []).forEach((r) => dl.append(el("div", {}, el("dt", {}, r.label), el("dd", {}, r.value))));
  $("#facts-sec").hidden = !rows?.length;
}

/* ------------------------------------------------------------------ results */
let lastResult = null;
function showResult(r, focus = true) {
  lastResult = r;
  $(".sheet", log)?.closest("li")?.remove();
  const slot = $("#emergency-slot"); slot.replaceChildren();
  if (r.emergency) { slot.append(renderEmergency(r.emergency)); if (focus) slot.scrollIntoView({ block: "start" }); }
  const sheet = renderResult(r, { onSpeak: (text) => { S.quiet = false; speakAloud(text); }, onPrint: `/summary/${S.sid}` });
  log.append(el("li", { class: "msg msg--result" }, sheet));
  if (focus && !r.emergency) { sheet.scrollIntoView({ block: "start" }); sheet.focus({ preventScroll: true }); }
  if (r.emergency) { speakAloud(r.emergency.speak); say(r.emergency.title); } else if (S.via === "voice" && !S.quiet) speakAloud(r.speak);
}

async function handleReply(data, { announce = true } = {}) {
  const reply = data.reply;
  await langInfo(data.language);                        // the screen texts and the voice must match the language before anything is shown or spoken
  (reply.notes || []).forEach(addNote);
  if (reply.message && reply.type === "clarify") addMessage("assistant", reply.message);
  let aloud = "";
  if (reply.type === "question" || (reply.type === "clarify" && reply.question)) {
    if (reply.question) addMessage("assistant", reply.question.text);
    aloud = [reply.type === "clarify" ? reply.message : "", reply.question?.text].filter(Boolean).join(" ");
    setQuestion(reply.question);
  } else if (reply.type === "assessment" || reply.type === "emergency") {
    setQuestion(reply.question);
    if (reply.question && reply.type === "emergency") addMessage("assistant", reply.question.text);
    endHands("hands_done");                              // the last answer has been given: stop listening, the assessment takes over
    showResult(reply.result);
  }
  showFacts(reply.facts);
  showProgress(reply.turns);
  if (announce && reply.text && reply.type !== "assessment" && reply.type !== "emergency") say(reply.text);
  if (aloud && !S.quiet && (S.via === "voice" || S.hands)) afterQuestion(aloud);
}

/** Speak the question; in hands-free mode open the microphone once it has been said (never while it is speaking: the mic would hear it). */
async function afterQuestion(text) {
  if (S.hands) setHandsState("speaking");
  const r = await speakAloud(text);
  if (!S.hands || r === "cancelled") return;             // someone else (a tap, a newer reply) took over
  resumeListening(r === "spoken" ? 250 : 700);           // no voice at all: give the patient a moment to read it
}

/* ------------------------------------------------------------------ sending */
async function send({ text = "", choice = null, label = null, assessNow = false, via = "text", trusted = false } = {}) {
  if (S.busy || !S.sid) return;
  text = text.trim();
  if (!text && !choice && !assessNow) { toast(I.t("error_text_empty")); msg.focus(); return; }
  S.via = choice ? S.via : via;
  if (S.recorder) { S.recorder.cancel?.(); endRecordingUi(); }          // an answer by tap or keyboard replaces what the microphone was hearing
  tts.stop();
  if (via === "text" && text && !choice) endHands();                      // typing means the patient left the voice conversation
  if (text) addMessage("user", text); else if (choice) addMessage("user", label || choice);
  chips.replaceChildren();
  setBusy(true); typing(true);
  if (S.hands) setHandsState("thinking");
  try {
    const body = { session_id: S.sid, text, choice, assess_now: assessNow, trusted, ...coordsBody() };
    const data = await api.post("/api/chat", body);
    typing(false);
    await handleReply(data);
  } catch (e) {
    typing(false);
    endHands();
    log.append(el("li", { class: "msg msg--assistant msg--error", role: "alert" }, errMsg(e)));
    if (S.question) setQuestion(S.question);
  } finally { setBusy(false); }
}

function coordsBody() { return S.coords ? { lat: S.coords.lat, lng: S.coords.lng } : {}; }

$("#composer-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const text = msg.value;
  if (!text.trim()) { toast(I.t("error_text_empty")); msg.focus(); return; }
  msg.value = ""; grow();
  send({ text, via: "text" });
});
msg.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#composer-form").requestSubmit(); } });
const grow = () => {
  if (!msg.value) { msg.style.height = ""; return; }
  msg.style.height = "auto"; msg.style.height = Math.min(msg.scrollHeight, 152) + "px";
};
msg.addEventListener("input", grow);
$("#assess-btn").addEventListener("click", () => send({ assessNow: true }));

/* ------------------------------------------------------------------ voice */
function fmt(s) { const m = Math.floor(s / 60); return `${m}:${String(Math.floor(s % 60)).padStart(2, "0")}`; }

const sttPref = {
  get() { try { return localStorage.getItem("vh_stt") || S.boot?.stt_default || "auto"; } catch { return S.boot?.stt_default || "auto"; } },
  set(v) { try { localStorage.setItem("vh_stt", v); } catch { /* ignore */ } },
};

/** "server" (record + Whisper), "browser" (Web Speech API) or "none".  The server is used when it works and nothing else is chosen. */
function sttMode() {
  const server = S.boot.features.voice && !S.serverVoiceDown && micSupported;
  const pref = sttPref.get();
  if (pref === "browser" && stt.supported) return "browser";
  if (pref === "server" && server) return "server";
  if (server) return "server";
  return stt.supported ? "browser" : "none";
}

/* Hands-free: the patient taps the microphone once; after every spoken question it listens again by itself and sends the answer
 * when they stop talking.  It ends at the assessment (or an emergency), after two silences in a row, on a tap, on Escape, or
 * when the patient types.  The microphone is never open while the app is speaking. */
function setHandsState(state) {
  const line = $("#handsline");
  if (!S.hands || !state) { line.hidden = true; line.textContent = ""; delete line.dataset.state; micWrap.classList.remove("is-hands"); micLabel(); return; }
  line.hidden = false; line.dataset.state = state;
  line.textContent = I.t("hands_" + state);
  if (state === "listening") say(line.textContent);                       // announce only when the microphone opens: speech from a screen reader would be recorded
  micWrap.classList.add("is-hands"); micLabel();
}

function beginHands() { S.hands = prefs.flag("handsfree", true); S.misses = 0; S.quiet = false; }

function endHands(noteKey) {
  if (!S.hands) return;
  S.hands = false; S.misses = 0;
  clearTimeout(S.resumeTimer);
  setHandsState(null);
  if (noteKey) addNote(I.t(noteKey));
}

function resumeListening(delay = 350) {
  clearTimeout(S.resumeTimer);
  if (!S.hands) return;
  S.resumeTimer = setTimeout(() => {
    if (!S.hands) return;
    if (S.busy || S.recorder || document.hidden || $("dialog[open]")) { resumeListening(450); return; }       // wait for the reply, the confirm box, the tab
    if (!S.question) { endHands(); return; }
    startRecording({ auto: true });
  }, delay);
}

/** Nobody spoke (or the clip was empty).  Twice in a row ends the voice conversation so a quiet room never keeps a microphone open. */
function listenGaveUp() {
  S.recorder?.cancel?.(); endRecordingUi();
  S.misses += 1;
  if (S.misses >= 2) { endHands("hands_idle"); return; }
  resumeListening(300);
}

function showRecordingUi() {
  mic.setAttribute("aria-pressed", "true"); micLabel();
  micWrap.classList.add("is-live");
  $("#rec").hidden = false; $("#rec-time").textContent = "0:00"; $("#rec-live").textContent = "";
  if (S.hands) setHandsState("listening"); else say(I.t("mic_recording", { time: "" }));
}

function startBrowserStt() {
  const r = new stt.BrowserStt({ lang: spokenTag(), continuous: !S.hands, maxSeconds: S.boot.limits.max_audio_seconds - 2,
    onTick: (s) => { $("#rec-time").textContent = fmt(s); }, onInterim: (t) => { $("#rec-live").textContent = t; },
    onEnd: (out) => browserEnded(r, out) });
  r.onLimit = () => stopRecording();
  try { r.start(); } catch { endHands(); toast(I.t("stt_unsupported"), { error: true }); msg.focus(); return; }
  S.recorder = r;
  showRecordingUi();
  if (!S.sttNoted) { S.sttNoted = true; addNote(`${I.t("stt_notice")} (${I.meta().native})`); }
}

async function browserEnded(r, out) {
  if (S.recorder !== r) return;                                           // cancelled, or already replaced
  endRecordingUi();
  if (out.error && !out.text) {
    if (S.hands && out.error === "no-speech") { listenGaveUp(); return; }
    endHands(); toast(I.t(stt.errorKey(out.error)), { error: true }); msg.focus(); return;
  }
  if (!out.text) { if (S.hands) { listenGaveUp(); return; } toast(I.t("stt_nothing")); msg.focus(); return; }
  S.misses = 0;
  if (out.confidence >= 0.75) { send({ text: out.text, via: "voice" }); return; }          // confident: no extra tap
  await confirmTranscript({ transcript: out.text, language: { code: S.convoLang } });         // unsure or unknown: let the patient fix it
}

async function startRecording({ auto = false } = {}) {
  const mode = sttMode();
  if (mode === "none") { endHands(); toast(I.t(micSupported ? "stt_unsupported" : "mic_unsupported"), { error: true }); msg.focus(); return; }
  if (!auto) { tts.unlock(); beginHands(); }
  tts.stop();
  if (mode === "browser" && !auto && !S.locked && !S.langAsked) { S.langAsked = true; await pickSpokenLanguage(); }
  if (mode === "browser") { startBrowserStt(); return; }
  const rec = new Recorder({ canvas: $("#wave"), maxSeconds: S.boot.limits.max_audio_seconds - 2, onTick: (s) => { $("#rec-time").textContent = fmt(s); },
    endpoint: S.hands ? { silenceMs: 1500, noSpeechMs: auto ? 10000 : 14000, ...(window.__vhVad || {}) } : null,           // __vhVad: timing override for tests
    onEndpoint: (kind) => { if (S.recorder !== rec) return; if (kind === "end") stopRecording(); else listenGaveUp(); } });
  rec.onLimit = () => stopRecording();
  try { await rec.start(); }
  catch (e) {
    const denied = e && (e.name === "NotAllowedError" || e.name === "SecurityError");
    endHands();
    toast(I.t(denied ? "mic_denied" : "mic_unsupported"), { error: true });
    msg.focus();
    return;
  }
  S.recorder = rec;
  showRecordingUi();
}

function endRecordingUi() {
  mic.setAttribute("aria-pressed", "false"); micLabel();
  micWrap.classList.remove("is-live");
  $("#rec").hidden = true; $("#rec-live").textContent = "";
  S.recorder = null;
}

async function stopRecording() {
  const rec = S.recorder; if (!rec) return;
  if (rec instanceof stt.BrowserStt) { rec.stop(); return; }              // its onEnd callback carries on
  S.recorder = null;                                                      // a second endpoint event must not stop it twice
  const out = await rec.stop();
  endRecordingUi();
  if (!out || out.seconds < 0.4) { if (S.hands) { listenGaveUp(); return; } toast(I.t("error_audio_short")); return; }
  if (S.hands) setHandsState("thinking");
  await sendAudio(out.blob);
}

async function sendAudio(blob) {
  if (S.busy) return;
  setBusy(true); mic.setAttribute("aria-busy", "true"); say(I.t("mic_processing"));
  typing(true);
  try {
    const form = new FormData();
    form.append("session_id", S.sid); form.append("audio", blob, "speech.webm");
    if (S.coords) { form.append("lat", S.coords.lat); form.append("lng", S.coords.lng); }
    const data = await api.post("/api/chat", form);
    typing(false);
    await langInfo(data.language);
    if (data.needs_confirmation) { await confirmTranscript(data); return; }
    S.via = "voice"; S.misses = 0;
    addMessage("user", data.transcript);
    await handleReply(data);
  } catch (e) {
    typing(false);
    const serverDown = e.status === 503 && /^audio_(engine|ffmpeg)/.test(e.code || "");
    if (serverDown) {                                                      // the server cannot transcribe: switch to the browser
      S.serverVoiceDown = true;
      toast(stt.supported ? e.message : I.t("stt_unsupported"), { error: true, ms: 10000 });
    } else toast(errMsg(e), { error: true });
    if (S.hands) {
      if (serverDown && stt.supported) resumeListening(800);              // carry on by browser recognition
      else if (e.code === "audio_silent" || e.code === "audio_too_short") listenGaveUp();
      else endHands();
    }
    msg.focus();
  } finally { setBusy(false); mic.removeAttribute("aria-busy"); }
}

function confirmTranscript(data) {
  const dlg = $("#confirm-dlg"), area = $("#confirm-text");
  area.value = data.transcript; area.lang = data.language.code;
  return new Promise((resolve) => {
    const done = (text) => {
      dlg.close(); resolve();
      if (text) { S.via = "voice"; S.misses = 0; setBusy(false); send({ text, via: "voice", trusted: true }); }
      else if (S.hands) resumeListening(500);                              // dismissed: listen again for the right words
    };
    $("#confirm-cancel").onclick = () => done(null);
    $("#confirm-form").onsubmit = (e) => { e.preventDefault(); done(area.value.trim()); };
    dlg.addEventListener("cancel", () => { resolve(); if (S.hands) resumeListening(500); }, { once: true });
    dlg.showModal(); area.focus(); area.select();
  });
}

function pauseVoice() {
  S.recorder?.cancel?.(); endRecordingUi();
  tts.stop();
  S.quiet = true;
  endHands("hands_paused");
}

mic.addEventListener("click", () => {
  if (S.recorder) { stopRecording(); return; }                            // send what has been said so far
  if (S.hands) { pauseVoice(); return; }                                  // tapped while it was speaking or thinking
  if (S.busy) return;
  startRecording();
});
$("#rec-cancel").addEventListener("click", () => { if (S.hands) pauseVoice(); else { S.recorder?.cancel?.(); endRecordingUi(); say(I.t("cancel")); } mic.focus(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && (S.recorder || S.hands) && !$("dialog[open]")) pauseVoice(); });

/* ------------------------------------------------------------------ session lifecycle */
const store = {
  get() { try { return sessionStorage.getItem("vh_sid"); } catch { return null; } },
  set(v) { try { v ? sessionStorage.setItem("vh_sid", v) : sessionStorage.removeItem("vh_sid"); } catch { /* ignore */ } },
};

async function startSession() {
  const res = await api.post("/api/session", { ui_language: I.current(), country: $("#country-select").value || undefined });
  S.sid = res.session_id; store.set(S.sid);
  await langInfo(res.language);
  addMessage("assistant", res.greeting);
  if (S.via === "voice") speakAloud(res.greeting);
  setQuestion(res.question);
  (res.notes || []).forEach(addNote);
  voiceNotice();
}

async function resumeSession(sid) {
  const res = await api.get(`/api/session/${sid}`);
  S.sid = sid; S.locked = res.language.locked;
  await I.load(res.language.code); chrome();
  log.replaceChildren();
  res.messages.forEach((m) => {
    if (m.role === "user") { if (m.text) addMessage("user", m.text); }
    else if (m.kind === "greeting") addMessage("assistant", m.text, { speak: false });
    else if (m.kind === "question" || m.kind === "clarify") { if (m.message) addMessage("assistant", m.message, { speak: false }); if (m.text) addMessage("assistant", m.text, { speak: false }); }
  });
  setQuestion(res.question);
  showFacts(res.facts);
  docs.restore(res.documents);
  if (res.result) showResult(res.result, false);
  $("#country-select").value = res.country;
}

async function newConsultation() {
  store.set(null);
  location.reload();
}

/* ------------------------------------------------------------------ menu, consent, geolocation */
function wireMenu() {
  $("#menu-btn").addEventListener("click", () => { fillVoices(); fillStt(); fillToggles(); $("#menu-dlg").showModal(); });
  $("#lang-chip").addEventListener("click", openLangDialog);
  $$("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
  $$("[data-theme-set]").forEach((b) => b.addEventListener("click", () => { prefs.setTheme(b.dataset.themeSet); chrome(); }));
  $("#size-up").addEventListener("click", () => prefs.bump(1));
  $("#size-down").addEventListener("click", () => prefs.bump(-1));
  $("#new-chat").addEventListener("click", newConsultation);
  $("#country-select").addEventListener("change", async (e) => {
    if (!S.sid) return;
    try { const res = await api.patch(`/api/session/${S.sid}`, { country: e.target.value }); if (res.result) showResult(res.result, false); } catch (err) { toast(errMsg(err), { error: true }); }
  });
  $("#signout").addEventListener("click", async () => {
    try { await signOut(); store.set(null); location.reload(); } catch (e) { toast(errMsg(e), { error: true }); }
  });
  $("#delete-all").addEventListener("click", async () => {
    $("#menu-dlg").close();
    if (!(await confirmDialog(I.t(S.boot.auth.user ? "delete_account_confirm" : "delete_all_confirm"), I.t("delete"), I.t("cancel")))) return;
    try { const r = await api.del("/api/me/data"); api.setCsrf(r.csrf); store.set(null); toast(I.t("deleted")); setTimeout(() => location.reload(), 600); }
    catch (e) { toast(errMsg(e), { error: true }); }
  });
}

function askConsent() {
  const dlg = $("#consent");
  $("#consent-alerts-row").hidden = !S.boot.alerts_external;
  $("#consent-loc-row").hidden = !("geolocation" in navigator);
  return new Promise((resolve) => {
    dlg.addEventListener("cancel", (e) => e.preventDefault());            // consent cannot be dismissed with Escape
    $("#consent-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const res = await api.post("/api/consent", { accept: true, alerts: $("#consent-alerts").checked, location: $("#consent-loc").checked });
        S.boot.consent = res.consent; dlg.close(); resolve();
      } catch (err) { toast(errMsg(err), { error: true }); }
    };
    dlg.showModal();
    $("#consent-ok").focus();
  });
}

function maybeLocate() {
  if (!S.boot.consent?.location || !("geolocation" in navigator)) return;
  navigator.geolocation.getCurrentPosition((p) => { S.coords = { lat: +p.coords.latitude.toFixed(3), lng: +p.coords.longitude.toFixed(3) }; },
    () => {}, { maximumAge: 600000, timeout: 4000 });
}

function showAccount(user) {
  $("#acct").hidden = !user;
  if (user) $("#acct-name").textContent = I.t("auth_signed_in_as", { name: user.name });
}
window.addEventListener("vh:login-required", () => { store.set(null); if (!window.__reloading) { window.__reloading = true; location.reload(); } });

/* ------------------------------------------------------------------ boot */
const docs = new DocsPanel({
  list: $("#docs"), drop: $("#drop"), fileInput: $("#file-input"),
  getSession: () => S.sid,
  onResult: (reply) => { if (reply?.result) { showFacts(reply.facts); showResult(reply.result); } },
  onBusy: setBusy,
});

async function main() {
  wireMenu();
  const supported = ["en", "hi", "ta", "te", "kn", "ml"];
  const pre = await api.refreshCsrf();
  S.boot = pre;
  const ui = I.browserLanguage(Object.keys(pre.languages).length ? Object.keys(pre.languages) : supported);
  if (ui === pre.lang) I.seed(ui, pre.ui, pre.meta, pre.disclaimer_short); else await I.load(ui);
  const cs = $("#country-select");
  pre.countries.forEach((c) => cs.append(el("option", { value: c.code }, c.name)));
  cs.value = pre.default_country;
  chrome();
  tts.configure({ server: pre.features.tts });
  tts.ready().then(() => { fillVoices(); });
  if (!micSupported && !stt.supported) { mic.setAttribute("aria-disabled", "true"); }
  const user = await ensureSignedIn(pre, { onLanguage: chrome });
  showAccount(user);
  if (!pre.consent || pre.consent.v !== pre.consent_version) await askConsent();
  maybeLocate();
  const saved = store.get();
  try { if (saved) { await resumeSession(saved); } else { await startSession(); } }
  catch (e) { store.set(null); log.replaceChildren(); await startSession(); }
  msg.focus({ preventScroll: true });
}

main().catch((e) => { toast(errMsg(e), { error: true, ms: 15000 }); });
