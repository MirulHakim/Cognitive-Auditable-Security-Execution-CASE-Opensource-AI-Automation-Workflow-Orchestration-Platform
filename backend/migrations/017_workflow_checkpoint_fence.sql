-- CASE — Checkpoint write fence (Phase 1)
--
-- Rejects a checkpoint write whose writer does not own the run.
--
-- Every checkpoint write now needs a live lease. A lease row may be marked
-- `probe = true`; that is the startup probe's explicit, nonce-bound
-- authorization for a thread that has no workflow instance. There is no
-- "unknown thread" free pass: a thread with neither a run nor a probe lease
-- is rejected exactly like a run with no lease.
--
-- Rollout: this file creates the trigger FUNCTION and an install procedure.
-- It does not attach the triggers, because the fence and
-- WORKFLOW_FENCE_ENABLED must be switched on in the same window: while the
-- flag is off the app writes checkpoints without a lease token, so an active
-- trigger would reject every run. Attach the triggers with:
--
--     set CASE_MIGRATION_URL=postgresql://case_owner:...@127.0.0.1:5433/case_workflow_db
--     python -m src.storage.fence_setup
--
-- That command also backfills a lapsed lease for every open run, so the first
-- worker to touch a run must take over (generation 2).
--
-- Deletion is not part of the contract. No application path deletes a
-- checkpoint row: LangGraph's `adelete_thread` / `prune(strategy="delete")`
-- are refused by `FencedPostgresSaver`, and the DELETE branch below rejects
-- any direct delete with the same 45001 code as a fence rejection. History is
-- therefore never erased behind the fence's back, not even by a writer that
-- still owns the run.
--
-- Rollout order matters (they are not interchangeable):
--   1. stop every workflow worker;
--   2. run this migration and `python -m src.storage.fence_setup`;
--   3. set WORKFLOW_FENCE_ENABLED=true;
--   4. start the workers.
-- Flags-off workers still write checkpoints without a lease token, so a fence
-- installed under running workers would reject their writes. A stop is needed
-- because the backfill also marks every RUNNING run's lease as lapsed: the
-- worker that was mid-run no longer owns it and must take over (generation 2)
-- after the restart.
--
-- Run as case_owner (src/storage/migrate.py).

CREATE OR REPLACE FUNCTION case_checkpoint_fence() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    thread_uuid       uuid;
    lease_record      workflow_run_leases%ROWTYPE;
    writer_generation text := current_setting('case.lease_generation', true);
    writer_owner      text := current_setting('case.lease_owner', true);
    probe_nonce       text := current_setting('case.lease_probe_nonce', true);
    run_exists        boolean;
BEGIN
    -- Checkpoint rows are immutable. A DELETE trigger has no NEW row, so this
    -- branch comes first. Deleting would erase run history without any fence
    -- check, and no application path needs it (see the header).
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'checkpoint delete rejected: checkpoint rows are immutable'
              USING ERRCODE = '45001';
    END IF;

    IF NEW.thread_id IS NULL OR NEW.thread_id = '' THEN
        RAISE EXCEPTION 'checkpoint write rejected: empty thread id'
              USING ERRCODE = '45001';
    END IF;

    -- Canonical RFC 4122 text form only: lower-case hex, hyphenated, no braces
    -- and no surrounding whitespace. `::uuid` alone would also accept upper
    -- case, braces and the unhyphenated 32-character form, so one execution id
    -- could reach the table in several shapes. Reject those with the same
    -- stable code as every other fence rejection, before any cast runs.
    IF NEW.thread_id !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
        RAISE EXCEPTION 'checkpoint write rejected: malformed or noncanonical thread id'
              USING ERRCODE = '45001';
    END IF;

    -- Convert once. The regex above already proved the shape, so this cannot
    -- raise 22P02 (invalid_text_representation) and leak an unrelated fault.
    BEGIN
        thread_uuid := NEW.thread_id::uuid;
    EXCEPTION
        WHEN invalid_text_representation THEN
            RAISE EXCEPTION 'checkpoint write rejected: malformed thread id'
                  USING ERRCODE = '45001';
    END;

    -- uuid = uuid keeps the primary-key index usable. FOR SHARE serialises
    -- this write with claim, heartbeat, takeover, release and cancel.
    SELECT * INTO lease_record
      FROM workflow_run_leases
     WHERE instance_id = thread_uuid
       FOR SHARE;

    -- Fail closed for every thread, known or not: no lease, no write.
    IF NOT FOUND THEN
        RAISE EXCEPTION 'checkpoint write rejected: no lease for this thread'
              USING ERRCODE = '45001';
    END IF;

    IF writer_generation IS NULL OR btrim(writer_generation) = ''
       OR writer_owner IS NULL OR btrim(writer_owner) = '' THEN
        RAISE EXCEPTION 'checkpoint write rejected: no lease token'
              USING ERRCODE = '45001';
    END IF;
    -- Separate statement: never let a non-numeric token reach ::bigint.
    IF writer_generation !~ '^[0-9]{1,18}$' THEN
        RAISE EXCEPTION 'checkpoint write rejected: invalid lease generation'
              USING ERRCODE = '45001';
    END IF;
    IF writer_generation::bigint <> lease_record.generation
       OR writer_owner <> lease_record.owner
       OR lease_record.released_at IS NOT NULL
       -- clock_timestamp(), not now(): now() is fixed at transaction
       -- start, so a writer that waited on the row lock could otherwise
       -- pass an expiry check after the lease had already lapsed.
       OR lease_record.expires_at <= clock_timestamp() THEN
        RAISE EXCEPTION 'checkpoint write rejected: stale or invalid lease'
              USING ERRCODE = '45001';
    END IF;

    IF lease_record.probe THEN
        -- Probe-only authorization: the lease carries a random nonce that the
        -- probe also sets in its session. It cannot be used on a real run, and
        -- normal execution never creates a probe lease.
        IF probe_nonce IS NULL
           OR lease_record.probe_nonce IS NULL
           OR probe_nonce <> lease_record.probe_nonce THEN
            RAISE EXCEPTION 'checkpoint write rejected: probe lease without authorization'
                  USING ERRCODE = '45001';
        END IF;
        SELECT EXISTS (
            SELECT 1 FROM workflow_instances WHERE instance_id = thread_uuid
        ) INTO run_exists;
        IF run_exists THEN
            RAISE EXCEPTION 'checkpoint write rejected: probe lease on a real run'
                  USING ERRCODE = '45001';
        END IF;
        RETURN NEW;
    END IF;

    -- A normal lease must belong to a real run.
    SELECT EXISTS (
        SELECT 1 FROM workflow_instances WHERE instance_id = thread_uuid
    ) INTO run_exists;
    IF NOT run_exists THEN
        RAISE EXCEPTION 'checkpoint write rejected: thread has no workflow run'
              USING ERRCODE = '45001';
    END IF;
    RETURN NEW;
END $$;

-- A probe lease may only be written while the session already holds its
-- nonce, and the probe flag can never be flipped later. This stops a stray
-- INSERT from turning an ordinary lease into a probe lease.
CREATE OR REPLACE FUNCTION case_lease_probe_guard() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    session_nonce text := current_setting('case.lease_probe_nonce', true);
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.probe IS DISTINCT FROM OLD.probe THEN
        RAISE EXCEPTION 'lease rejected: the probe flag cannot change'
              USING ERRCODE = '45001';
    END IF;
    IF NEW.probe THEN
        IF NEW.probe_nonce IS NULL
           OR session_nonce IS NULL
           OR session_nonce <> NEW.probe_nonce THEN
            RAISE EXCEPTION 'lease rejected: probe lease needs the probe nonce'
                  USING ERRCODE = '45001';
        END IF;
    END IF;
    RETURN NEW;
END $$;

-- Installs the checkpoint triggers (INSERT, UPDATE and DELETE), the lease
-- probe guard and gives every open run a lapsed generation-1 lease. Repeatable:
-- triggers are replaced, and an existing lease is never overwritten
-- (NOT EXISTS + ON CONFLICT DO NOTHING).
CREATE OR REPLACE FUNCTION case_install_checkpoint_fence()
RETURNS TABLE (triggers_installed integer, leases_backfilled integer)
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    installed integer := 0;
    filled integer := 0;
BEGIN
    IF to_regclass('public.checkpoints') IS NULL
       OR to_regclass('public.checkpoint_blobs') IS NULL
       OR to_regclass('public.checkpoint_writes') IS NULL THEN
        RAISE EXCEPTION 'checkpoint tables are missing: run src.storage.checkpoint_setup first'
              USING ERRCODE = '55000';
    END IF;

    -- INSERT and UPDATE are fenced; DELETE is refused outright by the same
    -- function. The startup probe checks all three events on every table.
    DROP TRIGGER IF EXISTS case_checkpoints_fence ON checkpoints;
    CREATE TRIGGER case_checkpoints_fence
        BEFORE INSERT OR UPDATE OR DELETE ON checkpoints
        FOR EACH ROW EXECUTE FUNCTION case_checkpoint_fence();
    installed := installed + 1;

    DROP TRIGGER IF EXISTS case_checkpoint_blobs_fence ON checkpoint_blobs;
    CREATE TRIGGER case_checkpoint_blobs_fence
        BEFORE INSERT OR UPDATE OR DELETE ON checkpoint_blobs
        FOR EACH ROW EXECUTE FUNCTION case_checkpoint_fence();
    installed := installed + 1;

    DROP TRIGGER IF EXISTS case_checkpoint_writes_fence ON checkpoint_writes;
    CREATE TRIGGER case_checkpoint_writes_fence
        BEFORE INSERT OR UPDATE OR DELETE ON checkpoint_writes
        FOR EACH ROW EXECUTE FUNCTION case_checkpoint_fence();
    installed := installed + 1;

    DROP TRIGGER IF EXISTS case_run_leases_probe_guard ON workflow_run_leases;
    CREATE TRIGGER case_run_leases_probe_guard
        BEFORE INSERT OR UPDATE ON workflow_run_leases
        FOR EACH ROW EXECUTE FUNCTION case_lease_probe_guard();
    installed := installed + 1;

    -- Already lapsed, so nobody can write with generation 1. expired_at is
    -- older than acquired_at would violate the table check, hence the offset.
    INSERT INTO workflow_run_leases
        (instance_id, generation, owner, acquired_at, heartbeat_at, expires_at)
    SELECT i.instance_id,
           1,
           'rollout-backfill',
           clock_timestamp() - interval '1 second',
           clock_timestamp() - interval '1 second',
           clock_timestamp()
      FROM workflow_instances i
     WHERE i.status IN ('RUNNING', 'PAUSED')
       AND NOT EXISTS (
           SELECT 1 FROM workflow_run_leases l WHERE l.instance_id = i.instance_id
       )
    ON CONFLICT (instance_id) DO NOTHING;
    GET DIAGNOSTICS filled = ROW_COUNT;

    RETURN QUERY SELECT installed, filled;
END $$;

-- Only the table owner installs the fence.
REVOKE ALL ON FUNCTION case_install_checkpoint_fence() FROM PUBLIC;
