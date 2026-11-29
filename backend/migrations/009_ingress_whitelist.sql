-- CASE — Layered ingress whitelist (workspace + personal sender rules)
-- 009: one row per allow rule. A rule is either organisation-wide
-- (scope = 'WORKSPACE', operator_id NULL) or owned by exactly one operator
-- (scope = 'PERSONAL', operator_id NOT NULL). Personal rules only ever authorise
-- the operator who owns them.
--
-- `operators.operator_id` is TEXT in this schema (004_security_tables.sql), so
-- the owner and creator references use TEXT rather than UUID. `workspace_id`
-- stays UUID, like the audit module's workspace identifier.
--
-- identifier_value is stored normalised (lowercase, trimmed; Gmail domains keep
-- the leading '@'). identifier_hash is its SHA-256 hex digest and is the only
-- value the audit trail ever records.
--
-- Run as case_owner (src/storage/migrate.py); case_app receives the grant at the
-- bottom of this file.

CREATE TABLE IF NOT EXISTS ingress_whitelist_entries (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     UUID NOT NULL,
    scope            TEXT NOT NULL CHECK (scope IN ('WORKSPACE', 'PERSONAL')),
    operator_id      TEXT REFERENCES operators(operator_id) ON DELETE CASCADE,
    channel          TEXT NOT NULL CHECK (channel IN ('TELEGRAM', 'GMAIL')),
    match_type       TEXT NOT NULL CHECK (match_type IN ('EXACT', 'DOMAIN')),
    identifier_value TEXT NOT NULL CHECK (btrim(identifier_value) <> ''),
    identifier_hash  TEXT NOT NULL CHECK (identifier_hash ~ '^[0-9a-f]{64}$'),
    label            TEXT,
    -- Creator reference. CASCADE keeps the existing admin hard-delete path
    -- working; personal rules already disappear with their owner.
    created_by       TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- A WORKSPACE rule has no owner; a PERSONAL rule must have one.
ALTER TABLE ingress_whitelist_entries
    DROP CONSTRAINT IF EXISTS ingress_whitelist_scope_operator_check;
ALTER TABLE ingress_whitelist_entries
    ADD CONSTRAINT ingress_whitelist_scope_operator_check
    CHECK (
        (scope = 'WORKSPACE' AND operator_id IS NULL)
        OR (scope = 'PERSONAL' AND operator_id IS NOT NULL)
    );

-- DOMAIN matching is a Gmail-only concept (Telegram IDs/handles are exact).
ALTER TABLE ingress_whitelist_entries
    DROP CONSTRAINT IF EXISTS ingress_whitelist_domain_channel_check;
ALTER TABLE ingress_whitelist_entries
    ADD CONSTRAINT ingress_whitelist_domain_channel_check
    CHECK (match_type <> 'DOMAIN' OR channel = 'GMAIL');

ALTER TABLE ingress_whitelist_entries
    DROP CONSTRAINT IF EXISTS ingress_whitelist_label_check;
ALTER TABLE ingress_whitelist_entries
    ADD CONSTRAINT ingress_whitelist_label_check
    CHECK (label IS NULL OR (btrim(label) <> '' AND length(label) <= 128));

-- One rule per workspace/channel/match/identifier for the shared layer.
CREATE UNIQUE INDEX IF NOT EXISTS ingress_whitelist_workspace_unique
    ON ingress_whitelist_entries (workspace_id, channel, match_type, identifier_value)
    WHERE scope = 'WORKSPACE';

-- One rule per operator/channel/match/identifier for the personal layer.
CREATE UNIQUE INDEX IF NOT EXISTS ingress_whitelist_personal_unique
    ON ingress_whitelist_entries (workspace_id, operator_id, channel, match_type, identifier_value)
    WHERE scope = 'PERSONAL';

CREATE INDEX IF NOT EXISTS idx_ingress_whitelist_lookup
    ON ingress_whitelist_entries (workspace_id, channel, scope);

CREATE INDEX IF NOT EXISTS idx_ingress_whitelist_personal_owner
    ON ingress_whitelist_entries (operator_id)
    WHERE scope = 'PERSONAL';

-- Least privilege for the application role (created by backend/db/init/01_roles.sql).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, DELETE ON ingress_whitelist_entries TO case_app';
    END IF;
END $$;
