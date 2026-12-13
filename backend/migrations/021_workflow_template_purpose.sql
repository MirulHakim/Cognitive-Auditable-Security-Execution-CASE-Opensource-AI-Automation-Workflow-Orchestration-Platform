-- CASE — C4.2: an explicit purpose for every workflow template
-- 021: workflow_templates.purpose
--
-- Purpose says what the workflow is designed to accomplish, in the author's
-- own words. It is optional so every template stored before C4.2 stays valid.
-- The matcher reads it as extra evidence; it never replaces the step content.
--
-- Validation rule (also enforced in src/workflow/schemas.py so the API rejects
-- bad input before SQL runs): NULL, or 10-400 characters after trimming.
--
-- Run as case_owner (src/storage/migrate.py). case_app already has table-level
-- SELECT/INSERT/UPDATE rights, so a new column needs no new grant.

ALTER TABLE workflow_templates
    ADD COLUMN IF NOT EXISTS purpose TEXT;

ALTER TABLE workflow_templates
    DROP CONSTRAINT IF EXISTS workflow_templates_purpose_length;

ALTER TABLE workflow_templates
    ADD CONSTRAINT workflow_templates_purpose_length
    CHECK (purpose IS NULL OR char_length(btrim(purpose)) BETWEEN 10 AND 400);

COMMENT ON COLUMN workflow_templates.purpose IS
    'What the workflow is designed to accomplish. Optional; 10-400 characters.';
