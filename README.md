# Voice Health AI

A multilingual, context-aware **preliminary health-triage assistant** (Flask). A patient speaks or types their symptoms in
**English, Tamil, Telugu, Hindi, Kannada or Malayalam**; the app detects the language on its own, asks short follow-up
questions one at a time, optionally reads an uploaded medical document, and returns a **Low / Medium / High** preliminary
risk with next steps, in the same language, spoken aloud if the device has a voice for it.

> **This is a prototype for preliminary guidance only.** It does not diagnose, prescribe or replace a clinician. Every
> result, printout and spoken summary says so. When unsure it escalates to the higher risk level. In an emergency call
> **112** (India) or your local number. See [Limitations](#limitations) before any real-world use.

| Chat + result (360x640) | Emergency banner | Tamil (768x1024) |
|---|---|---|
| ![result](docs/screenshots/mobile_2_result.png) | ![emergency](docs/screenshots/mobile_3_emergency.png) | ![tamil](docs/screenshots/tablet_4_tamil.png) |

| Voice recording | Document findings changing the outcome (1440x900) | Dark mode |
|---|---|---|
| ![rec](docs/screenshots/mobile_5_recording.png) | ![findings](docs/screenshots/desktop_7_after_findings.png) | ![dark](docs/screenshots/mobile_dark_a11y.png) |

---

## Contents
1. [Quick start](#quick-start) · 2. [Install system tools](#system-dependencies) · 3. [Configuration](#configuration)
4. [Architecture](#architecture) · 5. [How it works](#how-it-works) · 6. [API](#api) · 7. [Tests](#tests)
8. [Demo scripts per language](#demo-scripts) · 9. [Adding a language](#adding-a-language) · 10. [Security notes](#security-notes)
11. [Accessibility](#accessibility) · 12. [Limitations](#limitations) · 13. [Docker](#docker)

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
APP_DEBUG=1 python app.py                                   # http://127.0.0.1:5000   (Windows PowerShell: $env:APP_DEBUG=1; python app.py)
```

Open the page: the first screen is **Sign in / Create account**. Accounts are stored in the database (see [Accounts](#accounts)).
Register once, accept the consent screen, and start talking or typing. (For an anonymous demo without accounts: `REQUIRE_LOGIN=0`.)

That is enough to try everything **offline, with no API key**: with `APP_DEBUG=1` throw-away dev keys are generated into
`instance/dev_keys.json`. Without `faster-whisper` installed, voice input is reported as unavailable and typing works; with no
Gemini key the rule engine, question bank and vetted templates do all the work ("degraded mode", shown in `/api/health`).

**Production** needs real keys; the app refuses to start without them:

```bash
cp .env.example .env && python scripts/generate_keys.py --write      # fills SECRET_KEY and ENCRYPTION_KEY
gunicorn -w 2 --threads 4 "app:create_app()"                          # Windows: waitress-serve --call app:create_app
```

Back up `ENCRYPTION_KEY`: without it stored consultations cannot be read. To rotate, put the new key first:
`ENCRYPTION_KEY=<new>,<old>`.

## System dependencies

| Tool | Used for | Needed? |
|---|---|---|
| **ffmpeg** | convert any browser audio (webm/ogg/mp4/wav) to 16 kHz mono, normalise, trim silence | needed for voice |
| **Tesseract OCR** + language packs `eng tam tel hin kan mal` | text from scanned PDFs and photos of reports | optional (documents with a text layer work without it) |
| **LibreOffice** (`soffice`) | legacy `.doc` / `.ppt` files | optional (only those two formats) |
| Noto fonts for Indic scripts | rendering on the server for printouts; browsers normally have their own | optional |

**Ubuntu / Debian**
```bash
sudo apt install ffmpeg tesseract-ocr tesseract-ocr-eng tesseract-ocr-tam tesseract-ocr-tel tesseract-ocr-hin \
                 tesseract-ocr-kan tesseract-ocr-mal libreoffice-writer libreoffice-impress fonts-noto-core
```
**macOS (Homebrew)**
```bash
brew install ffmpeg tesseract tesseract-lang && brew install --cask libreoffice
```
**Windows**
```powershell
winget install Gyan.FFmpeg
winget install UB-Mannheim.TesseractOCR        # in the installer tick "Additional language data": Tamil, Telugu, Hindi, Kannada, Malayalam
winget install TheDocumentFoundation.LibreOffice
# restart the terminal so PATH is refreshed; if Tesseract is not found add C:\Program Files\Tesseract-OCR to PATH
```
Check what was found: `APP_DEBUG=1 flask --app app check` (or open `/api/health`). Missing OCR language packs are reported by name
and the user sees a small notice instead of an error.

## Configuration

All settings come from environment variables / `.env` (see [`.env.example`](.env.example), every option is commented).
The most important:

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY`, `ENCRYPTION_KEY` | none | **required** unless `APP_DEBUG=1`; `ENCRYPTION_KEY` is a Fernet key (comma-separate to rotate) |
| `APP_DEBUG` | 0 | dev mode: generated dev keys, mock ASR allowed, verbose errors |
| `FORCE_HTTPS`, `TRUST_PROXY` | 0 | Secure cookies + HSTS; honour `X-Forwarded-*` behind a proxy |
| `RETENTION_DAYS` | 30 | consultations and files older than this are purged automatically |
| `REQUIRE_LOGIN` | 1 | everyone must sign in / register first (accounts are rows in the `users` table); `0` = anonymous guests |
| `ASR_ENGINE` | auto | `auto` (Whisper), `whisper`, `mock` (tests only; refused outside debug) |
| `WHISPER_MODEL` / `WHISPER_DEVICE` / `WHISPER_COMPUTE_TYPE` | small / auto / int8 | use `medium` or `large-v3` for better Indic accuracy if you have the hardware |
| `TTS_ENGINE` | auto | server voice for languages the browser cannot speak: `auto`, `edge`, `gtts`, `off` (needs `pip install edge-tts` or `gTTS`) |
| `STT_DEFAULT` | auto | engine the mic uses until the user chooses: `auto` (server if it works), `server`, `browser` |
| `ASR_CONFIDENCE_THRESHOLD` | 0.55 | below this the user confirms/edits the transcript before it is used |
| `GEMINI_API_KEY`, `LLM_ENABLED` | empty / 1 | optional LLM (extra questions, second opinion, prose, STT, vision OCR). **Never required** |
| `DEFAULT_COUNTRY` | IN | picks emergency numbers from `data/countries.json` |
| `ALERT_NOTIFIER` | log | `log`, `webhook` or `email`; external alerts are sent **only** with the patient's consent |
| `MAX_UPLOAD_MB`, `RATE_LIMIT_*` | 10, ... | limits (`RATE_LIMIT_AUTH` guards sign-in and registration) |

## Architecture

```
 browser: mic (MediaRecorder) · text · upload · speechSynthesis          data/  (language & rules are DATA, not code)
        │  JSON / multipart + X-CSRF-Token                               ├ languages/<code>.json  lexicon, UI strings,
        ▼                                                                │   vetted safety templates, question text
 blueprints/api.py ─ security.py  (CSRF, rate limit, headers, Fernet)    ├ risk_rules.json   weights, red flags, combos
        │                                                                ├ question_bank.json  symptom → questions
        ▼                                                                ├ knowledge/guidance.json  curated advice + real sources
 modules/                                                                ├ lab_ranges.json  reference ranges, critical values
  asr.py         ffmpeg → Whisper | Gemini | mock → fuzzy correction → confidence
  language.py    Unicode script ranges → romanised/code-mixed lexicon → ASR hint; sticky per-session language
  extraction.py  rules (always) ∪ LLM (optional): symptoms, negations, duration, severity, age, temperature
  dialogue.py    session state, next-question selection (one at a time, never repeats), corrections, stop rules
  risk.py        deterministic rule engine (+ optional LLM second opinion; final = max) → level, why, what would change it
  guidance.py    vetted templates + knowledge base + optional LLM prose, script self-check, emergency block
  documents.py   validate → extract (PDF/DOC/DOCX) → structured findings → user review
  alerts.py      pluggable Notifier (log / webhook / email), consent-gated, de-identified
  llm.py         Gemini REST client: retries, timeouts, circuit breaker, JSON-schema validation
  storage.py     SQLite, field-level Fernet encryption, encrypted files, retention purge, delete-my-data
  security.py    CSRF, rate limiter, headers, log redaction, magic-byte checks
```

**Fallback chain** (each step is logged without PHI and shown to the user only as a short note):
LLM down → rules + templates + question bank · Whisper unsure → editable transcript · Whisper missing → typed input ·
OCR fails → named file error, consultation continues · mic denied → focus moves to the text box · no TTS voice → text only, with a notice.

## How it works

**Language.** No dropdown. Text is identified by Unicode script (Tamil, Telugu, Devanagari, Kannada, Malayalam) with a
romanised / code-mixed fallback ("enakku fever irukku"). Speech uses Whisper's detected language and probability; if it is
unsure the clip is re-transcribed with the session language as a hint. The language is stored per session and changes when the
user switches; a chip in the header lets them override it in one tap.

**Speech.** ffmpeg → 16 kHz mono, normalised, trimmed; too short / too long clips are rejected with a friendly message. Beam 5,
VAD, and a per-language medical `initial_prompt`. Transcripts are fuzzy-corrected against the symptom dictionary, given a
confidence score, and shown for confirmation/editing when low.

**Dialogue.** Server-side state per session. After each message the engine extracts facts, picks the next most informative
question from `data/question_bank.json` (symptom-specific; the LLM may add extras), and never asks the same thing twice.
Maximum 6 turns, with *skip* and *give me the assessment now*. Red flags (chest pain, breathing difficulty, stroke signs,
suicidal thoughts, ...) interrupt immediately. Corrections ("actually it's two days") and negations ("no fever") are handled.

**Risk.** `data/risk_rules.json` is the backbone: weighted symptoms, severity and duration modifiers, age/pregnancy/condition
modifiers, red-flag rules and combinations. Uncertainty escalates ("choose the higher level rather than downplay"). The output
explains *why*, lists red flags, and says *what would change the result*. With an LLM, the final level is `max(rule, LLM)`.

**Documents.** PDF and Word (DOC/DOCX) files up to 10 MB. Validated by extension **and** magic bytes (extension/content
mismatches, zip bombs, macro-enabled files and oversized images are rejected), stored under random names, encrypted, never executed. Labs are flagged
against **the report's own reference range first**, otherwise `data/lab_ranges.json`; values are never invented. The user ticks,
edits or removes each finding, and **only confirmed findings change the assessment**. Text that looks like instructions to the AI
is flagged and ignored.

**Emergency.** A solid red, localised banner with tap-to-call (112, ambulance 108), a nearest-hospital maps link, spoken aloud.
`modules/alerts.py` fires one de-identified event per session (HMAC tag, level, language, country; never symptoms or names);
external webhooks/email need explicit consent, and location is sent only if the patient shared it.

## API

All JSON; errors are `{"error": {"code", "message"}}` with the message in the user's language. State-changing calls need the
`X-CSRF-Token` returned by `GET /api/bootstrap`.

| Method & path | Purpose |
|---|---|
| `GET /api/bootstrap` | CSRF token, languages, UI strings, consent state, `auth: {required, user}` |
| `POST /api/auth/register`, `/login`, `/logout`, `GET /api/auth/me` | create an account, sign in, sign out; see [Accounts](#accounts) |
| `POST /api/consent` | record consent (required before a session; optional alert / location consent) |
| `POST /api/session` | start a session → greeting |
| `GET` / `DELETE` / `PATCH /api/session/<id>` | read, delete, or change language/country (`"auto"` unlocks) |
| `POST /api/chat` | one turn, JSON `{session_id, text}` or multipart `audio`; also quick replies, skip, assess-now |
| `POST /api/session/<id>/assess` | assess now |
| `POST/GET /api/session/<id>/documents`, `PATCH .../<doc>/findings`, `DELETE .../<doc>` | upload, review, confirm/edit/remove findings |
| `GET /api/history`, `DELETE /api/me/data` | list my consultations; delete everything |
| `GET /api/health` | per-dependency status (no secrets, no PHI) |
| `POST /api/analyze`, `/api/transcribe`, `/api/voice-query` | backward-compatible endpoints from the prototype |

Pages: `/` chat, `/history`, `/summary/<id>` (printable; use the browser's *Save as PDF*).

## Accounts

Sign-in is on by default (`REQUIRE_LOGIN=1`): until someone has an account, every API route except `bootstrap`, `i18n` and `health` answers
`401 login_required`, and the first screen is the sign-in dialog. The login screen always shows the emergency number as a tap-to-call link: **nobody
needs to sign in to call for help.**

- **Where credentials live:** the `users` table of the SQLite database. The **password** is an scrypt hash (salted, memory-hard, never reversible);
  the **e-mail and name** are Fernet-encrypted; the e-mail is found through an HMAC *blind index* whose key is itself stored encrypted in the database, so
  a stolen database file reveals neither addresses nor a way to test guessed ones. Consultations, messages and findings hang off the user id and are encrypted too.
- **Flow:** register (name, e-mail, password ≥ 8 characters, not a very common one) → consent screen → consultation. Signing in on another device shows the same history.
  A guest who registers keeps their consultations (the guest row is upgraded in place).
- **Protection:** per-address rate limit on `/api/auth/*`, plus a per-account lock after 5 failed sign-ins in 15 minutes; wrong e-mail and wrong password give the
  identical answer and take the same time; the cookie session and CSRF token are rotated on every sign-in/out; e-mail and password are never logged and the browser only
  ever receives a masked e-mail (`a***@example.com`).
- **Delete my data** also deletes the account (and frees the e-mail). Idle guest rows are purged after the retention period; accounts are never purged automatically.
- **Not included (yet):** password reset and e-mail verification (they need an e-mail service), multi-factor authentication, account roles/admin.

## Voice conversation

**One tap, then hands-free.** Tap the microphone once. The app listens, sends your answer when you stop talking (about 1.5 s of quiet), speaks the next
question, and opens the microphone again by itself. It stops at the assessment (or an emergency), after two silences in a row, when you tap the microphone or press
Escape, or when you type. It never listens while it is speaking. Menu → *Hands-free voice conversation* turns it off (back to tap-to-start / tap-to-stop).

**Language.** With the server engine Whisper detects the language; if it picks an unsupported one (Urdu for Hindi) the app retries with the supported candidates, and for a very short answer ("yes") it also tries the language already in use and keeps the better transcript. `ASR_LANGID=1` enables an experimental separate identification pass (off by default, untested on a real model). The follow-up questions, the screen and the spoken voice all switch together. If you pick a language yourself it stays fixed. The browser's recognition
cannot detect a language, so the first time it is used the app asks which language you will speak.

**Spoken replies.** The browser's own voice for the language is used when there is one. If there is none, the app can use a *server voice* (`TTS_ENGINE`, needs
`pip install edge-tts` or `gTTS`): those are online services, so the chat tells the patient that the app's own sentence is sent to a voice service (never names, e-mails or
documents), and the menu has *Use an online voice when this device has none*. With neither, replies are text only and the chat says so.

Voice has two recognition engines, and the app picks one for you:

1. **On the server** (Whisper via `faster-whisper` + `ffmpeg`): best for privacy (audio never leaves your server) and gives automatic language detection.
2. **In the browser** (Web Speech API in Chrome, Edge, Safari): used automatically when the server engine is missing or fails (the conversation carries on by itself), or when the user chooses it in the menu
   (*Speech recognition*). It shows the words live while you speak and asks you to confirm them when the browser is unsure. It needs internet, needs to be told the language (see above),
   and **the browser's provider (e.g. Google for Chrome) processes the audio**: the app says so in the chat.

If you see *"Speech recognition is not working on the server"*, check the cause with `APP_DEBUG=1 flask --app app check` or `/api/health`:

| Symptom (health / log) | Fix |
|---|---|
| `faster-whisper is not installed` | `pip install faster-whisper` (it is in `requirements.txt`; the install may have failed) |
| `ffmpeg: false` | install ffmpeg and make sure it is on `PATH` (see above), then restart |
| `whisper model could not be loaded` in the log | the first run **downloads the model** (`small` ≈ 460 MB, `medium` ≈ 1.5 GB) from Hugging Face: you need internet once, and disk space |
| GPU / CUDA / cuDNN errors in the log | nothing to do: the app retries on the CPU (int8) by itself; set `WHISPER_DEVICE=cpu` to skip the attempt |
| words are wrong or *"I could not hear any speech"* | speak closer, check the microphone level; for Indic languages use `WHISPER_MODEL=medium` (or `large-v3`): `small` is noticeably weaker. Quiet recordings are re-tried without the voice-activity filter |

Typing always works.

## Tests

```bash
pip install -r requirements-dev.txt && python -m playwright install chromium      # once
make test         # everything (e2e skip themselves if Chromium is unavailable)
make test-unit    # fast: unit + integration, no browser
make test-e2e     # Playwright: 3 viewports, voice, uploads, emergency, a11y audit, screenshots in tests/e2e/screenshots/
make cov          # line coverage of modules/ (stdlib sys.monitoring; fails under 80 %)
```

666 tests. Highlights: ≥5 synthetic scenarios per language (`tests/fixtures/scenarios.json`, 38 total) run through extraction →
dialogue → risk; the same synthetic lab report generated as PDF, DOCX, PPTX, DOC, PPT, PNG, JPG, skewed and scanned PDF must
yield identical findings; spoofed (extension ≠ content), macro, empty and oversized files must be refused; the log is scanned to prove no PHI is written;
the prototype's `test_pipeline.py` and `test_multilingual.py` are migrated (P04 is re-baselined, see CHANGELOG).
No real patient data exists anywhere in the repo; every fixture is synthetic.

The e2e a11y check is a built-in audit (`tests/e2e/audit.js`: language, title, landmarks, one h1, accessible names, labels, duplicate ids,
44 px targets, WCAG text contrast in light and dark, on chat, result, history and summary) with a self-test proving it catches
violations. To also run **axe-core**, `make fetch-axe` once (needs network) and re-run `make test-e2e`.

## Demo scripts

Type or speak these (any order; no language selection). Expect the chip to switch to the language, replies in that script, and
the result badge as listed. Use "No" / quick replies for follow-ups.

| Language | Say | Expected |
|---|---|---|
| English | *chest pain and sweating, I am 55 years old* | **High** + emergency banner (112) |
| English | *fever, body ache and cough for 4 days, moderate, I am 40 years old* | **Medium**, see a doctor within 24-48 h |
| தமிழ் | *நெஞ்சு வலி இருக்கு, எனக்கு 55 வயது* | **High** (உயர்) + banner in Tamil |
| தமிழ் | *காய்ச்சல் மற்றும் உடல் வலி மற்றும் இருமல் நான்கு நாளாக இருக்கு, மிதமான, எனக்கு 40 வயது* | **Medium** |
| తెలుగు | *ఛాతీ నొప్పి ఉంది, నాకు 55 వయసు* | **High** |
| తెలుగు | *నాకు జలుబు మరియు గొంతు నొప్పి రెండు రోజులుగా ఉంది, తేలికపాటి, నాకు 28 వయసు* | **Low** |
| हिन्दी | *सीने में दर्द है, मैं 55 साल का हूँ* | **High** |
| हिन्दी | *मुझे ज़ुकाम और गले में दर्द दो दिन से है, हल्का, मेरी उम्र 28 साल है* | **Low** |
| ಕನ್ನಡ | *ಎದೆ ನೋವು ಇದೆ, ನನಗೆ 55 ವಯಸ್ಸು* | **High** |
| ಕನ್ನಡ | *ನನಗೆ ಎರಡು ದಿನಗಳಿಂದ ಜ್ವರ ಮತ್ತು ತಲೆನೋವು ಇದೆ* | **Low/Medium**, follow-ups in Kannada |
| മലയാളം | *നെഞ്ചുവേദന ഉണ്ട്, എനിക്ക് 55 വയസ്സ്* | **High** |
| മലയാളം | *എനിക്ക് ജലദോഷവും തൊണ്ടവേദനയും രണ്ട് ദിവസമായി ഉണ്ട്* | **Low** |

**Switching:** say a Tamil sentence, then a Hindi one: the language follows. Tap the chip to lock one.
**Document demo:** after typing *I feel very tired and weak*, upload a lab report (generate a synthetic one with
`python tests/fixtures/make_docs.py`), tick the flagged potassium finding, press *Use selected findings*: the result changes and
the emergency banner appears. Without ticking, nothing changes.
**Voice without Whisper:** run with `APP_DEBUG=1 ASR_ENGINE=mock` and queue a transcript with
`POST /api/_test/transcript` (only exists with the mock engine); this is how the e2e tests drive the mic.

## Adding a language

Data only. Copy `data/languages/en.json` to `data/languages/<code>.json`, translate it (lexicon, UI strings, templates, questions,
`asr_prompt`, `meta` with the script's Unicode ranges and TTS tag), and run `flask --app app check-languages`: it fails if any key
is missing or extra. No Python changes. The browser picks it up from `/api/bootstrap`.

## Security notes

- **Accounts:** scrypt password hashes, encrypted e-mail/name with a blind index, per-account lock-out, rate-limited auth endpoints, rotated sessions (see [Accounts](#accounts)).
- **Cookies:** HttpOnly, SameSite=Lax, Secure when `FORCE_HTTPS=1`. The cookie holds only a signed session (user id, CSRF token, language, consent), never a password.
- **CSRF:** session-bound token in `X-CSRF-Token`, constant-time compare, on every state-changing `/api` call.
- **Headers:** CSP (`script-src 'self'`, `style-src 'self'`: no inline script or style anywhere), `nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`, HSTS when HTTPS, `Cache-Control: no-store` on user data. Verified in a real browser with CSP enforced.
- **Data:** SQLite with **Fernet field-level encryption** (state, messages, findings, summaries) and encrypted uploaded files under random
  names; key rotation supported; retention purge thread; "delete my data" erases rows and files.
- **No PHI in logs:** a test drives every flow and scans the log; third-party loggers that can echo document text are muted.
- **Uploads:** extension + magic-byte checks, size/pixel/zip-ratio caps, macro rejection, never executed; LibreOffice runs with a throw-away profile and a timeout.
- **Prompt injection:** document text is data; instruction-like text is flagged and disables the LLM path for that file; LLM output is schema-validated and values must be grounded in the source text.
- **Rate limiting:** per-IP sliding windows (chat / upload / default).
- **Fail closed:** no keys → no start (outside debug); mock ASR refused outside debug.
- **Secrets:** only in `.env` (git-ignored); `.env.example` lists every option.

## Accessibility

Semantic landmarks and headings, ARIA live regions for replies and the emergency banner (`role="alert"`), full keyboard operation with a
skip link and visible focus, ≥44 px targets, contrast ≥4.5:1 in light and dark, `lang` set on `<html>` and on each message when
the language changes, adjustable text size, `prefers-reduced-motion` respected, mobile-first layout tested at 360×640, 768×1024 and 1440×900,
risk shown as icon **and** text (never colour alone), printable summary.

## Limitations

Please read these; they matter more than the feature list.

**Medical**
- Not a medical device, not validated clinically. Rules, thresholds and advice were written for a prototype and need review by clinicians before any real use.
- Medication negation ("not taking X") is not understood; the engine errs towards escalation.
- Tamil spelled-out numbers are not parsed for age; digits work.
- Emergency numbers are data (`data/countries.json`); only India is marked verified. Re-check before use elsewhere. India is moving to a single number, 112.

**Verified here vs. never executed** (the build sandbox had no network for pip/npm/model downloads)
- Verified by running: all rules/extraction/dialogue/risk logic, all six languages by text, the six document formats (generated locally) with text-layer and
  English OCR, the API, security headers/cookies/CSRF, encryption and deletion, 62 browser tests in real Chromium incl. fake-microphone recording, sign-in/registration/sign-out, uploads,
  emergency banner, three viewports and a contrast/label/target audit.
- **Never executed:** the browser's *real* speech-recognition engine (the fallback is tested against a scripted stand-in); `faster-whisper` and any Whisper model (tested against a fake model and the mock engine); `rapidfuzz` (a pure-Python fallback with the same scale is used and tested);
  a real Gemini call (tested with mocked HTTP); Tesseract **Indic** language packs (only `eng` existed, so Tamil/Telugu/Hindi/Kannada/Malayalam OCR is unproven);
  **axe-core** (a built-in audit is used); Indic **glyph rendering** (no Indic fonts in the sandbox, so Indic screenshots show the layout but not the shaping).
- `requirements.txt` pins `faster-whisper`, `rapidfuzz`, `gunicorn`, `waitress` to released versions I could not install here; if a pin fails, loosen it.
- Coverage of `modules/` measured with an offline tool: ~94 % lines (lowest: `fuzzy.py`, whose rapidfuzz branch could not run).

**Language**
- All translations (UI, templates, questions, lexicons) were written by me, not by native-speaker clinicians. **They need native review**, especially the safety templates.
- Whisper accuracy on Indic languages varies by model size and accent; the confirm-transcript step exists for that reason.
- Browser TTS depends on installed voices. If none exists for a language, the optional server voice (edge-tts / gTTS, online) is used when installed; otherwise the user is told and text is shown.
  **The server voices were never run here** (no network to install them or reach the services): the code path is tested against a scripted engine, and the voice names
  (`ta-IN-PallaviNeural` etc.) are from the vendors' published lists. edge-tts in particular depends on an unofficial endpoint that changes; keep it up to date.
- Hands-free mode was tested in Chromium against a scripted microphone and scripted speech services, not against real Whisper or a real person in a noisy room. The end-of-speech
  threshold adapts to the room but has never been tuned on real recordings; if it cuts you off or waits too long, the two timings are `silenceMs` / `noSpeechMs` in `static/js/chat.js`.

**Engineering**
- The rate limiter and per-session locks are in-process: run one worker process, or put a shared limiter (Redis) in front when scaling out.
- SQLite is fine for a prototype; use a server database for multi-node deployments.
- Accounts have no password reset or e-mail verification yet (they need an e-mail service). Until then a forgotten password means a new account; the old data expires with the retention period.
- Browser speech recognition (fallback) sends audio to the browser vendor; use the server engine where that is not acceptable.

## Docker

```bash
docker build -t voice-health-ai .
docker run --rm -p 8000:8000 --env-file .env -v vh-data:/app/instance voice-health-ai     # .env must hold SECRET_KEY and ENCRYPTION_KEY
```
The image installs ffmpeg, Tesseract with all six language packs, LibreOffice and Noto fonts. (The Dockerfile was written but **not built** in the sandbox.)

## Licence & provenance
Refactor and extension of the "voice_health_ai_multilingual_voice_output_fixed" prototype. See [CHANGELOG.md](CHANGELOG.md) and [PLAN.md](PLAN.md).


### Cross-browser voice output (Chrome and Microsoft Edge)

The application prefers server-generated speech when `TTS_ENGINE=auto` and a server TTS engine is installed.
This keeps the voice output independent of the voices installed in the user's browser. The server uses
Microsoft Edge neural voices for English, Hindi, Tamil, Telugu, Kannada and Malayalam, and attempts
Google TTS as a fallback if the Edge TTS request fails. Install both packages with `pip install -r
requirements.txt`. Internet access is required for server-generated speech. If both online engines are
unavailable, the app falls back to a matching browser voice when one exists; otherwise it displays text.
