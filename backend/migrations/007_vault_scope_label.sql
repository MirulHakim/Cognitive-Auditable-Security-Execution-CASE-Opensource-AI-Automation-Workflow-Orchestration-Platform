-- CASE — Security module
-- 007: safe display label for a verified vault credential
--
-- The label is provider metadata the upstream check returned (@bot_username or
-- a masked mailbox). It is not a secret: the credential itself stays inside the
-- AES-256-GCM envelope. Nullable so existing rows keep working; the API reports
-- them as connected with an unknown label.

ALTER TABLE auth_vault_secrets ADD COLUMN IF NOT EXISTS scope_label TEXT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'auth_vault_secrets'::regclass
                      AND conname = 'auth_vault_secrets_scope_label_check') THEN
        ALTER TABLE auth_vault_secrets ADD CONSTRAINT auth_vault_secrets_scope_label_check
            CHECK (scope_label IS NULL
                   OR (btrim(scope_label) <> '' AND length(scope_label) <= 128));
    END IF;
END $$;
