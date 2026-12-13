"""CASE — workflow instance and step-run persistence (async)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from ..storage.database import Database
from .schemas import iso_utc

INSTANCE_SELECT = """
SELECT instance_id, template_id, historical_template_id, template_lineage_id,
       template_name, template_version, steps, status,
       source, current_step, cursor_index, input, approved_template_hash,
       executed_template_hash, final_status, failure_code, created_by, created_at,
       updated_at, closed_at, ai_decision, working_copy_revision
  FROM workflow_instances
"""

STEP_RUN_SELECT = """
SELECT run_id, instance_id, step_id, step_type, gate, status, performed_by, result,
       started_at, finished_at
  FROM step_runs
"""


def _json(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def instance_to_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "instanceId": str(row["instance_id"]),
        # The live reference becomes NULL after a permanent template delete.
        "templateId": str(row["template_id"]) if row.get("template_id") else None,
        # The original version and lineage stay for historical readability.
        "historicalTemplateId": (
            str(row["historical_template_id"])
            if row.get("historical_template_id")
            else None
        ),
        "templateLineageId": (
            str(row["template_lineage_id"]) if row.get("template_lineage_id") else None
        ),
        "templateName": row["template_name"],
        "templateVersion": int(row["template_version"]),
        "steps": list(_json(row["steps"]) or []),
        "status": row["status"],
        "source": row.get("source") or "WEB_APP",
        "currentStep": row["current_step"],
        "cursorIndex": int(row["cursor_index"]),
        "input": _json(row["input"]) or {},
        "approvedTemplateHash": row.get("approved_template_hash"),
        "executedTemplateHash": row.get("executed_template_hash"),
        "finalStatus": row.get("final_status"),
        "failureCode": row.get("failure_code"),
        "createdBy": row.get("created_by"),
        "createdAt": iso_utc(row["created_at"]),
        "updatedAt": iso_utc(row["updated_at"]),
        "closedAt": iso_utc(row.get("closed_at")),
        # Why the AI chose this template (016); None for a hand-started run.
        "aiDecision": _json(row.get("ai_decision")),
        # Edits made to this run's steps at Gate 1 (017); 0 = as instantiated.
        "workingCopyRevision": int(row.get("working_copy_revision") or 0),
    }


def step_run_to_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "runId": str(row["run_id"]),
        "instanceId": str(row["instance_id"]),
        "stepId": row["step_id"],
        "stepType": row["step_type"],
        "status": row["status"],
        "performedBy": row.get("performed_by"),
        "result": _json(row["result"]) or {},
        "startedAt": iso_utc(row["started_at"]),
        "finishedAt": iso_utc(row["finished_at"]),
    }


class InstanceRepo:
    def __init__(self, database: Database) -> None:
        self._db = database

    @asynccontextmanager
    async def _session(self, session: AsyncConnection | None) -> AsyncIterator[AsyncConnection]:
        if session is not None:
            yield session
            return
        async with self._db.connection() as conn:
            yield conn

    async def _one(self, conn: AsyncConnection, sql: str, params: Any = None) -> dict[str, Any] | None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    async def _all(self, conn: AsyncConnection, sql: str, params: Any = None) -> list[dict[str, Any]]:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()

    async def create(
        self,
        *,
        template_id: str,
        historical_template_id: str,
        template_lineage_id: str,
        template_name: str,
        template_version: int,
        steps: list[dict[str, Any]],
        input_data: dict[str, str],
        created_by: str | None,
        approved_template_hash: str,
        executed_template_hash: str,
        source: str = "WEB_APP",
        instance_id: str | None = None,
        ai_decision: dict[str, Any] | None = None,
        session: AsyncConnection | None = None,
    ) -> dict[str, Any]:
        columns = (
            "template_id, historical_template_id, template_lineage_id, template_name, "
            "template_version, steps, status, source, current_step, cursor_index, input, "
            "approved_template_hash, executed_template_hash, created_by, ai_decision"
        )
        values = (
            "%s, %s, %s, %s, %s, %s::jsonb, 'RUNNING', %s, NULL, 0, %s::jsonb, "
            "%s, %s, %s, %s::jsonb"
        )
        params: list[Any] = [
            template_id,
            historical_template_id,
            template_lineage_id,
            template_name,
            template_version,
            json.dumps(steps),
            source,
            json.dumps(input_data),
            approved_template_hash,
            executed_template_hash,
            created_by,
            json.dumps(ai_decision) if ai_decision is not None else None,
        ]
        if instance_id:
            # Ingress supplies the request id, so audit, instance and thread agree.
            columns = f"instance_id, {columns}"
            values = f"%s::uuid, {values}"
            params.insert(0, instance_id)
        async with self._session(session) as conn:
            row = await self._one(
                conn,
                f"INSERT INTO workflow_instances ({columns}) VALUES ({values}) "
                "RETURNING instance_id",
                tuple(params),
            )
            assert row is not None
            created = await self._one(
                conn, f"{INSTANCE_SELECT} WHERE instance_id = %s", (row["instance_id"],)
            )
        assert created is not None
        return instance_to_json(created)

    async def get(
        self, instance_id: str, *, session: AsyncConnection | None = None, for_update: bool = False
    ) -> dict[str, Any] | None:
        async with self._session(session) as conn:
            suffix = " FOR UPDATE" if for_update else ""
            row = await self._one(conn, f"{INSTANCE_SELECT} WHERE instance_id = %s{suffix}", (instance_id,))
        return instance_to_json(row) if row else None

    async def list(self, filters: dict[str, str]) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if filters.get("status"):
            where.append("status = %s")
            params.append(filters["status"])
        if filters.get("template_id"):
            where.append("template_id = %s")
            params.append(filters["template_id"])
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        async with self._db.connection() as conn:
            rows = await self._all(conn, f"{INSTANCE_SELECT} {clause} ORDER BY created_at DESC", params)
        return [instance_to_json(row) for row in rows]

    async def update_working_copy(
        self,
        instance_id: str,
        *,
        steps: list[dict[str, Any]],
        content_hash: str,
        revision: int,
        session: AsyncConnection | None = None,
    ) -> None:
        """Store an edited working copy (Gate 1 only; the caller checks that).

        The approved and executed hashes both become the edited copy's hash:
        Gate 1 approves this content, and this content is what runs.
        """
        async with self._session(session) as conn:
            await conn.execute(
                "UPDATE workflow_instances SET steps = %s::jsonb, "
                "       approved_template_hash = %s, executed_template_hash = %s, "
                "       working_copy_revision = %s, updated_at = now() "
                " WHERE instance_id = %s",
                (json.dumps(steps), content_hash, content_hash, revision, instance_id),
            )

    async def update(
        self,
        instance_id: str,
        *,
        status: str,
        current_step: str | None,
        cursor: int,
        final_status: str | None = None,
        failure_code: str | None = None,
        closed: bool = False,
        if_open: bool = False,
        input_data: dict[str, Any] | None = None,
        owned_by: tuple[int, str] | None = None,
        session: AsyncConnection | None = None,
    ) -> bool:
        """Write the run's position; return whether a row was written.

        ``if_open`` makes the write conditional on ``closed_at IS NULL``, so a
        late reconcile cannot overwrite a cancellation or a failure that landed
        while the graph was still executing.

        ``owned_by`` adds the Phase 1 lease check to the statement itself. The
        caller has already verified and locked the lease with ``FOR SHARE``;
        this is defence in depth, so a future refactor cannot drop the check.
        """
        ownership_sql = ""
        ownership_params: tuple[Any, ...] = ()
        if owned_by is not None:
            generation, owner = owned_by
            ownership_sql = (
                " AND EXISTS (SELECT 1 FROM workflow_run_leases l "
                "              WHERE l.instance_id = workflow_instances.instance_id "
                "                AND l.generation = %s AND l.owner = %s "
                "                AND l.released_at IS NULL "
                "                AND l.expires_at > clock_timestamp())"
            )
            ownership_params = (generation, owner)
        async with self._session(session) as conn:
            cur = await conn.execute(
                "UPDATE workflow_instances SET status = %s, current_step = %s, cursor_index = %s, "
                "       final_status = %s, failure_code = %s, "
                "       input = input || %s::jsonb, "
                "       closed_at = CASE WHEN %s THEN now() ELSE closed_at END, "
                "       updated_at = now() "
                " WHERE instance_id = %s AND (%s = FALSE OR closed_at IS NULL)"
                + ownership_sql,
                (
                    status,
                    current_step,
                    cursor,
                    final_status,
                    failure_code,
                    json.dumps(input_data or {}),
                    closed,
                    instance_id,
                    if_open,
                )
                + ownership_params,
            )
            return cur.rowcount > 0

    async def record_step_run(
        self,
        *,
        instance_id: str,
        step_id: str,
        step_type: str,
        status: str,
        performed_by: str | None,
        result: dict[str, Any],
        gate: int | None = None,
        session: AsyncConnection | None = None,
    ) -> None:
        async with self._session(session) as conn:
            await conn.execute(
                # clock_timestamp(), not the column default now(): after Phase 1
                # all events of one reconcile are written in one transaction,
                # and now() would give every row the same start time. Step order
                # in the run timeline comes from this column.
                "INSERT INTO step_runs "
                "  (instance_id, step_id, step_type, gate, status, performed_by, result, started_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()) "
                "ON CONFLICT (instance_id, step_id) DO UPDATE "
                "   SET status = EXCLUDED.status, performed_by = EXCLUDED.performed_by, "
                "       result = EXCLUDED.result, gate = EXCLUDED.gate, "
                "       finished_at = clock_timestamp()",
                (instance_id, step_id, step_type, gate, status, performed_by, json.dumps(result)),
            )

    async def step_run_keys(
        self, instance_id: str, *, session: AsyncConnection | None = None
    ) -> set[tuple[str, str]]:
        """(step id, status) pairs already recorded, read in the caller's tx."""
        async with self._session(session) as conn:
            rows = await self._all(
                conn,
                "SELECT step_id, status FROM step_runs WHERE instance_id = %s",
                (instance_id,),
            )
        return {(str(row["step_id"]), str(row["status"])) for row in rows}

    async def record_gate_decision(
        self,
        *,
        instance_id: str,
        gate: int,
        decision: str,
        decided_by: str,
        decided_by_role: str,
        comments: str | None,
        comment_hash: str | None,
        generation: int,
        session: AsyncConnection | None = None,
    ) -> bool:
        """Persist the executable copy of a human gate decision.

        Written in the same transaction as the status transition. A second
        decision for the same gate keeps the first row; the status guard has
        already refused the request before this is reached.
        """
        async with self._session(session) as conn:
            cur = await conn.execute(
                "INSERT INTO workflow_gate_decisions "
                "  (instance_id, gate, decision, decided_by, decided_by_role, "
                "   comments, comment_hash, generation) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (instance_id, gate) DO NOTHING",
                (
                    instance_id,
                    int(gate),
                    decision,
                    decided_by,
                    decided_by_role,
                    comments,
                    comment_hash,
                    int(generation),
                ),
            )
            return cur.rowcount > 0

    async def gate_decision(
        self, instance_id: str, gate: int
    ) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await self._one(
                conn,
                "SELECT instance_id, gate, decision, decided_by, decided_by_role, "
                "       comments, comment_hash, decided_at, generation, "
                "       resume_attempts, resume_started_at, resumed_at "
                "  FROM workflow_gate_decisions "
                " WHERE instance_id = %s AND gate = %s",
                (instance_id, int(gate)),
            )
        if row is None:
            return None
        return {
            "gate": int(row["gate"]),
            "decision": row["decision"],
            "decidedBy": row["decided_by"],
            "decidedByRole": row["decided_by_role"],
            "comments": row["comments"],
            "decidedAt": iso_utc(row["decided_at"]),
            "generation": int(row["generation"]),
            "resumeAttempts": int(row["resume_attempts"]),
            "resumeStartedAt": iso_utc(row.get("resume_started_at")),
            "resumedAt": iso_utc(row.get("resumed_at")),
        }

    async def step_runs(self, instance_id: str) -> list[dict[str, Any]]:
        async with self._db.connection() as conn:
            rows = await self._all(
                conn,
                f"{STEP_RUN_SELECT} WHERE instance_id = %s ORDER BY started_at ASC, run_id ASC",
                (instance_id,),
            )
        return [step_run_to_json(row) for row in rows]

    async def step_run(self, instance_id: str, step_id: str) -> dict[str, Any] | None:
        async with self._db.connection() as conn:
            row = await self._one(
                conn,
                f"{STEP_RUN_SELECT} WHERE instance_id = %s AND step_id = %s",
                (instance_id, step_id),
            )
        return step_run_to_json(row) if row else None


__all__ = ["InstanceRepo", "instance_to_json", "step_run_to_json", "INSTANCE_SELECT", "STEP_RUN_SELECT"]
