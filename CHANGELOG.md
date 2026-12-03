# Changelog

## 2.2.1 -- recognition regression fix

- The separate language-identification pass added in 2.2.0 is now **opt-in** (`ASR_LANGID=1`): it ran without the voice-activity filter and forced a medical prompt, which I could not test on a real
  Whisper model and which may have lowered accuracy. The default is Whisper's own detection again (as in 2.1); the "short answer leans on the current language" rule now works on that pass.
- New `STT_DEFAULT` (`auto` | `server` | `browser`): which engine the microphone uses until the user chooses. With a working server engine, *Automatic* uses Whisper, which on the `small` model is much
  weaker for Indian languages than the browser's recognition most people used before.
- `WHISPER_MODEL` guidance: `medium` or `large-v3-turbo` for Tamil/Telugu/Malayalam.

## 2.2.0 -- hands-free voice, automatic language switching, spoken replies in Indian languages

### Fixed
- **The first reply after an automatic language switch was spoken with the old language's voice** (the voice was chosen before the new language had finished loading), so Tamil/Telugu/Hindi
  replies were silent or garbled. The voice now follows the detected language immediately, and the screen texts load before anything is shown or spoken.
- **Follow-up questions in English after a spoken answer in an Indian language.** Browser speech recognition was always started in the screen language, so Tamil speech was recognised
  as English text. The first use now asks which language will be spoken; with the server engine see below.
- Long replies are spoken sentence by sentence (some browser voices cut off long utterances); a stuck `onend` can no longer hang a conversation.

### Added
- **Hands-free voice conversation** (menu setting, on by default): tap the microphone once; it listens, detects the end of your sentence (`static/js/vad.js`), speaks the next question and listens again,
  until the assessment. Stops on assessment/emergency, two silences, a tap, Escape or typing. Never listens while speaking. A status line shows listening / speaking / thinking.
- **Server voice** (`modules/tts.py`, `POST /api/tts`, `TTS_ENGINE`): speaks Tamil, Telugu, Hindi, Kannada, Malayalam and English when the device has no voice. Optional `edge-tts` / `gTTS`; cached; rate-limited;
  patient-controlled; disclosed in the chat. `/api/health` and `flask check` report it.
- **Language identification restricted to the six supported languages** with a head start for the current language on very short clips and a two-candidate decode when ambiguous.
- Browser-recognition fallback now continues the hands-free conversation by itself when the server engine fails mid-conversation.

### Tests
- 47 new tests (666 in total): language identification, TTS service and endpoint, spoken-language integration, 12 browser tests (one-tap conversation to assessment, no overlap of speaking and listening, Tamil/Hindi voices,
  pause/Escape/typing, silence, setting off, server voice, online-voice switch).

## 2.1.0 -- accounts and a more robust voice path

### Added
- **User accounts stored in the database.** Register / sign in / sign out (`/api/auth/*`), shown as the first screen and **required by default** (`REQUIRE_LOGIN=1`;
  `0` allows anonymous guests). scrypt password hashes; e-mail and name Fernet-encrypted with an HMAC blind index (key stored encrypted in the DB); per-address rate
  limit and per-account lock-out; session + CSRF rotation; a guest's consultations are kept on registration; "Delete my data" also deletes the account;
  sign-out and "signed in as" in the menu; history/summary pages redirect to sign-in. The login screen keeps a tap-to-call emergency number and a language selector.
  Older databases are migrated in place (new `users` columns + `meta` table).
- **Browser speech recognition fallback** (Web Speech API): used automatically when the server engine is missing/failing, or by choice in the menu; live interim text,
  editable transcript when the browser is unsure, specific messages for no-speech / network / denied / unsupported. The chat tells the user that the browser's provider
  processes the audio.
- **Truthful voice errors:** a missing engine / ffmpeg / failed model (HTTP 503, `fallback: "browser"`) is no longer reported as "could not understand the audio", and a silent
  recording no longer says "too short".

### Changed
- Whisper now **falls back from GPU to CPU/int8** by itself (start-up or transcription failures), retries a recording **without the VAD filter** when VAD found no speech
  (quiet microphones), and uses a more permissive VAD threshold (0.45 → 0.35). Guidance to use `WHISPER_MODEL=medium`/`large-v3` for Indic languages.
- 40 new UI strings in all six languages (native review still needed).

### Tests
- ~600 tests (was 546): accounts (unit + HTTP + browser), login layout/a11y/CSP, Whisper fallbacks, voice-fallback flows with a scripted speech-recognition stub.

## 2.0.0 -- multilingual, context-aware triage (refactor/extension of the prototype)

### Added
- **Languages:** English, Tamil, Telugu, Hindi, Kannada, Malayalam as *data* (`data/languages/<code>.json`); `flask check-languages` enforces the schema.
- **Automatic language detection** for text (Unicode script ranges, romanised/code-mixed fallback) and speech (Whisper language + probability, re-transcribe on low
  confidence); per-session sticky language, one-tap override, no dropdown.
- **ASR pipeline:** ffmpeg normalisation (16 kHz mono, trim), length checks, beam 5 + VAD + per-language medical prompt, fuzzy correction against the symptom
  dictionary, confidence score, editable transcript on low confidence, optional Gemini STT, mock engine for tests.
- **Dialogue engine:** server-side session state; symptom-specific question bank (+ optional LLM extras); one question at a time, never repeated; max 6 turns,
  skip / assess-now; red flags interrupt; corrections and negations.
- **Risk engine:** deterministic, explainable rules (`data/risk_rules.json`), uncertainty escalation, "what would change the result", optional LLM second opinion
  (final = max), localized guidance, India 112/108, never diagnoses or prescribes.
- **Documents:** PDF, DOC, DOCX, PPT, PPTX, JPG, JPEG, PNG; extension + magic-byte validation, 10 MB cap, random encrypted storage; text extraction with OCR fallback;
  structured labs/meds/allergies/diagnoses that are never invented; reference-range flagging; user review (confirm/edit/remove) and **only confirmed findings influence risk**;
  prompt-injection handling; real citations only.
- **Security:** HttpOnly/SameSite/Secure cookies, CSRF, rate limiting, CSP without inline code, nosniff, frame denial, HSTS; Fernet field-level encryption with key rotation;
  retention purge; "delete my data"; PHI-free logs; fail-closed startup; consent screen.
- **Emergency:** localized banner with tap-to-call, hospital maps link, spoken; pluggable consent-gated alerts (`log` / `webhook` / `email`), de-identified.
- **UI:** mobile-first chat, large mic with live waveform + timer, drag-and-drop/camera upload with progress, results card with icon+text risk badge, history page, printable summary,
  light/dark, text size, TTS voice picker with notice, WCAG 2.1 AA work (see README).
- **Operations:** `/api/health` per dependency, degraded-mode fallbacks, `Dockerfile`, `Makefile`, `scripts/generate_keys.py`, `.env.example`, pinned requirements.
- **Tests:** 546 tests (unit, integration, Playwright e2e at 3 viewports with screenshots and an a11y audit), offline coverage tool (`make cov`, ~94 % of `modules/`).

### Changed
- Prototype modules (`ai_engine`, `risk_assessment`, `guidance`, ...) were refactored into `modules/{language,asr,dialogue,extraction,risk,documents,guidance,alerts,security,storage,llm}.py`.
  The old endpoints `/api/analyze`, `/api/transcribe`, `/api/voice-query` still work.
- **Test baseline P04** (moderate abdominal pain + vomiting since yesterday, no red flag) moved **High → Medium**: the prototype had only two thresholds; the new engine reserves *High*
  for red flags / high score and treats this as "see a doctor within 24-48 h". The test records the override explicitly.
- The mental-health helpline (14416) is shown **only for mental-health emergencies**, not for e.g. chest pain.

### Fixed
- Tamil / Malayalam inflected symptom words (காய்ச்சல் + உம் → காய்ச்சலும், "fever and") were not recognised: the stemmer now drops a final pulli/virama.
- Dictionary errors found while testing (e.g. Kannada ಜಲದೋಷ) and missing romanised keys.
- **Delete confirmation never fired** in the UI (the dialog's "yes" was read from an empty `returnValue`); now explicit, with the safe choice focused.
- History header wrapped badly at 360 px; the new-consultation button now collapses to its icon (text kept for screen readers).

### Known limitations
See README → *Limitations*: no real Whisper / Indic-OCR / Gemini / axe-core run in the build sandbox, translations need native clinical review,
medication negation and Tamil number words unsupported, single-process rate limiter.
