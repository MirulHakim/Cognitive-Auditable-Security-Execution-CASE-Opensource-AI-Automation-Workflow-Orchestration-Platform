-- CASE — Ingress reliability: message claims, listener leases, cursor identity
-- 015: makes Gmail/Telegram intake idempotent under concurrency, crashes and
-- provider failures. Three additions:
--
-- 1. ingress_message_claims  — one row per provider message, so a replayed
--    update/mail can never start a second workflow execution. The unique key is
--    (workspace, channel, account_key, message_key): the provider's stable
--    message identity scoped to the mailbox/bot it arrived at. No message
--    content, sender address or credential is stored; message_key is a SHA-256.
--
-- 2. ingress_listener_leases — a PostgreSQL-table lease (not a session advisory
--    lock, because the app borrows pooled connections) so two application
--    processes never poll the same mailbox. Expiry recovers a crashed process
--    and fencing_token stops a superseded process from continuing.
--
-- 3. Cursor identity + health — ingress_listener_cursors gains account_key
--    (the stable mailbox/bot identity, never a credential) and the listener
--    health columns read by GET /api/ingress/status.
--
-- Backward compatibility: existing cursor rows keep account_key = '' and are
-- adopted once for the current mailbox by CursorStore.adopt_legacy(); a later
-- credential change produces a different account_key and therefore a fresh
-- cursor (Gmail re-baselines instead of replaying the new mailbox).
--
-- Run as case_owner (src/storage/migrate.py); case_app receives the grants at
-- the bottom of this file.

-- ---------------------------------------------------------------------------
-- 1. Message-level idempotency
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingress_message_claims (
    claim_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  UUID NOT NULL,
    operator_id   TEXT NOT NULL,
    channel       TEXT NOT NULL CHECK (channel IN ('TELEGRAM', 'GMAIL')),
    -- Stable mailbox/bot identity (hashed address for Gmail, bot id for
    -- Telegram). Never a password, token or ciphertext.
    account_key   TEXT NOT NULL CHECK (btrim(account_key) <> ''),
    -- SHA-256 of the provider message identity. Never message content.
    message_key   TEXT NOT NULL CHECK (message_key ~ '^[0-9a-f]{64}$'),
    -- Which provider field the identity came from, for the dead-letter view.
    message_kind  TEXT NOT NULL DEFAULT 'UNKNOWN'
                  CHECK (message_kind IN ('RFC_MESSAGE_ID', 'IMAP_UID', 'TELEGRAM_UPDATE', 'UNKNOWN')),
    request_ref   TEXT NOT NULL CHECK (request_ref ~ '^[0-9a-f]{64}$'),
    status        TEXT NOT NULL DEFAULT 'CLAIMED'
                  CHECK (status IN ('CLAIMED', 'COMPLETED', 'FAILED', 'DEAD_LETTER')),
    attempts      INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    -- Deterministic execution ids derived from claim_id + template id, so a
    -- retry reuses the run instead of creating a second one.
    execution_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    std_message_output_hash TEXT,
    outcome_code  TEXT,
    last_error    TEXT,
    claimed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at  TIMESTAMPTZ,
    CONSTRAINT ingress_message_claims_identity
        UNIQUE (workspace_id, channel, account_key, message_key)
);

CREATE INDEX IF NOT EXISTS idx_ingress_message_claims_status
    ON ingress_message_claims (workspace_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_ingress_message_claims_operator
    ON ingress_message_claims (operator_id, channel, updated_at DESC);

-- ---------------------------------------------------------------------------
-- 2. Listener lease (one poller per mailbox/bot)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingress_listener_leases (
    workspace_id  UUID NOT NULL,
    operator_id   TEXT NOT NULL,
    channel       TEXT NOT NULL CHECK (channel IN ('TELEGRAM', 'GMAIL')),
    account_key   TEXT NOT NULL CHECK (btrim(account_key) <> ''),
    lease_owner   TEXT NOT NULL,
    -- Incremented on every successful takeover. A worker whose token no longer
    -- matches has lost the lease and must stop processing immediately.
    fencing_token BIGINT NOT NULL DEFAULT 1,
    acquired_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    renewed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ NOT NULL,
    CONSTRAINT ingress_listener_leases_pkey
        PRIMARY KEY (workspace_id, operator_id, channel, account_key)
);

CREATE INDEX IF NOT EXISTS idx_ingress_listener_leases_expiry
    ON ingress_listener_leases (expires_at);

-- ---------------------------------------------------------------------------
-- 3. Cursor identity + listener health
-- ---------------------------------------------------------------------------
ALTER TABLE ingress_listener_cursors
    ADD COLUMN IF NOT EXISTS account_key TEXT NOT NULL DEFAULT '';

ALTER TABLE ingress_listener_cursors
    ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'IDLE'
        CHECK (status IN ('IDLE', 'ACTIVE', 'ERROR', 'UNAUTHORIZED', 'CONFLICT', 'DISCONNECTED'));

ALTER TABLE ingress_listener_cursors
    ADD COLUMN IF NOT EXISTS last_poll_at TIMESTAMPTZ;

ALTER TABLE ingress_listener_cursors
    ADD COLUMN IF NOT EXISTS last_success_at TIMESTAMPTZ;

ALTER TABLE ingress_listener_cursors
    ADD COLUMN IF NOT EXISTS last_error_code TEXT;

ALTER TABLE ingress_listener_cursors
    ADD COLUMN IF NOT EXISTS last_error_at TIMESTAMPTZ;

-- Re-key on the mailbox identity. Legacy rows survive with account_key = '' and
-- are adopted once by CursorStore.adopt_legacy(); they never collide with a
-- credential change because a new mailbox has a different account_key.
ALTER TABLE ingress_listener_cursors
    DROP CONSTRAINT IF EXISTS ingress_listener_cursors_pkey;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'ingress_listener_cursors'::regclass
           AND conname = 'ingress_listener_cursors_pkey'
    ) THEN
        ALTER TABLE ingress_listener_cursors
            ADD CONSTRAINT ingress_listener_cursors_pkey
            PRIMARY KEY (operator_id, channel, account_key);
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- Grants for the application role (created by backend/db/init/01_roles.sql)
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON ingress_message_claims TO case_app';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON ingress_listener_leases TO case_app';
        -- DELETE is needed by CursorStore.adopt_legacy(): the pre-015 row is
        -- moved onto the mailbox identity and removed in one transaction.
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON ingress_listener_cursors TO case_app';
    END IF;
END $$;
