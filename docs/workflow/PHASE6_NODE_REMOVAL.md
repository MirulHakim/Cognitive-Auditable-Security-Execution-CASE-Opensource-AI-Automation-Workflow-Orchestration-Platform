# Phase 6 — Removed workflow nodes and AI Thinker rename

**Date:** 2026-12-22
**Scope:** Workflow Module (backend, dashboard, AI drafting/matching, tests and workflow docs)

## 1. Removed workflow nodes

`Validation Check` (`validation`) and `Human Review` (`review`) are no longer supported
workflow steps anywhere in the product:

- **Workflow Builder:** neither node is in the palette, node catalogue, registry, settings
  modal, or canvas rendering. Existing templates containing either node are blocked from
  loading, editing, saving, versioning and starting, with an actionable message.
- **Backend schema and rules:** `STEP_TYPES`/`StepType`, `NODE_CATALOGUE` and request
  schemas reject the removed types and their aliases (`validation_check`, `human_review`,
  `check_details`, `check_information`) with `removed-node`. The removed-node helpers exist
  only to detect and refuse legacy content.
- **Execution:** `step_handlers`/dispatch no longer implement either node. A legacy step is
  refused with `UNSUPPORTED_STEP`; a paused legacy step fails explicitly when resumed.
- **AI drafting:** AI Thinker prompt and catalogue do not offer either node. A model draft
  that emits a removed node or alias returns `needsClarification` with a limitation message;
  direct `generate_ai_draft` returns 422 `removed-node`. The assistant asks how to proceed
  using supported steps and never converts Human Review into automatic approval or
  Validation Check into another node.
- **Templates and matching:** `TemplateService._candidates()` excludes templates containing
  a removed node. Existing rows stay in storage and remain visible/readable; they are not
  matched. `InstanceService.start` refuses such a template before creating an instance.

### What remains

- System-level validation: structural checks, Pydantic/request schema validation, business
  rules (`removed-node`, `gate-step-forbidden`, `trigger-first`, `selection-condition-position`,
  `terminal-last`, per-node settings, security/config checks) and template/input validation.
- **Gate 1** and **Gate 2** as fixed engine gates.
- **Human approval of AI-generated drafts** before activation (new templates start
  `PENDING` and inactive), including existing approval permissions and audit records.
- **SINGLE_BEST** matching, execution identity (`execution_id = instance id = LangGraph
  thread id`), PostgreSQL checkpointer, authorization and audit boundaries.

## 2. AI Thinker rename

`LLM Reasoner` is renamed to **AI Thinker** in user-facing labels: the node catalogue and
palette, editor/node tooltips, template review panel, run detail and generated prompts.
The stable internal step type `llm_agent` and node id `agent-llm`, API fields and
environment variables are unchanged for compatibility. AI Thinker keeps the existing
instruction understanding, clarification, document analysis/extraction, classification and
supported workflow drafting capabilities, and cannot approve or activate drafts, bypass
Gate 1/Gate 2, execute unauthorized workflows or invent unsupported nodes.

## 3. Existing data compatibility findings

A read-only inspection of the configured database (2026-12-22) found:

| Item | Count |
|---|---:|
| Workflow templates total | 101 |
| Templates containing a removed node (`validation` or `review`) | 83 |
| — containing `validation` | 22 |
| — containing `review` | 81 |
| Active templates containing a removed node | 24 |
| AI-drafted templates containing a removed node | 21 |
| Of those, still `PENDING` | 5 |
| Workflow instances total | 449 |
| Instances whose steps contain a removed node | 382 |
| Instances `PAUSED` at a `review` or `validation` current step | 0 |

No templates, instances, reviews or execution history were deleted, migrated or
auto-converted. Compatibility strategy:

1. **Stored data is preserved as-is.** Historical rows remain readable for provenance.
2. **Never matched or started:** legacy templates are filtered out of matcher candidates,
   passed trigger-selection candidates and ingress routing; the editor blocks both template
   and run working-copy editing. Direct start, edit, version creation and save are refused
   with 422 (`UNSUPPORTED_STEP` or `removed-node`) and a clear message naming the removed
   node(s).
3. **Never silently execute or skip:** if a stored run reaches a removed step (for example
   a manually suspended/imported legacy run), the engine returns an explicit unsupported
   step failure instead of executing or skipping it. Human Review pause/resume behaviour
   was removed with the node; existing Gate 1, Gate 2, template approval and intake pause
   paths are separate and remain.
4. **Operator action:** recreate a new workflow with supported steps or create a new version
   from a supported template. There is no automatic migration because the intended
   behaviour of a removed node (for example who reviewed and with what authority) cannot be
   inferred safely.

## 4. Verification

Backend tests cover removal from vocabulary/catalogue, schema/business-rule refusal,
unsupported execution, legacy template filtering/start/edit refusal, AI drafting
clarification and direct refusal, system validation, Gate 1/Gate 2, PENDING/inactive AI
drafts and existing workflow/OCR/document/PostgreSQL checkpointer behaviour. Dashboard
tests cover palette absence, AI Thinker labels and legacy-template editor blocking.
