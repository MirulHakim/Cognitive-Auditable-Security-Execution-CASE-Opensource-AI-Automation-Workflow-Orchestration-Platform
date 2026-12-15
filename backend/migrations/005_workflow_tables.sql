-- CASE — Workflow template store
-- 005: workflow_templates + template_reviews (UNIFICATION_PLAN S1, D6)
--
-- Existing rows are preserved. `template_hash` is nullable here because the
-- canonical hash is computed in Python (src/standardization/utils.py), not by
-- PostgreSQL; src/workflow/template_service.py backfills it on first read and
-- every write sets it. `based_on_version` records D6 lineage.

CREATE TABLE IF NOT EXISTS workflow_templates (
    template_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name             TEXT NOT NULL CHECK (btrim(name) <> ''),
    version          INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    steps            JSONB NOT NULL CHECK (jsonb_typeof(steps) = 'array'),
    origin           TEXT NOT NULL CHECK (origin IN ('MANUAL', 'AI_DRAFTED')),
    is_active        BOOLEAN NOT NULL DEFAULT FALSE,
    template_hash    TEXT,
    based_on_version INTEGER CHECK (based_on_version IS NULL OR based_on_version > 0),
    created_by       TEXT REFERENCES operators(operator_id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE workflow_templates ADD COLUMN IF NOT EXISTS template_hash TEXT;
ALTER TABLE workflow_templates ADD COLUMN IF NOT EXISTS based_on_version INTEGER;

CREATE INDEX IF NOT EXISTS idx_workflow_templates_origin ON workflow_templates (origin);
CREATE INDEX IF NOT EXISTS idx_workflow_templates_active ON workflow_templates (is_active);
CREATE INDEX IF NOT EXISTS idx_workflow_templates_name ON workflow_templates (lower(name), version DESC);

CREATE TABLE IF NOT EXISTS template_reviews (
    review_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    template_id  UUID NOT NULL REFERENCES workflow_templates(template_id) ON DELETE CASCADE,
    status       TEXT NOT NULL CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')),
    reviewed_by  TEXT REFERENCES operators(operator_id) ON DELETE SET NULL,
    comments     TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_template_reviews_template
    ON template_reviews (template_id, created_at DESC);

-- Approvals are found by a LATERAL "latest review" join, which is only fast
-- with this partial index as the review history grows.
CREATE INDEX IF NOT EXISTS idx_template_reviews_latest
    ON template_reviews (template_id, created_at DESC, review_id DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON workflow_templates TO case_app';
        EXECUTE 'GRANT SELECT, INSERT ON template_reviews TO case_app';
    END IF;
END $$;
