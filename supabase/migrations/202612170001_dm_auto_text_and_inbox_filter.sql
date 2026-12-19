-- Historical compatibility field; DM processing is controlled per sender and no longer classifies inbox folders.
ALTER TABLE public.direct_messages
  ADD COLUMN IF NOT EXISTS inbox_category TEXT;

CREATE INDEX IF NOT EXISTS direct_messages_sender_reply_idx
  ON public.direct_messages(sender_id, status);
