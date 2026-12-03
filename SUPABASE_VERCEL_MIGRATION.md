# Supabase + Vercel migration notes

This build adds a PostgreSQL backend (via `psycopg` 3) and encrypted Supabase Storage support while retaining SQLite for local development and existing unit tests.

## Vercel environment variables

Set these for Production (and Preview/Development if used):

- `DATABASE_URL`: Supabase **Transaction Pooler** connection string (port `6543`), including `sslmode=require` if the dashboard provides it.
- `SUPABASE_URL`: Project URL, e.g. `https://<project-ref>.supabase.co`.
- `SUPABASE_SERVICE_ROLE_KEY`: backend-only `sb_secret_...` key. Never expose it in browser code or commit it.
- `SUPABASE_STORAGE_BUCKET`: `nivaran-documents` (private bucket).
- Keep the existing `SECRET_KEY` and `ENCRYPTION_KEY` values unchanged.

The app creates its PostgreSQL tables and indexes at startup. Do not add a second copy of the tables manually. The service-role key bypasses Storage RLS, so the Flask backend must remain the only caller and must enforce the existing authenticated user/session ownership checks.

## Important migration caveats

1. This change does **not** automatically import a local SQLite database. If you have a local `instance/voice_health.db` and its encrypted uploads, preserve a backup before switching. A dedicated export/import must copy the existing `meta` row and encrypted columns verbatim, as well as user/session/message/document IDs; otherwise account passwords or encrypted records may become unreadable.
2. Files uploaded after switching are Fernet-encrypted before being sent to the private bucket. Existing local upload files are not automatically moved.
3. Vercel serverless instances do not provide durable local disk. PostgreSQL and Supabase Storage are used when the corresponding variables are present.
4. In-memory login throttling/rate limiting remains process-local in this build; use a shared rate-limit service or database-backed limiter before treating it as production-hardened against distributed abuse.
5. The document OCR worker currently uses a thread pool. Serverless execution may stop background work after the response; move document extraction to a durable queue/worker before relying on asynchronous OCR in production.
6. Tesseract, LibreOffice, and large Faster-Whisper model assets may not be available in the Vercel Python runtime. Validate voice/OCR features separately; database persistence alone does not guarantee these binaries/models are deployed.
7. The Vercel function size may still exceed the plan/runtime limit due to NumPy, OpenCV, Faster-Whisper and related native packages. The `maxLambdaSize` setting cannot override Vercel's account limits.

## First deployment smoke test

After installing dependencies and deploying, check `/api/health` (or the health endpoint documented by the app). Confirm the database status is healthy, register a disposable test account, create a consultation, refresh, and confirm history remains. Then upload a small supported PDF and verify it appears in the private bucket. Do not test with real patient records until privacy, retention, access controls and worker execution have been validated.
