-- Keep Supabase Cron execution history for the most recent 7 days.
-- Run once in Supabase SQL Editor. This creates/replaces one daily cleanup job.
-- It does not delete SamAI comments, replies, secrets, or application data.
SELECT cron.schedule(
  'samai-cron-history-cleanup',
  '15 3 * * *',
  $$DELETE FROM cron.job_run_details
    WHERE end_time < now() - interval '7 days'$$
);
