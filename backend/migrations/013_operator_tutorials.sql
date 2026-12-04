-- CASE — first-timer guided tutorials
-- 013: per-account tour progress on operators
--
-- One array of section keys per account. It lives on the operator row (not in
-- localStorage) so a new member starts clean on every browser and the state
-- survives backend restarts and container rebuilds. Existing members keep an
-- empty array: they have not been shown the new walkthroughs yet.
--
-- Run as case_owner (src/storage/migrate.py). case_app already holds
-- table-level UPDATE on operators from 004, which covers new columns.

ALTER TABLE operators
    ADD COLUMN IF NOT EXISTS completed_tutorials JSONB NOT NULL DEFAULT '[]'::jsonb;

-- Keep the column honest: the application only ever appends string keys.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'operators'::regclass
                      AND conname = 'operators_completed_tutorials_check') THEN
        ALTER TABLE operators ADD CONSTRAINT operators_completed_tutorials_check
            CHECK (jsonb_typeof(completed_tutorials) = 'array');
    END IF;
END $$;
