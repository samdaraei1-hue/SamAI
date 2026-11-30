# SamAI

SamAI drafts Instagram comment replies with a two-stage Persian ThinkTank: a drafting team followed by an independent critic. Existing prompts, creator voice, thread context, cutoff date, and duplicate-reply checks are retained.

## Runtime design

Supabase is the only scheduler and source of shared queue/control state. Its Cron dispatches one GitHub Actions Python worker every 90 minutes; GitHub has no separate worker schedule, and Vercel does not run a comment worker. Two alternating Supabase Cron entries implement the 90-minute interval. Concurrency controls and a database advisory lock prevent overlapping runs.

Routine runs process comments delivered by verified Instagram webhooks and reconcile only the newest 10 Reels. The Reels limit is configurable in dashboard settings (0?50). Each run can process up to 400 eligible items, including replies to existing comments. A one-time catch-up scans media to recover the existing backlog; full scans remain available through manual reconciliation. Meta security/rate-limit circuits, Gemini quota, and the emergency stop take precedence. Unprocessed work stays queued. The dashboard does not poll the database in the background.

Meta webhooks deliver new comments on supported media into the queue. Meta currently documents that Reels are not supported by comment webhooks, so routine runs separately reconcile only the newest 10 Reels. The dashboard setting can adjust this count. A full media scan remains available for one-time catch-up or manual repair.

## Database retention and backups

Automatic cleanup removes only old usage/API diagnostics and terminal webhook receipts. It preserves comments, media, reply history, thread context, and creator corrections. Do not truncate or recreate the Supabase project. The separate encrypted backup workflow needs GitHub secrets `SUPABASE_BACKUP_DB_URL` and `BACKUP_ENCRYPTION_KEY`; database dumps do not include Storage objects.

## Local development

1. Copy `.env.example` to `.env` and configure local secrets.
2. Keep `DRY_RUN=true` and `AUTO_PUBLISH=false` during local development.
3. Run `python -m uvicorn dashboard:app --host 127.0.0.1 --port 8000`.
4. Tests use mocked Meta/Gemini responses and temporary SQLite databases; they do not publish comments.

## Production setup

See [DEPLOY_GITHUB_SUPABASE.md](DEPLOY_GITHUB_SUPABASE.md). Production setup is intentionally separate from local changes: no workflow, Supabase Cron, token, or live Instagram reply is changed by this repository audit alone.
