# Voice Health AI v2 — Implementation Plan

Upgrade of the existing Flask prototype into a multilingual, context-aware,
preliminary-triage assistant. **It never diagnoses or prescribes.** Everything below
is a refactor/extension of the original modules, not a rewrite.

## 0. Environment constraints and decisions (read first)

The build sandbox had **no access to PyPI, npm, HuggingFace or raw.githubusercontent.com**.
So I could not install `SQLAlchemy`, `Flask-Limiter`, `Flask-WTF`, `rapidfuzz`,
`faster-whisper`, `google-genai`, `axe-core`, the Whisper weights, or the Indic Tesseract
language packs. Available and used for real verification: Flask, cryptography, pdfplumber,
pypdfium2, python-docx, python-pptx, Pillow, OpenCV, pytesseract + Tesseract (English only),
LibreOffice, ffmpeg, Playwright + Chromium, pytest.

Rule I followed: **do not ship code paths I cannot execute without saying so.**

| Spec item | Decision | Why |
|---|---|---|
| SQLAlchemy | stdlib `sqlite3` behind `modules/storage.py` (parameterised SQL, FK cascade, WAL) | cannot run SQLAlchemy here; schema is 4 tables, so the ORM adds little |
| Flask-Limiter | in-process sliding-window limiter in `modules/security.py` | same; documented as single-process (use Redis-backed limiter when scaling) |
| Flask-WTF CSRF | session-bound token + `X-CSRF-Token` header, constant-time compare | same |
| rapidfuzz | `modules/fuzzy.py` uses rapidfuzz **if installed**, else a pure-python Levenshtein with identical 0-100 scale | both paths tested (rapidfuzz path only by API contract) |
| faster-whisper | real adapter written to its documented API; logic tested against a **fake `WhisperModel`**; `ASR_ENGINE=mock` for e2e | no weights/package here → **real Whisper never executed** |
| google-genai SDK | direct REST (`generateContent`) via `requests`, retries + timeouts + circuit breaker; tested with mocked HTTP | fewer deps; real API never called |
| Tesseract Indic packs | requested languages are intersected with `pytesseract.get_languages()`; user gets a notice for missing packs | only `eng` installed here → Indic OCR **not executed** |
| axe-core | built-in Playwright a11y audit (names, labels, landmarks, contrast, targets, lang, focus) always runs; real axe-core test runs when `tests/e2e/vendor/axe.min.js` is present (`make fetch-axe`) | axe not installable here |
| PDF summary | printable HTML (`/summary/<id>`) → browser "Save as PDF" | reportlab cannot shape Indic conjuncts; browser can |
| Translations | authored by me for all 5 Indic languages | **must be reviewed by native speakers/clinicians before real use** |

## 1. Architecture

```
 browser (mic/text/upload, TTS)                      ┌───────────── data/ (no code changes to extend) ────────────┐
        │  JSON + multipart, CSRF header             │ languages/<code>.json  lexicon, UI, safety templates, Qs   │
        ▼                                            │ risk_rules.json       weights, red flags, combos, mods     │
 blueprints/api.py ── security.py (CSRF, limiter,    │ question_bank.json    clusters → questions + slot effects  │
        │             headers, redaction, Fernet)    │ knowledge/*.json      curated triage guidance + sources    │
        ▼                                            │ lab_ranges.json, countries.json                            │
 services (modules/)                                 └────────────────────────────────────────────────────────────┘
  asr.py ─ preprocess(ffmpeg) → engine(whisper|mock|gemini) → correction(fuzzy) → confidence
  language.py ─ script ranges → romanised lexicon → (LLM) ; session language state
  extraction.py ─ rules (always) ∪ LLM (optional) → symptoms/negations/slots ; answer parsers
  dialogue.py ─ facts, question selection (one at a time, never repeats), corrections, stop rules
  risk.py ─ deterministic engine (+LLM 2nd opinion, final = max) → level/score/factors/confidence
  guidance.py ─ static safety templates + KB retrieval + optional LLM prose (+script self-check)
  documents.py ─ validate → decrypt → extract (PDF/DOC/DOCX) → structured findings
  alerts.py ─ Notifier interface (log default; webhook/email behind consent)
  llm.py ─ Gemini REST client, retry/backoff, JSON-schema validation, language check
  storage.py ─ sqlite3, field-level Fernet, retention purge, delete-my-data
```

Fallback chain (each step logged without PHI, shown to the user only as a small status note):
LLM down → rules + static templates + question bank · Whisper low-confidence → editable transcript ·
OCR fail → named file error, continue with symptoms · mic denied → text input · TTS missing → text only.

## 2. Data model (SQLite, sensitive columns Fernet-encrypted `*_enc`)

* `users(id, created_at, last_seen)` – anonymous, cookie-bound.
* `sessions(id, user_id→users, created_at, updated_at, expires_at, status, language, state_enc, summary_enc)`
  – `state_enc` = JSON facts/asked/answers/assessment; `summary_enc` = level + headline for history.
* `messages(id, session_id→sessions, ts, role, content_enc)`
* `documents(id, session_id, user_id, created_at, status, mime, size, path, filename_enc, findings_enc, error_enc)`
  – file on disk is a random name, Fernet-encrypted.
* All FKs `ON DELETE CASCADE`; `purge_expired()` and `delete_user_data()` remove rows **and** files.

## 3. API contract (all state-changing routes require `X-CSRF-Token`)

| Route | Purpose |
|---|---|
| `GET /api/bootstrap` | csrf token, limits, languages (+UI strings for default), countries |
| `GET /api/i18n/<lang>` | UI string bundle for a language |
| `POST /api/session` | create session → greeting in detected/hinted language |
| `POST /api/chat` | JSON `{session_id,text,...}` or multipart `audio` → transcript, detected language, next question **or** assessment |
| `GET /api/session/<id>` | state (messages, facts, docs, assessment) |
| `DELETE /api/session/<id>` | delete one consultation + its files |
| `POST /api/session/<id>/assess` | force assessment now / recompute after findings change |
| `POST /api/session/<id>/documents` | upload (validated) → extracted findings |
| `GET /api/session/<id>/documents` · `DELETE …/<doc>` · `PATCH …/<doc>/findings` | list / remove / confirm-edit-remove findings |
| `GET /api/history` · `DELETE /api/me/data` | my consultations · delete everything of mine |
| `GET /api/health` | per-dependency status |
| `POST /api/analyze` · `POST /api/transcribe` | stateless wrappers kept for compatibility |
| `GET /`, `/history`, `/summary/<id>` | pages |

Chat response: `{transcript, transcript_confidence, needs_confirmation, language{code,confidence,source,changed},
reply{type:question|assessment|emergency|confirm_transcript|clarify, text, question, quick_replies},
assessment|null, notes[]}`.

## 4. Safety invariants (each has a test)

1. Red flags come from deterministic rules; the LLM can add but never remove them.
2. `final_level = max(rule_level, llm_level)`; disagreements logged (no PHI).
3. Missing/uncertain info → escalate, never downplay.
4. Safety text (disclaimer, emergency, level labels) is static and human-reviewed-in-principle; LLM prose is
   script-checked and replaced by templates if it fails.
5. No diagnosis/prescription wording: generated text is scanned for dose patterns / “you have <disease>”.
6. Document text is data, never instructions (delimited, schema-validated output only).
7. No PHI in logs.

## 5. Test plan

* **unit** – language detection (6 scripts, romanised, code-mixed), extraction per language, negation/corrections,
  fuzzy correction, ASR logic with fake model, audio preprocessing with ffmpeg, dialogue (no repeats, slots,
  max-turn, red-flag interrupt), risk (levels, combos, modifiers, never-below invariant), documents
  (PDF/DOC/DOCX + spoofed/oversize), crypto, i18n completeness + script check, security.
* **integration** – full chat flow per language (LLM mocked and disabled), upload→risk change, error paths, privacy
  (log scan, delete-my-data), CSRF/rate limit/headers.
* **e2e** (Playwright/Chromium) – text chat, mock-audio chat, upload, emergency banner, language switching,
  keyboard-only, a11y audit at 360×640, 768×1024, 1440×900 with screenshots.
* Fixtures: ≥5 synthetic scenarios per language (low/medium/high), synthetic lab reports in all formats.
* Target ≥80 % coverage on `modules/` (coverage.py is not installable here; measured with stdlib `trace`-based
  script if `pytest-cov` is missing — see README).
