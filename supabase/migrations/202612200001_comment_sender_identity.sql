ALTER TABLE comments
    ADD COLUMN IF NOT EXISTS commenter_id TEXT,
    ADD COLUMN IF NOT EXISTS commenter_username TEXT;

CREATE INDEX IF NOT EXISTS comments_commenter_id_idx ON comments(commenter_id, source_timestamp DESC);
