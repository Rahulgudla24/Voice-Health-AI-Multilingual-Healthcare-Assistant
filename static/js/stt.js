/* Browser speech recognition (Web Speech API) -- the fallback when the server cannot transcribe, or the user prefers it.
 * Chrome, Edge and Safari support it; it needs the internet (the browser's vendor does the recognising) and a language hint,
 * so it uses the conversation language.  The transcript is always shown for confirmation unless the browser is confident. */
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
export const supported = Boolean(Recognition);

const ERRORS = {
  "not-allowed": "mic_denied", "service-not-allowed": "mic_denied", "audio-capture": "mic_unsupported",
  "no-speech": "stt_nothing", "network": "stt_network", "language-not-supported": "stt_unsupported",
};

export class BrowserStt {
  /** @param {{lang: string, continuous?: boolean, onInterim?: (text: string) => void, onTick?: (seconds: number) => void,
   *   onEnd?: (r: {text: string, confidence: number, error: string|null, seconds: number}) => void, maxSeconds?: number}} opts
   *  ``continuous: false`` (hands-free) lets the browser end the session itself when the patient stops talking. */
  constructor({ lang, continuous = true, onInterim, onTick, onEnd, maxSeconds = 60 }) {
    this.lang = lang; this.continuous = continuous; this.onInterim = onInterim; this.onTick = onTick; this.onEnd = onEnd; this.maxSeconds = maxSeconds;
    this.finals = []; this.confidences = []; this.interim = ""; this.error = null;
    this.rec = null; this.timer = null; this.t0 = 0; this._done = null; this.onLimit = null;
  }

  start() {
    const r = this.rec = new Recognition();
    r.lang = this.lang; r.continuous = this.continuous; r.interimResults = true; r.maxAlternatives = 1;
    r.onresult = (e) => {
      this.interim = "";
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const res = e.results[i], alt = res[0];
        if (res.isFinal) { this.finals.push(alt.transcript.trim()); this.confidences.push(alt.confidence || 0); }
        else this.interim += alt.transcript;
      }
      this.onInterim?.([...this.finals, this.interim.trim()].filter(Boolean).join(" "));
    };
    r.onerror = (e) => { this.error = e.error; };
    r.onend = () => this._finish();
    this.finished = new Promise((resolve) => { this._done = resolve; });
    r.start();
    this.t0 = Date.now();
    this.timer = setInterval(() => {
      const s = (Date.now() - this.t0) / 1000;
      this.onTick?.(s);
      if (s >= this.maxSeconds) this.onLimit?.();
    }, 250);
  }

  _finish() {
    clearInterval(this.timer);
    if (!this._done) return;
    const text = [...this.finals, this.interim.trim()].filter(Boolean).join(" ").trim();
    const known = this.confidences.filter((c) => c > 0);
    const confidence = known.length ? known.reduce((a, b) => a + b, 0) / known.length : 0;      // 0 = the browser did not say
    const done = this._done; this._done = null;
    const out = { text, confidence, error: this.error && this.error !== "aborted" ? this.error : null, seconds: (Date.now() - this.t0) / 1000 };
    done(out);
    if (!this.cancelled) this.onEnd?.(out);
  }

  /** Stop listening and resolve with ``{text, confidence, error, seconds}``. */
  stop() { try { this.rec.stop(); } catch { this._finish(); } return this.finished; }
  cancel() { this.cancelled = true; this.finals = []; this.interim = ""; try { this.rec.abort(); } catch { /* already stopped */ } clearInterval(this.timer); }
}

export const errorKey = (code) => ERRORS[code] || "error_audio_failed";
