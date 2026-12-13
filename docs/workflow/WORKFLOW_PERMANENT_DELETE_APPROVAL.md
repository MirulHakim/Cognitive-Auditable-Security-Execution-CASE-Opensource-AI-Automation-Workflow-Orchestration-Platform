# CASE — Permanent Delete approval record

**Status: APPROVED BY USER CONFIRMATION.**
**Recorded:** 2026-12-13
**Branch:** `feature/ai-intent-2`
**Source:** the user's explicit confirmation in the current task.

The user confirmed that all required module owners approved this work. The
individual owner names, approval dates and original decision references were
not supplied. They are **not recorded** here and must not be inferred.

This record authorizes exactly the contracts below. It does not authorize any
other permission, audit action, grant or lifecycle rule.

## 1. Workflow decisions

- `lineage_id` is the stable logical workflow identity.
- Permanent Delete targets one entire lineage.
- Every version in that lineage is removed together.
- A workflow with historical executions may be deleted.
- Running and paused executions block deletion; they are never disrupted.
- Archived workflows follow the same deletion eligibility policy.
- Historical execution storage remains protected.

## 2. Audit decisions

- Audit action: `TEMPLATE_DELETED`.
- Required details: `template_id`, `lineage_id`, `reason_code`.
- The actor is the authenticated caller.
- Audit history stays append-only.
- Permanent Delete never uses `TEMPLATE_DEACTIVATED`.

## 3. Security decisions

- Permission: `template:delete`.
- Authorized roles: Admin and Operator.
- The API enforces the permission on the server.
- A direct API call cannot bypass it.

## 4. Database decisions

- `case_app` receives a narrow `DELETE` grant on `workflow_templates`.
- `workflow_instances.template_id` becomes nullable and uses
  `ON DELETE SET NULL`.
- The original template id and lineage id stay on the execution row.
- Execution rows, step runs, checkpoints, generated documents and Audit rows
  are not deleted.
- No `DELETE` grant is added to an execution or Audit table.

## 5. Metadata still awaiting documentary details

| Field | Value |
|---|---|
| Named Workflow owner | not supplied |
| Named Audit owner | not supplied |
| Named Security owner | not supplied |
| Named Database owner | not supplied |
| Individual approval dates | not supplied |
| Original decision references | not supplied |

The implementation may proceed on the user's confirmation. The missing metadata
must not be invented.
