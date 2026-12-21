# SamAI: controlled production rollout

## Runtime and volume

Supabase Cron is the only scheduler. Two alternating Cron entries produce one dispatch every 90 minutes; there is no comment-worker schedule in GitHub or Vercel. Supabase Cron dispatches the GitHub Actions Python worker because the AI pipeline is Python. GitHub concurrency and a PostgreSQL advisory lock prevent overlapping cycles.

Installing the Cron SQL queues one immediate catch-up run, then the recurring 90-minute schedule handles the remaining queue. Routine runs process signed webhook events and check only the newest 10 Reels for comments; the Reel count is configurable from dashboard settings (0?50). A catch-up/reconcile operation performs a bounded full media scan. Each run processes up to 400 queued items. Up to 400 is a ceiling per cycle, not a promise: Gemini quota, Meta rate limits, security errors, the emergency stop, and existing reply checks can pause or defer work. Deferred items stay in the database for a later run. The job timeout is 6 hours. Only the owner can enable/disable the workflow or set the database emergency stop.

## Required settings before rollout

Configure GitHub Actions secrets: `DATABASE_URL` and `SAMAI_CREDENTIALS_MASTER_KEY`. The latter must match the key configured in Vercel. Once encrypted credentials are saved from the dashboard, GitHub workers read them from the existing Supabase settings table; individual provider keys can remain as environment fallbacks during migration. The database URL must point to the existing Supabase project. The scheduler reads the existing `samai_github_dispatch_token` from Supabase Vault. Set the token's GitHub repository permission to dispatch this workflow only. Do not put credentials in SQL source, logs, or Git.

Apply `supabase/migrations/202611300001_samai_safety.sql` once to the existing database, after taking a backup. This migration adds safety/diagnostic tables and access policies; it does not drop existing tables or comments. Verify the migration against the live schema first. Then enable the GitHub workflow and run `python install_supabase_cron.py` once from a trusted environment with the existing Supabase `DATABASE_URL`. The installer replaces the known 20-minute dispatcher, creates the 90-minute schedule and daily 7-day Cron-history cleanup, and dispatches one bounded catch-up run. It does not reset the database or change tokens.

Keep the existing SamAI reply prompt and ThinkTank stages. Do not use another worker or Vercel Cron. A failure in the Meta security circuit intentionally stops replies until manually reviewed and resumed.

## Data cleanup and backups

Cleanup is deliberately limited to old operational telemetry (`usage`, Meta diagnostics, terminal webhook receipts) after 30 days and Supabase Cron execution history after 7 days. It preserves comments, media, thread context, reply deduplication records, settings, and creator tone corrections. It does not remove Storage objects or reset the Supabase project. The 700?900 KB cannot safely be targeted by size alone; inspect table-level contents first. The supplied usage screenshots identify the large network egress as Shared Pooler Egress, not database storage. A cleanup of small log tables will not erase already-counted egress from the billing cycle.

The separate GitHub backup workflow runs daily, encrypts a logical database dump, and retains it for 7 days. Configure `SUPABASE_BACKUP_DB_URL` and `BACKUP_ENCRYPTION_KEY` repository secrets. Keep the decryption key outside GitHub too. Supabase Storage objects are not included in this database dump and require a separate backup if they matter.

## Reply schedule and monitoring

The alternating cron expressions are `0 0,3,6,9,12,15,18,21 * * *` and `30 1,4,7,10,13,16,19,22 * * *` (UTC), which together are exactly 90 minutes apart. Verify both appear in Supabase Cron and inspect GitHub Actions run summaries, queue counts, and the protected Meta diagnostic table. A GitHub dispatch response `422` means the workflow is disabled or invalid; `401/403` points to the Vault dispatch token. A successful Cron row only proves dispatch SQL ran, not that the worker completed.

No production change is made by editing these local files. Applying the migration, enabling Actions, and running the installer are separate production operations.
