-- CASE — Security module
-- 004: operators, Google identities, invitations, refresh tokens, vault
--
-- The legacy application already created these tables in some databases, so
-- every statement is additive: CREATE TABLE IF NOT EXISTS for a fresh database,
-- then ALTER TABLE ... ADD COLUMN IF NOT EXISTS for an existing one. No row is
-- rewritten and no credential column is dropped.
--
-- Run as case_owner (src/storage/migrate.py). The app connects as case_app and
-- receives the grants at the bottom of this file.

-- ---------------------------------------------------------------------------
-- operators: the platform-wide identity used by templates, runs and audit
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS operators (
    operator_id   TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL CHECK (btrim(display_name) <> ''),
    role          TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'auditor')),
    email         TEXT NOT NULL CHECK (email ~* '^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$'),
    contact_number TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at    TIMESTAMPTZ
);

ALTER TABLE operators ADD COLUMN IF NOT EXISTS email TEXT;
ALTER TABLE operators ADD COLUMN IF NOT EXISTS contact_number TEXT;
ALTER TABLE operators ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT now();
ALTER TABLE operators ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ;

-- Identity resolution is case-insensitive everywhere (login, invitations,
-- directory de-duplication), so uniqueness is enforced the same way.
CREATE UNIQUE INDEX IF NOT EXISTS operators_email_lower_key ON operators (lower(email));
CREATE INDEX IF NOT EXISTS idx_operators_active ON operators (role) WHERE revoked_at IS NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'operators'::regclass
                      AND conname = 'operators_contact_number_check') THEN
        ALTER TABLE operators ADD CONSTRAINT operators_contact_number_check
            CHECK (contact_number IS NULL
                   OR (btrim(contact_number) <> '' AND length(contact_number) <= 40));
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- auth_accounts: one Google identity per operator (+ delegated OAuth tokens)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS auth_accounts (
    account_id             UUID PRIMARY KEY,
    operator_id            TEXT NOT NULL UNIQUE REFERENCES operators(operator_id) ON DELETE CASCADE,
    google_sub             TEXT NOT NULL UNIQUE CHECK (btrim(google_sub) <> ''),
    email                  TEXT NOT NULL CHECK (btrim(email) <> ''),
    email_verified         BOOLEAN NOT NULL DEFAULT FALSE,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at          TIMESTAMPTZ,
    oauth_access_token     TEXT,
    oauth_refresh_token    TEXT,
    oauth_token_expires_at TIMESTAMPTZ,
    oauth_scopes           TEXT[] NOT NULL DEFAULT '{}',
    last_seen_at           TIMESTAMPTZ,
    is_online              BOOLEAN NOT NULL DEFAULT FALSE,
    theme_preference       TEXT
);

ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS oauth_access_token TEXT;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS oauth_refresh_token TEXT;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS oauth_token_expires_at TIMESTAMPTZ;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS oauth_scopes TEXT[] DEFAULT '{}';
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS is_online BOOLEAN DEFAULT FALSE;
ALTER TABLE auth_accounts ADD COLUMN IF NOT EXISTS theme_preference TEXT;

CREATE INDEX IF NOT EXISTS idx_auth_accounts_operator ON auth_accounts (operator_id);
CREATE INDEX IF NOT EXISTS idx_auth_accounts_email ON auth_accounts (lower(email));

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'auth_accounts'::regclass
                      AND conname = 'auth_accounts_theme_preference_check') THEN
        ALTER TABLE auth_accounts ADD CONSTRAINT auth_accounts_theme_preference_check
            CHECK (theme_preference IS NULL OR theme_preference IN ('light', 'dark', 'system'));
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- auth_invitations: two-hour, single-use magic links (digest only)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS auth_invitations (
    invitation_id        UUID PRIMARY KEY,
    email                TEXT NOT NULL CHECK (btrim(email) <> ''),
    role                 TEXT NOT NULL CHECK (role IN ('operator', 'auditor')),
    invited_by           TEXT REFERENCES operators(operator_id) ON DELETE SET NULL,
    workspace_id         UUID NOT NULL,
    token_hash           TEXT NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at           TIMESTAMPTZ NOT NULL,
    consumed_at          TIMESTAMPTZ,
    accepted_operator_id TEXT REFERENCES operators(operator_id) ON DELETE SET NULL,
    revoked_at           TIMESTAMPTZ
);

ALTER TABLE auth_invitations ADD COLUMN IF NOT EXISTS workspace_id UUID;
ALTER TABLE auth_invitations ADD COLUMN IF NOT EXISTS consumed_at TIMESTAMPTZ;
ALTER TABLE auth_invitations ADD COLUMN IF NOT EXISTS accepted_operator_id TEXT;
ALTER TABLE auth_invitations ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_auth_invitations_email
    ON auth_invitations (lower(email))
    WHERE consumed_at IS NULL AND revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_auth_invitations_expiry ON auth_invitations (expires_at);
CREATE INDEX IF NOT EXISTS idx_auth_invitations_invited_by ON auth_invitations (invited_by);

-- ---------------------------------------------------------------------------
-- auth_refresh_tokens: opaque rotating refresh tokens, stored as SHA-256
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS auth_refresh_tokens (
    token_id    UUID PRIMARY KEY,
    operator_id TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    revoked_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_auth_refresh_operator
    ON auth_refresh_tokens (operator_id)
    WHERE revoked_at IS NULL;

-- ---------------------------------------------------------------------------
-- auth_vault_secrets: per-operator AES-256-GCM envelopes
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS auth_vault_secrets (
    operator_id TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    provider    TEXT NOT NULL CHECK (provider IN ('telegram', 'gmail')),
    cipher_text TEXT NOT NULL CHECK (btrim(cipher_text) <> ''),
    iv          TEXT NOT NULL,
    auth_tag    TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT auth_vault_secrets_pkey PRIMARY KEY (operator_id, provider),
    CONSTRAINT auth_vault_secrets_updated_order CHECK (updated_at >= created_at)
);

CREATE INDEX IF NOT EXISTS idx_auth_vault_secrets_operator
    ON auth_vault_secrets (operator_id, provider, updated_at DESC);

-- ---------------------------------------------------------------------------
-- Least privilege for the application role
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON operators, auth_accounts, auth_invitations, auth_refresh_tokens, auth_vault_secrets TO case_app';
    END IF;
END $$;
