-- CASE — a stable logical identity for a workflow
-- 019: workflow_templates.lineage_id
--
-- Until now the only link between versions was the template name, which is not
-- unique and can merge unrelated workflows. `lineage_id` is that identity.
--
-- Backfill rule: every existing row gets its OWN id. Same-name rows are never
-- treated as versions of one another, because the data cannot prove it (the
-- development database holds several independent rows with one name). A genuine
-- new version now inherits its source row's lineage in the service.
--
-- Consequence: an existing version chain that predates this migration keeps its
-- `based_on_version` link but is not re-grouped. That is deliberate: a wrong
-- merge is worse than a split that the owner can repair later.
--
-- Run as case_owner (src/storage/migrate.py). Adding a column needs no new
-- grant: case_app's table-level privileges already cover it.

ALTER TABLE workflow_templates
    ADD COLUMN IF NOT EXISTS lineage_id UUID;

-- gen_random_uuid() is evaluated per row, so every row gets a distinct id.
UPDATE workflow_templates
   SET lineage_id = gen_random_uuid()
 WHERE lineage_id IS NULL;

ALTER TABLE workflow_templates
    ALTER COLUMN lineage_id SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_workflow_templates_lineage
    ON workflow_templates (lineage_id, version DESC);
