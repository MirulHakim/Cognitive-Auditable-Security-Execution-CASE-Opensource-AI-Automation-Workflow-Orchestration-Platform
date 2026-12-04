const INSTANCE_COLUMNS = `instance_id, template_id, template_name, template_version, steps,
  status, current_step, cursor_index, input, created_by, created_at, updated_at`;
function toInstance(row) {
    return {
        instanceId: row.instance_id,
        templateId: row.template_id,
        templateName: row.template_name,
        templateVersion: row.template_version,
        steps: row.steps,
        status: row.status,
        currentStep: row.current_step,
        cursorIndex: row.cursor_index,
        input: row.input ?? {},
        createdBy: row.created_by,
        createdAt: row.created_at.toISOString(),
        updatedAt: row.updated_at.toISOString(),
    };
}
function toStepRun(row) {
    return {
        runId: row.run_id,
        instanceId: row.instance_id,
        stepId: row.step_id,
        stepType: row.step_type,
        status: row.status,
        performedBy: row.performed_by,
        result: row.result,
        startedAt: row.started_at.toISOString(),
        finishedAt: row.finished_at.toISOString(),
    };
}
/** Parameterised SQL only; steps snapshot and run results travel as JSONB. */
export class PostgresExecutionRepository {
    pool;
    constructor(pool) {
        this.pool = pool;
    }
    async create(record) {
        const result = await this.pool.query(`INSERT INTO workflow_instances
         (template_id, template_name, template_version, steps, status, current_step, cursor_index, input, created_by)
       VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8::jsonb, $9)
       RETURNING ${INSTANCE_COLUMNS}`, [
            record.templateId,
            record.templateName,
            record.templateVersion,
            JSON.stringify(record.steps),
            record.status,
            record.currentStep,
            record.cursorIndex,
            JSON.stringify(record.input ?? {}),
            record.createdBy,
        ]);
        return toInstance(result.rows[0]);
    }
    async list(filters) {
        const result = await this.pool.query(`SELECT ${INSTANCE_COLUMNS}
       FROM workflow_instances
       WHERE ($1::text IS NULL OR status = $1)
         AND ($2::uuid IS NULL OR template_id = $2)
       ORDER BY created_at DESC`, [filters.status ?? null, filters.templateId ?? null]);
        return result.rows.map(toInstance);
    }
    async getById(id) {
        const result = await this.pool.query(`SELECT ${INSTANCE_COLUMNS} FROM workflow_instances WHERE instance_id = $1`, [id]);
        return result.rows[0] ? toInstance(result.rows[0]) : null;
    }
    async getStepRuns(instanceId) {
        const result = await this.pool.query(`SELECT run_id, instance_id, step_id, step_type, status, performed_by, result, started_at, finished_at
       FROM step_runs
       WHERE instance_id = $1
       ORDER BY started_at ASC, run_id ASC`, [instanceId]);
        return result.rows.map(toStepRun);
    }
    async update(id, patch) {
        const result = await this.pool.query(`UPDATE workflow_instances
       SET status = $1, current_step = $2, cursor_index = $3, updated_at = now()
       WHERE instance_id = $4`, [patch.status, patch.currentStep, patch.cursorIndex, id]);
        return (result.rowCount ?? 0) > 0;
    }
    async recordStepRun(event) {
        await this.pool.query(`INSERT INTO step_runs (instance_id, step_id, step_type, status, performed_by, result)
       VALUES ($1, $2, $3, $4, $5, $6::jsonb)
       ON CONFLICT (instance_id, step_id)
       DO UPDATE SET status = EXCLUDED.status,
                     performed_by = EXCLUDED.performed_by,
                     result = EXCLUDED.result,
                     finished_at = now()`, [
            event.instanceId,
            event.stepId,
            event.stepType,
            event.status,
            event.performedBy,
            JSON.stringify(event.result),
        ]);
    }
    async close() {
        await this.pool.end();
    }
}
//# sourceMappingURL=pgExecutionRepo.js.map