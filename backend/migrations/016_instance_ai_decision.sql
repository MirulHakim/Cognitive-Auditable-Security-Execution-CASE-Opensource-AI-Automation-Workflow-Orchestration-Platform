-- CASE — the AI's template decision, kept on the run it started
-- 016: Gate 1 shows the operator why the AI chose (or drafted) this template
-- and how sure it was. The Gate 1 card is built from the workflow_instances
-- row, so the decision is stored here:
--
--   ai_decision = {"confidence": "0.87", "explanation": "...",
--                  "intentLabel": "leave application", "method": "LLM"}
--
-- NULL for a run an operator started by hand (no AI decision was made).
-- The explanation is free text written by the model, so it stays in this
-- table only and never enters the audit log; audit keeps the confidence and
-- the codes it already records under AI_TEMPLATE_SELECTED / AI_TEMPLATE_NO_MATCH.
--
-- Run as case_owner (src/storage/migrate.py). Adding a column needs no new
-- grant: case_app's table-level privileges already cover it.

ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS ai_decision JSONB;
