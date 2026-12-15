-- CASE — archive a workflow template
-- 018: workflow_templates.archived_at / archived_by
--
-- Archive is not deletion. The row, its steps, its review history and every
-- version stay in place, so each run and every audit event keeps a valid
-- reference. An archived template is also inactive, so no new run can start
-- from it; the existing run snapshots are untouched.
--
-- One-way for now: this migration adds no restore route. Restoring a workflow
-- is a separate lifecycle decision (Workflow owner + Audit owner).
--
-- Run as case_owner (src/storage/migrate.py). Adding a nullable column needs
-- no new grant: case_app's table-level privileges already cover it.

ALTER TABLE workflow_templates
    ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;

ALTER TABLE workflow_templates
    ADD COLUMN IF NOT EXISTS archived_by TEXT;

CREATE INDEX IF NOT EXISTS idx_workflow_templates_archived
    ON workflow_templates (archived_at)
    WHERE archived_at IS NOT NULL;
