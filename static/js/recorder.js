/* Microphone capture with a radial waveform and a timer.  Output: a Blob the server decodes with ffmpeg.
 * With ``endpoint`` the recorder also listens for the end of the patient's sentence (hands-free mode) and calls ``onEndpoint``
 * with "end" (they stopped talking) or "nospeech" (nobody spoke); the caller decides what to do. */
import { EndpointDetector, rmsOf } from "./vad.js";
const MIME_TYPES = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];

export const supported = !!(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);

export class Recorder {
  constructor({ canvas, onTick, maxSeconds = 120, endpoint = null, onEndpoint = null, onSpeech = null }) {
    this.canvas = canvas; this.onTick = onTick; this.maxSeconds = maxSeconds;
    this.endpoint = endpoint; this.onEndpoint = onEndpoint; this.onSpeech = onSpeech;
    this.reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    this.recording = false;
  }

  async start() {
    this.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
    const mimeType = MIME_TYPES.find((m) => MediaRecorder.isTypeSupported(m)) || "";
    this.chunks = [];
    this.rec = new MediaRecorder(this.stream, mimeType ? { mimeType } : undefined);
    this.rec.ondataavailable = (e) => { if (e.data.size) this.chunks.push(e.data); };
    this.done = new Promise((resolve) => { this.rec.onstop = () => resolve(new Blob(this.chunks, { type: this.rec.mimeType || "audio/webm" })); });
    this.rec.start(250);
    this.t0 = performance.now();
    this.recording = true;
    this._meter();
    this.timer = setInterval(() => {
      const s = (performance.now() - this.t0) / 1000;
      this.onTick?.(s);
      if (s >= this.maxSeconds) this.onLimit?.();
    }, 250);
  }

  _meter() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      this.ctx = new Ctx();
      const src = this.ctx.createMediaStreamSource(this.stream);
      this.analyser = this.ctx.createAnalyser();
      this.analyser.fftSize = 1024;
      src.connect(this.analyser);
      this.data = new Uint8Array(this.analyser.frequencyBinCount);
      this.wave = new Uint8Array(this.analyser.fftSize);
      if (this.endpoint) this._listenForEnd();
      const draw = () => {
        if (!this.recording) return;
        this.analyser.getByteFrequencyData(this.data);
        this._draw();
        this.raf = requestAnimationFrame(draw);
      };
      draw();
    } catch { /* no analyser: the timer still shows that recording works */ }
  }

  _listenForEnd() {
    const det = new EndpointDetector(this.endpoint);
    this.vad = setInterval(() => {
      if (!this.recording) return;
      this.analyser.getByteTimeDomainData(this.wave);
      const ev = det.push(rmsOf(this.wave), performance.now());
      if (ev === "speech") this.onSpeech?.();
      else if (ev) { clearInterval(this.vad); this.onEndpoint?.(ev); }
    }, 50);
  }

  _draw() {
    const c = this.canvas; if (!c) return;
    const g = c.getContext("2d"), w = c.width, h = c.height, cx = w / 2, cy = h / 2;
    g.clearRect(0, 0, w, h);
    const bars = 48, inner = w * 0.27, max = w * 0.21;
    g.lineWidth = Math.max(3, w * 0.022); g.lineCap = "round";
    g.strokeStyle = getComputedStyle(document.documentElement).getPropertyValue("--rec").trim() || "#c62828";
    for (let i = 0; i < bars; i++) {
      const v = this.reduceMotion ? 0.35 : this.data[Math.floor((i / bars) * this.data.length * 0.7)] / 255;
      const len = 4 + v * max, a = (i / bars) * Math.PI * 2 - Math.PI / 2;
      g.beginPath();
      g.moveTo(cx + Math.cos(a) * inner, cy + Math.sin(a) * inner);
      g.lineTo(cx + Math.cos(a) * (inner + len), cy + Math.sin(a) * (inner + len));
      g.stroke();
    }
  }

  _cleanup() {
    this.recording = false;
    clearInterval(this.timer); clearInterval(this.vad); cancelAnimationFrame(this.raf);
    this.stream?.getTracks().forEach((tr) => tr.stop());
    this.ctx?.close?.().catch(() => {});
    this.canvas?.getContext("2d").clearRect(0, 0, this.canvas.width, this.canvas.height);
  }

  async stop() {
    if (!this.recording) return null;
    const secs = (performance.now() - this.t0) / 1000;
    this.rec.stop();
    const blob = await this.done;
    this._cleanup();
    return { blob, seconds: secs };
  }

  cancel() {
    if (!this.recording) return;
    try { this.rec.stop(); } catch { /* already stopped */ }
    this._cleanup();
  }
}
