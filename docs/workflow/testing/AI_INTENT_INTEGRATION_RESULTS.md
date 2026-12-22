# AI Intent Ingress Integration Results

**Date:** 2026-12-22
**Scope:** Gmail and Telegram ingress, whitelist authorization, identity extraction,
SINGLE_BEST routing, no-start safety, duplicate prevention and delivery ledger tests.
**Mode:** Automated/in-process tests only. No real email or Telegram message was sent.
Real Gmail/Telegram live integration UAT is **NOT TESTED / BLOCKED** without real accounts,
bot credentials and explicit permission.

## Automated tests executed

Command from `backend/`:

```bash
./.venv/Scripts/python.exe -B -m pytest -q -p no:cacheprovider \
  tests/ingress \
  tests/workflow/integration/test_gmail_ingress_execution.py \
  tests/workflow/integration/test_telegram_delivery.py
```

Result: **208 passed** in 21.35 s.

Dashboard whitelist tests (executed in Phase 3 on the same files):
**4 passed** in `dashboard/src/features/whitelist/WhitelistView.test.tsx`, including the
human sender placeholder check (`@alice`).

## Gmail ingress results

Covered by the passing automated suite:

- Whitelisted sender authorizes and triggers the active workflow.
- Unwhitelisted sender is blocked and an audited rejection is recorded.
- Specific-scope entries only trigger for the chosen contact and never bypass the gate.
- Gmail attachments are staged without reading content before Gate 1.
- Multiple eligible templates use the real matcher and start exactly one workflow.
- Weak or ambiguous matches start nothing.
- Replay adopts the existing run without re-matching.
- Delivery service tests cover STARTTLS/credential errors and no-success record on failure.

No real Gmail account was connected. No real email was sent.

## Telegram ingress results

Covered by the passing automated suite:

- Numeric `from.id`, group/channel numeric `chat.id`, and human `@username` identity paths.
- Whitelist normalization for `@handle`, `tg:<id>` and numeric IDs.
- Unwhitelisted sender blocked and audited.
- Telegram documents are downloaded and staged only after whitelist authorization.
- Linked private username resolves to numeric chat ID; missing/changed username blocks.
- Weak and ambiguous matches start nothing.
- Legacy `MULTI` trigger mode cannot enable fan-out; SINGLE_BEST routing is enforced.
- Duplicate/retry paths do not start a second workflow.

No real Telegram bot credentials were used. No real Telegram message was sent.

## What is not verified

- Real Gmail OAuth/SMTP account end-to-end delivery.
- Real Telegram bot token, real chat, real user interaction.
- Production network retry/uncertainty behavior with real Gmail/Telegram accounts.

These remain NOT TESTED and must not be reported as passed from mocked or in-process tests.
