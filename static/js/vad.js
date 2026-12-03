/* End-of-speech detection from a stream of loudness readings (0..1 RMS).  Pure logic, no browser APIs, so it is easy to test.
 *
 *   const d = new EndpointDetector({ silenceMs: 1500, noSpeechMs: 9000 });
 *   d.push(rms, nowMs)  ->  null | "speech" | "end" | "nospeech"
 *
 * "speech"   the patient started talking (reported once)
 * "end"      they stopped: `silenceMs` of quiet after speech
 * "nospeech" nobody spoke within `noSpeechMs` of the start
 * The loudness threshold adapts to the room: three times the quietest moment of the first half second, kept between 0.012 and 0.04
 * so a noisy room never hides speech and a silent one never reacts to a mouse click. */
export class EndpointDetector {
  constructor({ silenceMs = 1500, noSpeechMs = 9000, minSpeechMs = 250, calibrateMs = 500 } = {}) {
    Object.assign(this, { silenceMs, noSpeechMs, minSpeechMs, calibrateMs });
    this.t0 = null; this.ambient = null; this.samples = [];
    this.speaking = false; this.loudSince = null; this.lastLoud = null; this.finished = false;
  }

  get threshold() { return Math.min(0.04, Math.max(0.012, 3 * (this.ambient ?? 0))); }

  push(rms, t) {
    if (this.finished) return null;
    if (this.t0 === null) this.t0 = t;
    const elapsed = t - this.t0;
    if (this.ambient === null) {
      this.samples.push(rms);
      if (elapsed >= this.calibrateMs) { this.ambient = Math.min(...this.samples); this.samples = []; }
    }
    const loud = rms >= this.threshold;
    if (loud) {
      this.lastLoud = t;
      if (this.loudSince === null) this.loudSince = t;
      if (!this.speaking && t - this.loudSince >= this.minSpeechMs) { this.speaking = true; return "speech"; }
    } else if (!this.speaking) {
      this.loudSince = null;                                       // a click or a cough is not speech
    }
    if (this.speaking && !loud && t - this.lastLoud >= this.silenceMs) { this.finished = true; return "end"; }
    if (!this.speaking && elapsed >= this.noSpeechMs) { this.finished = true; return "nospeech"; }
    return null;
  }
}

/** Loudness of an AnalyserNode's time-domain bytes (128 = silence) as RMS 0..1. */
export function rmsOf(bytes) {
  let sum = 0;
  for (let i = 0; i < bytes.length; i++) { const v = (bytes[i] - 128) / 128; sum += v * v; }
  return Math.sqrt(sum / (bytes.length || 1));
}
