# Integration vault

Encrypted-at-rest storage for the credentials an operator connects to their own
profile: a Telegram bot token and a Gmail app password. The vault is part of the
unified backend (`src/security/vault.py` and `VaultService` in
`src/security/services.py`).

```text
Browser ── POST /api/auth/vault/telegram ──▶ FastAPI :8000
                                             │ verify session
                                             │ live check upstream
                                             │ (Telegram getMe / Gmail SMTP)
                                             │ AES-256-GCM encrypt
                                             │ AAD = operator + provider
                                             ▼
                                      auth_vault_secrets
                                      (operator_id, provider,
                                       cipher_text, iv, auth_tag,
                                       scope_label)

Workflow engine ── VaultService.decrypt_secret(operator, provider) ──▶ plaintext in memory
```

## Security model

- **Per-operator ownership.** `auth_vault_secrets.operator_id` references
  `operators(operator_id)` with `ON DELETE CASCADE`.
- **One active secret per provider.** Primary key `(operator_id, provider)`.
  Reconnecting upserts and rotates the value.
- **Authenticated encryption.** AES-256-GCM, a fresh 12-byte IV per write, a
  16-byte authentication tag. Tampering fails decryption.
- **AAD binding.** The envelope is encrypted with
  `auth-vault:v1:<operator_id>:<provider>`. A ciphertext copied onto another
  operator's row cannot be decrypted there. `VaultService.decrypt_secret` also
  refuses a row whose `operator_id` does not match the requested owner.
- **Write-only secrets, metadata-only reads.** `GET /api/auth/vault` returns
  `connected`, a display `label` (`@bot_username`, or a masked mailbox such as
  `mi***@gmail.com`) and `updatedAt` per provider. It never returns the token,
  the password or the ciphertext.
- **Just-in-time decryption.** The workflow engine calls `decrypt_secret`
  immediately before a `gmail`/`telegram` step. Plaintext never leaves the
  backend or reaches the audit log.

A database leak exposes which providers each operator connected and opaque
ciphertext — not usable credentials unless `VAULT_MASTER_KEY` is also
compromised.

## Live verification before save

A credential is only sealed after the upstream service accepts it. The check
runs before the database transaction opens, so a slow provider neither holds a
pooled connection nor leaves a half-connected row.

| Provider | Check | Timeout |
|---|---|---|
| Telegram | `GET https://api.telegram.org/bot<token>/getMe` must return `ok: true` | 10 s |
| Gmail | SMTP `STARTTLS` to `smtp.gmail.com:587`, then `AUTH LOGIN` with the address and app password | 10 s |

Gmail needs the mailbox address as well as the 16-character app password
(Google Account → Security → 2-Step Verification → App passwords). An ordinary
account password never passes.

A rejected or unreachable credential is a `400` in the standard envelope. No
vault row and no audit row are written:

```json
{ "error": { "code": "INVALID_GMAIL_CREDENTIALS", "message": "..." } }
```

| Code | Meaning |
|---|---|
| `INVALID_TELEGRAM_TOKEN` | Telegram refused the token, or the 10 s check timed out |
| `INVALID_GMAIL_CREDENTIALS` | SMTP refused the address/app-password pair |
| `INVALID_VAULT_SECRET` | empty credential |
| `UNSUPPORTED_VAULT_PROVIDER` | provider is not `telegram` or `gmail` |

## Configuration

Add to `backend/.env`:

```bash
# Exactly 32 bytes: 64 hex chars, base64/base64url of 32 bytes, or 32 raw chars.
openssl rand -hex 32
VAULT_MASTER_KEY=<paste generated value>
```

There is no fallback to `AUTH_JWT_SECRET`. Rotating the master key makes every
existing vault row undecryptable; members must reconnect. Keep the key stable.

If the key is missing, vault routes return `503 VAULT_NOT_CONFIGURED`; the rest
of the app still runs. The workflow's Gmail/Telegram steps then fall back to
simulated delivery (`delivered: false`, `mode: "simulated"`), so a run never
silently uses a missing credential.

## Table

Created by `backend/migrations/004_security_tables.sql`. The nullable
`scope_label` column is added by `backend/migrations/007_vault_scope_label.sql`
(additive, so existing databases can rerun the migrator):

```sql
CREATE TABLE auth_vault_secrets (
    operator_id TEXT NOT NULL REFERENCES operators(operator_id) ON DELETE CASCADE,
    provider    TEXT NOT NULL CHECK (provider IN ('telegram', 'gmail')),
    cipher_text TEXT NOT NULL CHECK (btrim(cipher_text) <> ''),
    iv          TEXT NOT NULL,
    auth_tag    TEXT NOT NULL,
    scope_label TEXT,   -- provider metadata from the live check; never a secret
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT auth_vault_secrets_pkey PRIMARY KEY (operator_id, provider),
    CONSTRAINT auth_vault_secrets_updated_order CHECK (updated_at >= created_at)
);
```

`case_app` receives `SELECT, INSERT, UPDATE, DELETE` on this table. The app role
cannot read another operator's secret through a route; ownership is always taken
from the verified session, never from a request parameter.

## Routes

| Method | Path | Result |
|---|---|---|
| GET | `/api/auth/vault` | per-provider `{connected, label, updatedAt}` |
| POST | `/api/auth/vault/{provider}` | verifies upstream, then seals and upserts |
| DELETE | `/api/auth/vault/{provider}` | idempotent disconnect |

`GET` response:

```json
{
  "telegram": { "connected": true, "label": "@case_bot", "updatedAt": "2026-11-29T10:04:11+00:00" },
  "gmail": { "connected": false, "label": null, "updatedAt": null }
}
```

`POST` body: `{"token": "..."}` for Telegram;
`{"token": "<16-char app password>", "email": "<mailbox>"}` for Gmail. A
successful `POST` returns the same per-provider object with the verified label.

Responses are `Cache-Control: private, no-store`; the secret is never returned.
Connect and disconnect write `INTEGRATION_CONNECTED` /
`INTEGRATION_DISCONNECTED` audit events in the same transaction as the vault
row, so neither can exist without the other. The connect event records the
verified `scope_label`, not the credential.

## Tests

```bash
cd backend
python -m pytest tests/security/test_tokens_and_vault.py tests/security/test_vault_verification.py -q
```

Covers round-trip encryption, the per-provider status shape (including `label`),
AAD rejection for the wrong owner/provider, tampered ciphertext, malformed
envelopes, and the rule that no audit details contain the plaintext.
`test_vault_verification.py` covers the live checks with a stubbed upstream:
`getMe`, SMTP login, both `400` codes with no vault write on rejection,
encryption only after a successful check, address masking, the
`AUTHENTICATION_FAILED` log that omits the email, and the `/login?error=`
redirect for uninvited or revoked sign-ins.
