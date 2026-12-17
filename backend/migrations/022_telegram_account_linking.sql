-- CASE — secure Telegram private-account linking
-- 022: single-use expiring deep-link tokens and verified Telegram account links.
--
-- Tokens are stored only as SHA-256 digests. A Telegram account (numeric user
-- id) can be linked to at most one CASE operator. Linking does not grant
-- delivery permission; the existing ingress whitelist remains authoritative.

CREATE TABLE IF NOT EXISTS telegram_link_tokens (
    token_hash   TEXT PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    operator_id  TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    bot_username TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    consumed_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_telegram_link_tokens_operator
    ON telegram_link_tokens (operator_id, expires_at DESC);

CREATE TABLE IF NOT EXISTS telegram_account_links (
    operator_id       TEXT PRIMARY KEY REFERENCES operators(operator_id) ON DELETE CASCADE,
    telegram_user_id  BIGINT NOT NULL UNIQUE,
    telegram_username TEXT NOT NULL CHECK (telegram_username ~ '^[a-z][a-z0-9_]{2,31}$'),
    bot_username      TEXT NOT NULL,
    linked_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (bot_username, telegram_username)
);

CREATE INDEX IF NOT EXISTS idx_telegram_account_links_bot_username
    ON telegram_account_links (bot_username, telegram_username);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON telegram_link_tokens, telegram_account_links TO case_app';
    END IF;
END $$;
