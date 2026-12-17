-- Private owner inbox for Instagram DMs and automated audio-send status.
CREATE TABLE IF NOT EXISTS public.direct_messages (
  id TEXT PRIMARY KEY,
  sender_id TEXT NOT NULL,
  recipient_id TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  attachments TEXT NOT NULL DEFAULT '[]',
  event_timestamp TEXT,
  status TEXT NOT NULL DEFAULT 'received',
  reply TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS direct_messages_created_idx
  ON public.direct_messages(created_at DESC);

ALTER TABLE public.direct_messages ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.direct_messages FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.direct_messages TO service_role;
