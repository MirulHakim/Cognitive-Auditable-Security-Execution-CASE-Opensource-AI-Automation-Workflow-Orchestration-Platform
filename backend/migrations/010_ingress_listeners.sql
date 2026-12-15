-- CASE — Durable ingress listener cursors
-- 010: one row per (operator, channel) recording how far the intake worker has
-- read. Telegram stores the next update offset; Gmail stores the last IMAP UID.
-- A restart resumes from the saved cursor, so old messages are never re-triggered.
--
-- No message content or sender identifier is stored here — only the cursor.
-- Run as case_owner (src/storage/migrate.py); case_app receives the grant below.

CREATE TABLE IF NOT EXISTS ingress_listener_cursors (
    operator_id  TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    channel      TEXT NOT NULL CHECK (channel IN ('TELEGRAM', 'GMAIL')),
    cursor_value BIGINT NOT NULL DEFAULT 0 CHECK (cursor_value >= 0),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ingress_listener_cursors_pkey PRIMARY KEY (operator_id, channel)
);

CREATE INDEX IF NOT EXISTS idx_ingress_listener_cursors_channel
    ON ingress_listener_cursors (channel, updated_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON ingress_listener_cursors TO case_app';
    END IF;
END $$;