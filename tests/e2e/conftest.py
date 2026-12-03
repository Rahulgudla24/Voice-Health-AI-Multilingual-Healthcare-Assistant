"""Playwright fixtures: a real threaded server (mock speech engine, no LLM) and a Chromium page factory.

Run with:  pytest tests/e2e -m e2e          (skipped automatically when Playwright/Chromium are unavailable)
Screenshots land in tests/e2e/screenshots/.
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

SHOTS = Path(__file__).parent / "screenshots"
VIEWPORTS = {"mobile": (360, 640), "tablet": (768, 1024), "desktop": (1440, 900)}

# Records every speechSynthesis.speak() call (headless Chromium has no voices) and offers fake voices for the picker.
TTS_STUB = """
window.__spoken = [];
(() => {
  const all = [
    {name: 'Test Tamil', lang: 'ta-IN', default: true, localService: true, voiceURI: 'ta'},
    {name: 'Test English', lang: 'en-IN', default: true, localService: true, voiceURI: 'en'},
    {name: 'Test Hindi', lang: 'hi-IN', default: true, localService: true, voiceURI: 'hi'}];
  const keep = window.__voiceLangs || ['ta', 'en', 'hi'];                      // tests drop voices to mimic a device without Tamil
  const fake = all.filter((v) => keep.includes(v.voiceURI));
  const synth = {speaking: false, getVoices: () => fake, addEventListener() {}, cancel() {},
    speak(u) { if (!u.text) return; window.__spoken.push({text: u.text, lang: u.lang, voice: u.voice && u.voice.name}); setTimeout(() => u.onend && u.onend(), 5); }};
  Object.defineProperty(window, 'speechSynthesis', {value: synth, configurable: true});
  window.SpeechSynthesisUtterance = function (t) { this.text = t; };
})();
"""


# A microphone the test controls: a tone whose loudness the "patient" switches on and off.  With __mic.auto the patient answers
# every time the app opens the microphone (speaks for __mic.talk ms, 500 ms after it opens).  __mic.starts counts openings.
MIC_STUB = """
window.__mic = {gain: null, starts: 0, auto: false, talk: 1200};
(() => {
  const mic = window.__mic;
  mic.say = (ms) => { if (!mic.gain) return false; mic.gain.gain.value = 0.4; setTimeout(() => { if (mic.gain) mic.gain.gain.value = 0; }, ms); return true; };
  navigator.mediaDevices.getUserMedia = async () => {
    const ctx = new AudioContext();
    const osc = ctx.createOscillator(); osc.type = 'sawtooth'; osc.frequency.value = 170;
    const gain = ctx.createGain(); gain.gain.value = 0;
    const dest = ctx.createMediaStreamDestination();
    osc.connect(gain); gain.connect(dest); osc.start();
    mic.gain = gain; mic.starts += 1;
    if (mic.auto) setTimeout(() => mic.say(mic.talk), 500);
    return dest.stream;
  };
})();
"""

# Records <audio> playback (the server voice) next to the speechSynthesis log.
PLAY_STUB = """
window.__played = [];
(() => {
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () { window.__played.push({blob: String(this.src).startsWith('blob:')}); return play.apply(this, arguments); };
})();
"""


class Srv(str):
    """The server's base URL, with the app and config attached for assertions about the database."""
    app: object
    cfg: object


def _serve(tmp, **overrides):
    from werkzeug.serving import make_server
    from config import Config
    from modules.security import Crypto
    from app import create_app
    opts = dict(testing=True, debug=True, secret_key="e2e-secret-" + "x" * 24, encryption_key=Crypto.generate_key(),
                database_path=str(tmp / "e2e.db"), upload_dir=str(tmp / "up"), asr_engine="mock", llm_enabled=False, gemini_api_key="",
                rate_limit_chat="1000/minute", rate_limit_default="1000/minute", rate_limit_upload="1000/minute", rate_limit_auth="1000/minute")
    cfg = Config(**{**opts, **overrides})
    app = create_app(cfg)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = Srv(f"http://127.0.0.1:{srv.server_port}")
    url.app, url.cfg = app, cfg
    return url, srv


# A scriptable Web Speech API: set window.__sttNext = {text, confidence, error} before the mic is pressed.  Like the real thing it ends
# by itself (a) a moment after the final result when continuous=false and (b) right after an error.  Each script is used once; after
# that the "patient" stays silent (no-speech), which is what ends a hands-free conversation in the tests.
STT_STUB = """
window.__sttCalls = [];
(() => {
  class FakeRecognition {
    start() {
      window.__sttCalls.push({lang: this.lang, continuous: this.continuous});
      const next = window.__sttNext || {error: 'no-speech'};
      window.__sttNext = null;
      this._t = setTimeout(() => {
        if (next.error) { this.onerror && this.onerror({error: next.error}); setTimeout(() => this.onend && this.onend(), 50); return; }
        const alt = {transcript: next.text, confidence: next.confidence};
        const res = Object.assign([alt], {isFinal: false});
        this.onresult && this.onresult({resultIndex: 0, results: [res]});          // interim first, like a real engine
        setTimeout(() => {
          res.isFinal = true; this.onresult && this.onresult({resultIndex: 0, results: [res]});
          if (!this.continuous) setTimeout(() => this.onend && this.onend(), 300);
        }, 150);
      }, 250);
    }
    stop() { setTimeout(() => this.onend && this.onend(), 400); }
    abort() { clearTimeout(this._t); }
  }
  window.SpeechRecognition = window.webkitSpeechRecognition = FakeRecognition;
})();
"""


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    """Guest mode (no sign-in): used by the general UI tests."""
    url, srv = _serve(tmp_path_factory.mktemp("e2e"))
    yield url
    srv.shutdown()


@pytest.fixture()
def no_whisper_server(tmp_path):
    """The real engine selection with faster-whisper missing: server-side voice is unavailable."""
    url, srv = _serve(tmp_path, asr_engine="whisper")
    yield url
    srv.shutdown()


@pytest.fixture()
def broken_whisper_server(tmp_path):
    """Voice is advertised as available but every transcription fails (e.g. a GPU/driver problem)."""
    from modules.asr import AsrError
    url, srv = _serve(tmp_path)

    class Broken:
        name = "whisper"

        def available(self):
            return True

        def transcribe(self, *a, **k):
            raise AsrError("engine_failed", "boom")

    url.app.extensions["vh"].asr.primary = Broken()
    yield url
    srv.shutdown()


@pytest.fixture()
def tts_server(tmp_path):
    """A server voice is available (the scripted engine), as when edge-tts or gTTS is installed."""
    url, srv = _serve(tmp_path, tts_engine="mock")
    yield url
    srv.shutdown()


@pytest.fixture()
def login_server(tmp_path):
    """Production behaviour: REQUIRE_LOGIN on.  Fresh database per test."""
    url, srv = _serve(tmp_path, require_login=True)
    yield url
    srv.shutdown()


@pytest.fixture(scope="session")
def browser():
    pw = pytest.importorskip("playwright.sync_api")
    p = pw.sync_playwright().start()
    try:
        b = p.chromium.launch(args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
    except Exception as exc:  # noqa: BLE001
        p.stop()
        pytest.skip(f"Chromium unavailable: {exc}")
    yield b
    b.close()
    p.stop()


class Session:
    """One browser context + page with console/network error capture."""

    def __init__(self, browser, base, viewport, locale="en-US", dark=False, reduced_motion=False, bypass_csp=True, stt_stub=False, mic_stub=False, voice_langs=None):
        w, h = VIEWPORTS[viewport] if isinstance(viewport, str) else viewport
        self.base = base
        self.ctx = browser.new_context(viewport={"width": w, "height": h}, locale=locale, accept_downloads=True,
                                       color_scheme="dark" if dark else "light", reduced_motion="reduce" if reduced_motion else "no-preference",
                                       permissions=["microphone"], bypass_csp=bypass_csp)
        if voice_langs is not None:
            self.ctx.add_init_script(f"window.__voiceLangs = {list(voice_langs)!r};")
        self.ctx.add_init_script(TTS_STUB)
        self.ctx.add_init_script(PLAY_STUB)
        if mic_stub:
            self.ctx.add_init_script(MIC_STUB)
        if stt_stub:
            self.ctx.add_init_script(STT_STUB)
        self.page = self.ctx.new_page()
        self.errors: list[str] = []
        self.page.on("console", lambda m: self.errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        self.page.on("response", lambda r: self.errors.append(f"http {r.status} {r.url}") if r.status >= 500 else None)

    def open(self, path="/app", consent=True):
        self.page.goto(self.base + path)
        if consent:
            self.page.wait_for_function("document.querySelector('#consent[open]') || document.querySelector('#log .msg')", timeout=10000)
            if self.page.is_visible("#consent-ok"):
                self.page.click("#consent-ok")
        self.page.wait_for_selector("#log .msg", timeout=10000)
        return self.page

    def shot(self, name):
        SHOTS.mkdir(exist_ok=True)
        self.page.screenshot(path=str(SHOTS / f"{name}.png"))

    def send(self, text):
        self.page.fill("#msg", text)
        self.page.press("#msg", "Enter")

    def answer_until_result(self, prefer=("No", "இல்லை", "नहीं", "లేదు", "ಇಲ್ಲ", "ഇല്ല"), limit=14):
        for _ in range(limit):
            self.page.wait_for_function("document.querySelector('.sheet') || (document.querySelectorAll('#chips button').length > 0 && !document.querySelector('#typing'))", timeout=10000)
            if self.page.query_selector(".sheet"):
                return
            buttons = self.page.query_selector_all("#chips button")
            labels = [b.inner_text().strip() for b in buttons]
            target = next((b for b, t in zip(buttons, labels) if t in prefer), buttons[-1])
            target.click()
            self.page.wait_for_timeout(150)
        raise AssertionError("no result after answering all questions")

    def queue_transcript(self, text, language="en", quality=0.9):
        self.page.evaluate("""async ([text, language, quality]) => {
            const b = await (await fetch('/api/bootstrap')).json();
            await fetch('/api/_test/transcript', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': b.csrf},
              body: JSON.stringify({text, language, quality})});
        }""", [text, language, quality])

    def close(self):
        self.ctx.close()


@pytest.fixture()
def make_session(browser, server):
    sessions = []

    def factory(viewport="desktop", **kw):
        s = Session(browser, server, viewport, **kw)
        sessions.append(s)
        return s

    yield factory
    for s in sessions:
        s.close()
