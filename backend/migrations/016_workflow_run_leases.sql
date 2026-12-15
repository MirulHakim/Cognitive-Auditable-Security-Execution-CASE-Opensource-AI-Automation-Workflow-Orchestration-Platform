-- CASE — Workflow execution leases and gate decisions (Phase 1)
--
-- A lease records which process may write a run's state and checkpoints.
-- `generation` is the fencing token: it increases on every takeover, and a
-- writer that presents an older generation is rejected by
-- `case_checkpoint_fence()` (see 017).
--
-- Run as case_owner (src/storage/migrate.py). The app connects as case_app.
--
-- No foreign key from the lease to workflow_instances on purpose:
--   * the startup probe inserts a probe lease for a thread that has no run,
--     inside a transaction that is rolled back;
--   * the lease is a coordination record, not a child row of the run.
-- Orphan lease rows are prevented by the application, never by cascade deletes.
--
-- `probe` marks the startup probe's lease. The checkpoint trigger only accepts
-- a probe lease on a thread with no run, and only when the session holds the
-- matching `probe_nonce`. Normal execution never sets either column.
--
-- Reconciliation renewal: a worker extends its own lease inside the
-- reconciliation transaction (LeaseRepo.renew), and releases it in that same
-- transaction. The extension is bounded by WORKFLOW_RECONCILE_SECONDS, so a
-- stuck reconcile cannot hold a run forever.

CREATE TABLE IF NOT EXISTS workflow_run_leases (
    instance_id       UUID PRIMARY KEY,
    generation        BIGINT NOT NULL DEFAULT 1 CHECK (generation > 0),
    owner             TEXT NOT NULL CHECK (btrim(owner) <> ''),
    acquired_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    heartbeat_at      TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at        TIMESTAMPTZ NOT NULL,
    released_at       TIMESTAMPTZ,
    release_reason    TEXT,
    recovery_attempts INTEGER NOT NULL DEFAULT 0 CHECK (recovery_attempts >= 0),
    probe             BOOLEAN NOT NULL DEFAULT false,
    probe_nonce       TEXT,
    CHECK (expires_at > acquired_at),
    CHECK (NOT probe OR (probe_nonce IS NOT NULL AND btrim(probe_nonce) <> ''))
);

-- Recovery and the operator view scan lapsed leases only.
CREATE INDEX IF NOT EXISTS idx_run_leases_expiry
    ON workflow_run_leases (expires_at)
    WHERE released_at IS NULL;

-- One row per (run, gate). This is the executable record of a human decision:
-- recovery replays it and never reads Audit as input. `decided_by` has no
-- foreign key so that approval provenance survives operator deletion; the
-- operator id is kept exactly as it was at decision time.
CREATE TABLE IF NOT EXISTS workflow_gate_decisions (
    instance_id       UUID NOT NULL REFERENCES workflow_instances(instance_id) ON DELETE RESTRICT,
    gate              SMALLINT NOT NULL CHECK (gate IN (1, 2)),
    decision          TEXT NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED')),
    decided_by        TEXT NOT NULL CHECK (btrim(decided_by) <> ''),
    decided_by_role   TEXT NOT NULL CHECK (decided_by_role IN ('admin', 'operator', 'auditor')),
    comments          TEXT CHECK (comments IS NULL OR char_length(comments) <= 2000),
    comment_hash      TEXT,
    decided_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    generation        BIGINT NOT NULL CHECK (generation > 0),
    resume_attempts   INTEGER NOT NULL DEFAULT 0 CHECK (resume_attempts >= 0),
    resume_started_at TIMESTAMPTZ,
    resumed_at        TIMESTAMPTZ,
    PRIMARY KEY (instance_id, gate)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'case_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON workflow_run_leases TO case_app';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON workflow_gate_decisions TO case_app';
    END IF;
END $$;
