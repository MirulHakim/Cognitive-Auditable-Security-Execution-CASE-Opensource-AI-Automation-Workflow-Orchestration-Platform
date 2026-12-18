-- CASE — persistent Telegram/ingress clarification context
-- 024: bounded, expiring pending-request context so a clarification continues
-- after a backend restart.  This is not audit data: no audit rows are written,
-- and the raw sender is represented only by a SHA-256 digest.  The dispatcher
-- keeps at most 1000 rows per workspace and purges expired rows on write.
--
-- Run as case_owner (src/storage/migrate.py); case_app receives the grant at
-- the bottom of this file.

CREATE TABLE IF NOT EXISTS ingress_clarifications (
    workspace_id UUID NOT NULL,
    operator_id  TEXT NOT NULL CHECK (btrim(operator_id) <> ''),
    channel      TEXT NOT NULL CHECK (channel IN ('TELEGRAM', 'GMAIL')),
    sender_hash  TEXT NOT NULL CHECK (sender_hash ~ '^[0-9a-f]{64}$'),
    origin_ref   TEXT NOT NULL,
    request_text TEXT NOT NULL CHECK (length(request_text) <= 20000),
    question     TEXT NOT NULL CHECK (btrim(question) <> '' AND length(question) <= 2000),
    attachments  JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, operator_id, channel, sender_hash)
);

CREATE INDEX IF NOT EXISTS idx_ingress_clarifications_expiry
    ON ingress_clarifications (expires_at);

CREATE INDEX IF NOT EXISTS idx_ingress_clarifications_workspace_recent
    ON ingress_clarifications (workspace_id, updated_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON ingress_clarifications TO case_app';
    END IF;
END $$;
