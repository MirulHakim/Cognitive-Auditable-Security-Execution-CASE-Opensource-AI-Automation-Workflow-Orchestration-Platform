-- CASE — the revision of a run's working copy
-- 017: while a run waits at Gate 1, the operator may edit its steps (the
-- working copy of the template, this run only; the template is not changed).
-- Each saved edit is one revision, recorded by EXECUTION_TEMPLATE_MODIFIED
-- (working_copy_id, revision, previous_hash, content_hash, changed_fields), and
-- GATE1_APPROVED then names the revision it approved (UNIFICATION_PLAN §S2:
-- edits before Gate 1 are allowed, edits after it are refused).
--
-- 0 = the working copy is still the template as instantiated.
--
-- Run as case_owner (src/storage/migrate.py). Adding a column needs no new
-- grant: case_app's table-level privileges already cover it.

ALTER TABLE workflow_instances
    ADD COLUMN IF NOT EXISTS working_copy_revision INTEGER NOT NULL DEFAULT 0
        CHECK (working_copy_revision >= 0);
