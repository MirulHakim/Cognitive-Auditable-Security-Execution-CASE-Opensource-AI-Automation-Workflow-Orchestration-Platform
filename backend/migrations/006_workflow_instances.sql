-- CASE — Workflow execution
-- 006: workflow_instances + step_runs (UNIFICATION_PLAN S2, D5, D7)
--
-- D7: templates can no longer contain an `approval` step. The only approval
-- points are the two fixed engine gates, recorded in step_runs as `gate_1` and
-- `gate_2` with the `gate` column set. The 17 template step types are listed
-- explicitly; `approval` is deliberately absent from that list.
--
-- D5: CANCELLED is a person's decision; FAILED is a system error. Both exist.

CREATE TABLE IF NOT EXISTS workflow_instances (
    instance_id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    template_id             UUID NOT NULL REFERENCES workflow_templates(template_id) ON DELETE RESTRICT,
    template_name           TEXT NOT NULL CHECK (btrim(template_name) <> ''),
    template_version        INTEGER NOT NULL CHECK (template_version > 0),
    steps                   JSONB NOT NULL CHECK (jsonb_typeof(steps) = 'array'),
    input                   JSONB NOT NULL DEFAULT '{}'::jsonb,
    status                  TEXT NOT NULL CHECK (status IN ('RUNNING', 'PAUSED', 'COMPLETED', 'REJECTED', 'CANCELLED', 'FAILED')),
    source                  TEXT NOT NULL DEFAULT 'WEB_APP'
                              CHECK (source IN ('GMAIL', 'TELEGRAM', 'WEB_FORM', 'WEB_APP', 'SYSTEM')),
    current_step            TEXT,
    cursor_index            INTEGER NOT NULL DEFAULT 0 CHECK (cursor_index >= 0),
    approved_template_hash  TEXT,
    executed_template_hash  TEXT,
    final_status            TEXT CHECK (final_status IS NULL OR final_status IN
                              ('DELIVERED', 'REJECTED_GATE1', 'REJECTED_GATE2', 'UNSUPPORTED', 'FAILED', 'CANCELLED')),
    failure_code            TEXT,
    created_by              TEXT REFERENCES operators(operator_id) ON DELETE SET NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at               TIMESTAMPTZ
);

ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS input JSONB DEFAULT '{}'::jsonb;
ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'WEB_APP';
ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS approved_template_hash TEXT;
ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS executed_template_hash TEXT;
ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS final_status TEXT;
ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS failure_code TEXT;
ALTER TABLE workflow_instances ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;

-- Existing rows predate these columns; normalise them once, then enforce the
-- same shape a fresh database gets from CREATE TABLE.
UPDATE workflow_instances SET input = '{}'::jsonb WHERE input IS NULL;
UPDATE workflow_instances SET source = 'WEB_APP' WHERE source IS NULL;
ALTER TABLE workflow_instances ALTER COLUMN input SET NOT NULL;
ALTER TABLE workflow_instances ALTER COLUMN source SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conrelid = 'workflow_instances'::regclass
                      AND conname = 'workflow_instances_final_status_check') THEN
        ALTER TABLE workflow_instances ADD CONSTRAINT workflow_instances_final_status_check
            CHECK (final_status IS NULL OR final_status IN
                   ('DELIVERED', 'REJECTED_GATE1', 'REJECTED_GATE2', 'UNSUPPORTED', 'FAILED', 'CANCELLED'));
    END IF;
END $$;

-- Replace the legacy status check (it did not know FAILED).
ALTER TABLE workflow_instances DROP CONSTRAINT IF EXISTS workflow_instances_status_check;
ALTER TABLE workflow_instances ADD CONSTRAINT workflow_instances_status_check
    CHECK (status IN ('RUNNING', 'PAUSED', 'COMPLETED', 'REJECTED', 'CANCELLED', 'FAILED'));

CREATE INDEX IF NOT EXISTS idx_workflow_instances_status ON workflow_instances (status);
CREATE INDEX IF NOT EXISTS idx_workflow_instances_template ON workflow_instances (template_id);
CREATE INDEX IF NOT EXISTS idx_workflow_instances_created ON workflow_instances (created_at DESC);

CREATE TABLE IF NOT EXISTS step_runs (
    run_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    instance_id  UUID NOT NULL REFERENCES workflow_instances(instance_id) ON DELETE CASCADE,
    step_id      TEXT NOT NULL,
    step_type    TEXT NOT NULL,
    gate         SMALLINT CHECK (gate IS NULL OR gate IN (1, 2)),
    status       TEXT NOT NULL CHECK (status IN ('COMPLETED', 'APPROVED', 'REJECTED', 'SIMULATED', 'FAILED')),
    performed_by TEXT REFERENCES operators(operator_id) ON DELETE SET NULL,
    result       JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (instance_id, step_id)
);

ALTER TABLE step_runs ADD COLUMN IF NOT EXISTS gate SMALLINT;

-- 17 template node types + the two fixed gate rows. No `approval` step type.
ALTER TABLE step_runs DROP CONSTRAINT IF EXISTS step_runs_step_type_check;
ALTER TABLE step_runs ADD CONSTRAINT step_runs_step_type_check
    CHECK (step_type IN (
        'review', 'validation', 'intake', 'document', 'notification',
        'trigger_webhook', 'trigger_cron', 'trigger_email', 'trigger_telegram',
        'llm_agent', 'agent_react', 'logic_condition', 'http_request',
        'document_reader', 'db_query', 'gmail', 'telegram',
        'gate_1', 'gate_2'
    ));

CREATE INDEX IF NOT EXISTS idx_step_runs_instance ON step_runs (instance_id, started_at);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON workflow_instances TO case_app';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON step_runs TO case_app';
    END IF;
END $$;

-- LangGraph's AsyncPostgresSaver owns these four tables. They are created once
-- by `python -m src.storage.checkpoint_setup` (run as case_owner); grant here
-- only when that setup has already run.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app')
       AND to_regclass('public.checkpoints') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations TO case_app';
    END IF;
END $$;
