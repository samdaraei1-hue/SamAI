-- Review and apply manually during an approved Production rollout.
-- Move the existing runtime schema checks into this one-time migration.
ALTER TABLE public.comments ADD COLUMN IF NOT EXISTS source_timestamp TEXT;
ALTER TABLE public.comments ADD COLUMN IF NOT EXISTS parent_comment_id TEXT;
ALTER TABLE public.comments ADD COLUMN IF NOT EXISTS thread_context TEXT NOT NULL DEFAULT '';

-- Process up to the requested backlog batch; provider quotas/circuit breakers
-- remain the actual stop conditions rather than the old 20-publication cap.
INSERT INTO public.settings(key, value) VALUES
  ('max_replies_cycle', '400'),
  ('max_publications_day', '6400'),
  ('max_requests_day', '0'),
  ('max_tokens_day', '0'),
  ('comment_cutoff_date', '"2026-11-29"')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;

CREATE TABLE IF NOT EXISTS public.meta_api_events (
  id BIGSERIAL PRIMARY KEY,
  method TEXT NOT NULL,
  endpoint TEXT NOT NULL,
  http_status INTEGER,
  error_type TEXT,
  error_code INTEGER,
  error_subcode INTEGER,
  error_message TEXT,
  fbtrace_id TEXT,
  usage_headers TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS meta_api_events_created_idx
  ON public.meta_api_events(created_at DESC);

CREATE TABLE IF NOT EXISTS public.webhook_events (
  comment_id TEXT PRIMARY KEY,
  media_id TEXT NOT NULL,
  parent_comment_id TEXT,
  text TEXT NOT NULL DEFAULT '',
  event_timestamp TEXT,
  state TEXT NOT NULL DEFAULT 'received',
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  error TEXT
);
CREATE INDEX IF NOT EXISTS webhook_events_state_idx
  ON public.webhook_events(state, created_at);

CREATE TABLE IF NOT EXISTS public.worker_locks (
  name TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  lease_until TEXT NOT NULL
);


-- These tables contain comment content and provider diagnostics; no browser role may read them.
ALTER TABLE public.meta_api_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.webhook_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.worker_locks ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.meta_api_events, public.webhook_events, public.worker_locks FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.meta_api_events, public.webhook_events, public.worker_locks TO service_role;
REVOKE ALL ON SEQUENCE public.meta_api_events_id_seq FROM anon, authenticated;
GRANT ALL ON SEQUENCE public.meta_api_events_id_seq TO service_role;

-- The existing dashboard uses the server-side PostgreSQL connection, not PostgREST.
-- Close direct browser access to all existing SamAI tables as well.
DO $$
DECLARE table_name TEXT;
BEGIN
  FOREACH table_name IN ARRAY ARRAY['media','comments','usage','corrections','settings'] LOOP
    IF to_regclass('public.' || table_name) IS NOT NULL THEN
      EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', table_name);
      EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, anon, authenticated', table_name);
      EXECUTE format('GRANT ALL ON TABLE public.%I TO service_role', table_name);
    END IF;
  END LOOP;
END
$$;
