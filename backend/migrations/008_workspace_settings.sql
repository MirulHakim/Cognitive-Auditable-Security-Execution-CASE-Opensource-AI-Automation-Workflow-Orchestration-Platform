-- CASE — Workspace settings (post-login setup wizard)
-- 008: one row per workspace, with AES-256-GCM envelopes for optional secrets.
--
-- `workspace_id` is the UUID the audit module validates, and is the primary key
-- here. `workspace_name` is the human-readable label the admin chooses in the
-- wizard (e.g. "CASE Lab") and is never used as an identifier.
--
-- The *_cipher_text / *_iv / *_auth_tag columns are written by the shared helper
-- in src/security/vault.py (SecretVault.seal). Plaintext secrets are never
-- stored. Run as case_owner (src/storage/migrate.py); the app connects as
-- case_app and receives the grant at the bottom of this file.

CREATE TABLE IF NOT EXISTS workspace_settings (
    workspace_id       UUID PRIMARY KEY,
    workspace_name     TEXT NOT NULL CHECK (btrim(workspace_name) <> ''),

    -- AI engine (Ollama). The token is optional for a remote/authenticated host.
    ollama_base_url    TEXT NOT NULL DEFAULT 'http://127.0.0.1:11434',
    ollama_model       TEXT NOT NULL DEFAULT 'qwen3.5:9b',
    ollama_cipher_text TEXT,
    ollama_iv          TEXT,
    ollama_auth_tag    TEXT,

    -- Platform outbound mail (invitations). NULL user + envelope = "skip for now".
    smtp_host          TEXT DEFAULT 'smtp.gmail.com',
    smtp_port          INT DEFAULT 587 CHECK (smtp_port IS NULL OR smtp_port BETWEEN 1 AND 65535),
    smtp_user          TEXT,
    smtp_cipher_text   TEXT,
    smtp_iv            TEXT,
    smtp_auth_tag      TEXT,

    setup_completed    BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- The whole envelope is present or absent together; a half-written secret can
-- never be decrypted, so refuse it at the storage layer.
ALTER TABLE workspace_settings DROP CONSTRAINT IF EXISTS workspace_settings_ollama_envelope_check;
ALTER TABLE workspace_settings ADD CONSTRAINT workspace_settings_ollama_envelope_check
    CHECK (
        (ollama_cipher_text IS NULL AND ollama_iv IS NULL AND ollama_auth_tag IS NULL)
        OR (ollama_cipher_text IS NOT NULL AND ollama_iv IS NOT NULL AND ollama_auth_tag IS NOT NULL)
    );

ALTER TABLE workspace_settings DROP CONSTRAINT IF EXISTS workspace_settings_smtp_envelope_check;
ALTER TABLE workspace_settings ADD CONSTRAINT workspace_settings_smtp_envelope_check
    CHECK (
        (smtp_cipher_text IS NULL AND smtp_iv IS NULL AND smtp_auth_tag IS NULL)
        OR (smtp_cipher_text IS NOT NULL AND smtp_iv IS NOT NULL AND smtp_auth_tag IS NOT NULL)
    );

-- Least privilege for the application role (created by backend/db/init/01_roles.sql).
GRANT SELECT, INSERT, UPDATE ON workspace_settings TO case_app;
