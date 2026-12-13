-- CASE — permanent delete of a workflow template lineage
-- 020: preserve execution history, then allow the narrow template delete
--
-- Template Storage and Execution Storage are separate here.
--
-- * `workflow_templates` rows may be deleted by the app.
-- * `workflow_instances` must survive that delete with their own immutable
--   snapshot (name, version, steps, input and hashes already live there).
-- * `template_id` becomes the live reference. ON DELETE SET NULL clears it,
--   while `historical_template_id` and `template_lineage_id` keep the original
--   identity for audit, run detail and support.
--
-- No execution, step-run, checkpoint, generated-document or audit table gains
-- DELETE. The only new DELETE grant is on workflow_templates.

ALTER TABLE workflow_instances
    ADD COLUMN IF NOT EXISTS historical_template_id UUID;

ALTER TABLE workflow_instances
    ADD COLUMN IF NOT EXISTS template_lineage_id UUID;

UPDATE workflow_instances
   SET historical_template_id = template_id
 WHERE historical_template_id IS NULL;

UPDATE workflow_instances AS i
   SET template_lineage_id = t.lineage_id
  FROM workflow_templates AS t
 WHERE i.template_lineage_id IS NULL
   AND t.template_id = i.template_id;

-- Existing rows always reference a template because of the old foreign key.
ALTER TABLE workflow_instances
    ALTER COLUMN historical_template_id SET NOT NULL;

ALTER TABLE workflow_instances
    ALTER COLUMN template_lineage_id SET NOT NULL;

-- Drop the old RESTRICT reference by inspection, so the migration works on
-- databases where PostgreSQL gave the constraint a different generated name.
DO $$
DECLARE
    constraint_name TEXT;
BEGIN
    FOR constraint_name IN
        SELECT c.conname
          FROM pg_constraint AS c
         WHERE c.conrelid = 'workflow_instances'::regclass
           AND c.contype = 'f'
           AND c.confrelid = 'workflow_templates'::regclass
    LOOP
        EXECUTE format(
            'ALTER TABLE workflow_instances DROP CONSTRAINT %I',
            constraint_name
        );
    END LOOP;
END $$;

ALTER TABLE workflow_instances
    ALTER COLUMN template_id DROP NOT NULL;

ALTER TABLE workflow_instances
    ADD CONSTRAINT workflow_instances_template_id_fkey
    FOREIGN KEY (template_id)
    REFERENCES workflow_templates(template_id)
    ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_workflow_instances_template_lineage
    ON workflow_instances (template_lineage_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_workflow_instances_historical_template
    ON workflow_instances (historical_template_id);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT DELETE ON workflow_templates TO case_app';
    END IF;
END $$;
