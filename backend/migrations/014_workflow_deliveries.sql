-- CASE — durable delivery ledger (Task 6)
-- 014: one row per intended external delivery, claimed before sending.
--
-- A row is created before the provider call and has a stable delivery id, so a
-- crash can never hide that a delivery was intended. `status` distinguishes
-- PENDING (safe to attempt), ATTEMPTING (one worker owns it), DELIVERED,
-- FAILED (definite) and UNCERTAIN (the provider may have accepted it; it is
-- never resent automatically). `attempts` is incremented atomically by the
-- claim, so two workers cannot send the same delivery.

CREATE TABLE IF NOT EXISTS workflow_deliveries (
    delivery_id     UUID PRIMARY KEY,
    instance_id     UUID NOT NULL REFERENCES workflow_instances(instance_id) ON DELETE CASCADE,
    step_id         TEXT NOT NULL,
    provider        TEXT NOT NULL CHECK (provider IN ('gmail', 'telegram')),
    recipient       TEXT NOT NULL DEFAULT '',
    subject         TEXT NOT NULL DEFAULT '',
    body            TEXT NOT NULL DEFAULT '',
    attachment_ids  JSONB NOT NULL DEFAULT '[]'::jsonb
                      CHECK (jsonb_typeof(attachment_ids) = 'array'),
    mode            TEXT NOT NULL DEFAULT 'live' CHECK (mode IN ('live')),
    status          TEXT NOT NULL DEFAULT 'PENDING'
                      CHECK (status IN ('PENDING', 'ATTEMPTING', 'DELIVERED', 'FAILED', 'UNCERTAIN')),
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts    INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    last_error      TEXT,
    claimed_at      TIMESTAMPTZ,
    delivered_at    TIMESTAMPTZ,
    uncertain_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (instance_id, step_id)
);

CREATE INDEX IF NOT EXISTS idx_workflow_deliveries_instance
    ON workflow_deliveries (instance_id, created_at);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON workflow_deliveries TO case_app';
    END IF;
END $$;
