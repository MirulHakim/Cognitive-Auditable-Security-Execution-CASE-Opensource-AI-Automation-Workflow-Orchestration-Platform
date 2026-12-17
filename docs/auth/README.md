# CASE security module

Authentication, authorization, invitations and the per-operator integration
vault now live in **`backend/src/security/`**. They are part of the same FastAPI
app as workflow, AI and audit — there is no auth sidecar and no Node gateway.

```text
Browser :5174
  └── /api/* ──▶ FastAPI :8000
                   │  get_current_user() loads the operator from PostgreSQL
                   │  require_permission() / require_admin() enforce RBAC
                   └── PostgreSQL :5433
```

## Files

| Path | Responsibility |
|---|---|
| `src/security/config.py` | `SecuritySettings`, env parsing, cookie/TTL policy |
| `src/security/models.py` | `Role`, `CurrentUser`, permission matrix |
| `src/security/tokens.py` | signed access/refresh JWTs, OAuth state, hashing |
| `src/security/google.py` | OAuth code exchange, ID-token validation, nonce |
| `src/security/store.py` | PostgreSQL operators, accounts, invitations, refresh tokens, vault rows |
| `src/security/services.py` | `AuthService`, `InvitationService`, `VaultService` |
| `src/security/deps.py` | `get_current_user`, `require_permission`, `require_admin` |
| `src/security/routes.py` | `/api/auth/*`, `/api/operators/*`, `/api/invitations/*`, `/api/users/me` |
| `src/security/vault.py` | AES-256-GCM envelope, key decoding, AAD |
| `src/security/context.py` | per-request service container |

## Sign-in flow

1. `GET /api/auth/google/start` creates a random `state` and OIDC `nonce`, stores
   them in a short-lived signed HttpOnly cookie, and redirects to Google.
2. Google returns to `GET /api/auth/google/callback?code&state`.
3. The callback verifies the signed state cookie, exchanges the code, validates
   the ID token (`nonce`, `email_verified`, optional hosted domain).
4. `AuthService._resolve_operator`:
   - creates the **root admin** atomically if `operators` is empty;
   - otherwise resolves the Google subject or an invited email.
5. A short-lived JWT access cookie (`case_session`) and a rotating refresh token
   (`case_refresh`) are issued. Refresh tokens are stored as SHA-256 digests, so
   a database read cannot replay them.
6. Every later request calls `get_current_user()`, which verifies the JWT, checks
   the workspace, and **loads the operator live** from PostgreSQL. A revoked
   operator is rejected even if the JWT is still valid; the token's role claim is
   ignored.

Cookies are `HttpOnly`, `SameSite=Lax`, and `Secure` when `AUTH_COOKIE_SECURE`
is true. The dashboard never receives the JWT.

## Roles and permissions

Roles are stored lowercase in PostgreSQL and converted to uppercase only for the
audit trail.

| Permission | Admin | Operator | Auditor |
|---|:---:|:---:|:---:|
| `template:read` | ✅ | ✅ | ✅ |
| `template:create` / `generate` / `edit` / `deactivate` / `delete` / `approve` | ✅ | ✅ | — |
| `workflow:read` | ✅ | ✅ | ✅ |
| `workflow:start` / `respond` / `cancel` | ✅ | ✅ | — |
| `users:manage` | ✅ | — | — |
| `audit:read` / `audit:verify` | ✅ | ✅ | ✅ |
| `audit:export` | — | — | ✅ |

`audit:export` belongs to the auditor only: separation of duties. Admin is not a
blanket superset.

## Routes

| Method | Path | Access |
|---|---|---|
| GET | `/api/auth/config` | public (non-secret `googleConfigured` flag) |
| GET | `/api/auth/google/start` | public (503 when Google is not configured) |
| GET | `/api/auth/google/callback` | public (state cookie required) |
| POST | `/api/auth/refresh` | refresh cookie |
| POST | `/api/auth/logout` | session |
| GET | `/api/auth/me` | session |
| POST | `/api/auth/heartbeat` | session |
| GET | `/api/auth/presence` | session |
| GET | `/api/auth/session` | session probe |
| GET | `/api/auth/vault` | session (per-provider `connected`/`label`/`updatedAt`) |
| POST/DELETE | `/api/auth/vault/{provider}` | session (telegram/gmail; POST verifies upstream first) |
| GET | `/api/operators` | session |
| GET | `/api/operators/me` | session |
| DELETE | `/api/operators/{id}` | admin |
| DELETE | `/api/auth/operators/{id}` | admin |
| PATCH | `/api/operators/{id}/role` | admin |
| GET/PATCH | `/api/users/me` | session |
| PATCH | `/api/users/me/preferences` | session |
| POST/GET | `/api/invitations` | admin |
| DELETE | `/api/invitations/{id}` | admin |
| GET | `/api/invitations/accept` | public token |

Personalized responses are `Cache-Control: private, no-store`.

## Bootstrap and invitations

- The first successful Google sign-in creates the root admin when `operators` is
  empty. The insert and the account link run in one transaction under
  `pg_advisory_xact_lock`, so two concurrent first sign-ins cannot both win.
- An admin invites an operator/auditor by email. The invitation expires after
  `AUTH_INVITATION_TTL_MINUTES` (default 120).
- SMTP is used when configured. With `AUTH_DEV_LOG_MAGIC_LINKS=true` and no SMTP,
  the magic link is written to the backend log.
- Accepting an invitation and signing in link the Google account to the invited
  operator. Revocation is a soft delete: audit history is retained.

## Audit trail

The security module logs through `src.audit.port` (`AuditLogger` /
`NullAuditLogger`). Every action it emits is in the audit catalogue and is
persisted and hash-chained; none is pending. The required `details` of each are
in [`../audit/README.md`](../audit/README.md).

| Area | Actions |
|---|---|
| Sign-in and sessions | `ROOT_ADMIN_INITIALIZED`, `AUTHENTICATION_SUCCESS`, `AUTHENTICATION_LOGOUT`, `AUTH_FAILED` (Google sign-in, session, and refresh cookie: invalid, expired, reused, revoked) |
| Members | `OPERATOR_INVITED`, `OPERATOR_INVITATION_WITHDRAWN`, `INVITATION_ACCEPTED`, `OPERATOR_REVOKED`, `OPERATOR_ROLE_CHANGED`, `OPERATOR_PROFILE_UPDATED` |
| Permissions | `ACCESS_FORBIDDEN` |
| Vault | `INTEGRATION_CONNECTED`, `INTEGRATION_DISCONNECTED` (same transaction as the secret write) |
| Whitelist | `WHITELIST_ADDED`, `WHITELIST_REMOVED`, `INGRESS_REJECTED_NOT_WHITELISTED` |
| Workspace setup | `WORKSPACE_SETTINGS_UPDATED` (same transaction as the settings write; setting names only) |

A request with no session or refresh cookie is not audited: it is a signed-out
visitor, not a failed sign-in. One `AUTH_FAILED` is written per bad credential,
so several protected calls from one page load do not each add a row.

Never put email addresses, tokens, passwords or raw prompts in audit `details`.

## Configuration

See `backend/.env.example`. Security-specific keys:

| Key | Required | Notes |
|---|---|---|
| `DATABASE_URL` | yes | app role (`case_app`) |
| `CASE_WORKSPACE_ID` | yes | one workspace UUID |
| `AUTH_JWT_SECRET` | prod | dev falls back to an ephemeral secret with a warning |
| `APP_BASE_URL` | yes | public browser origin, no trailing slash: `http://localhost:5174`, `https://<machine>.<tailnet>.ts.net`, or `https://case.example.com` |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | no | OAuth Web client; when blank the login screen hides Google and the backend still starts |
| `GOOGLE_REDIRECT_URI` | no | defaults to `${APP_BASE_URL}/api/auth/google/callback`; `AUTH_GOOGLE_REDIRECT_URI` is still accepted |
| `AUTH_COOKIE_SECURE` | for HTTPS | `true` for Tailscale, tunnel or TLS proxy |
| `AUTH_PUBLIC_URL` / `DASHBOARD_URL` | no | legacy overrides; fall back to `APP_BASE_URL` |
| `VAULT_MASTER_KEY` | for vault | 32 bytes: 64 hex, base64 or raw |
| `SMTP_*` | no | invitations; else dev log |
| `CORS_ORIGINS` | no | extra comma-separated browser origins; `APP_BASE_URL` is always allowed |

Google callback for local development:

```text
http://localhost:5174/api/auth/google/callback
```

For Tailscale (`tailscale serve --bg 5174` on the host) or a custom domain, set
`APP_BASE_URL` to the HTTPS origin and register
`${APP_BASE_URL}/api/auth/google/callback` in Google Cloud Console. Keep
Tailscale outside Docker; Compose only publishes `127.0.0.1` ports.

## Tests

```bash
cd backend
python -m pytest tests/security -q
```

Covers the live-role rule, revocation, 401/403 responses, token verification,
OAuth state, vault encryption/AAD, and the permission matrix. Live Google login
is not exercised by the unit suite; test it manually with a configured client.
