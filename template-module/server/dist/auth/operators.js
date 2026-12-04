/** True while the member may still access the workspace. */
export const isActive = (operator) => operator.revokedAt === null;
export const ROLES = ["admin", "operator", "auditor"];
/** Roles an admin may hand out. Admin itself is provisioned outside this module. */
export const INVITABLE_ROLES = ["operator", "auditor"];
export const PERMISSIONS = [
    "template:read",
    "template:create",
    "template:generate",
    "template:edit",
    "template:deactivate",
    "template:approve",
    "workflow:read",
    "workflow:start",
    "workflow:respond",
    "workflow:cancel",
    "users:manage",
];
const READ_ONLY = ["template:read", "workflow:read"];
/**
 * Authorisation matrix. The server checks this on every mutating route; the UI
 * merely mirrors it. Auditors are the only role that cannot mutate anything.
 */
export const ROLE_PERMISSIONS = {
    auditor: READ_ONLY,
    operator: [
        ...READ_ONLY,
        "template:create",
        "template:generate",
        "template:edit",
        "template:deactivate",
        "template:approve",
        "workflow:start",
        "workflow:respond",
        "workflow:cancel",
    ],
    // Admin is a superset: every operator permission plus member management.
    admin: PERMISSIONS,
};
export function hasPermission(role, permission) {
    return (ROLE_PERMISSIONS[role] ?? []).includes(permission);
}
export function permissionsFor(role) {
    return ROLE_PERMISSIONS[role] ?? [];
}
const COLUMNS = "operator_id, display_name, email, role, revoked_at";
const toOperator = (row) => ({
    id: row.operator_id,
    displayName: row.display_name,
    email: row.email,
    role: row.role,
    revokedAt: row.revoked_at ? row.revoked_at.toISOString() : null,
});
/** Resolves operators from the `operators` table (seeded by the migrations). */
export class PostgresOperatorDirectory {
    pool;
    constructor(pool) {
        this.pool = pool;
    }
    async resolve(identifier) {
        const result = await this.pool.query(`SELECT ${COLUMNS} FROM operators
        WHERE operator_id = $1 OR lower(email) = lower($1)
        LIMIT 1`, [identifier]);
        const row = result.rows[0];
        return row ? toOperator(row) : null;
    }
    async findById(id) {
        const result = await this.pool.query(`SELECT ${COLUMNS} FROM operators WHERE operator_id = $1`, [id]);
        const row = result.rows[0];
        return row ? toOperator(row) : null;
    }
    async list() {
        const result = await this.pool.query(`SELECT ${COLUMNS} FROM operators ORDER BY revoked_at NULLS FIRST, display_name`);
        return result.rows.map(toOperator);
    }
    async create(input) {
        const result = await this.pool.query(`INSERT INTO operators (operator_id, display_name, email, role)
       VALUES ($1, $2, $3, $4)
       RETURNING ${COLUMNS}`, [input.id, input.displayName, input.email, input.role]);
        const row = result.rows[0];
        if (!row)
            throw new Error("Operator insert returned no row.");
        return toOperator(row);
    }
    async setRole(id, role) {
        const result = await this.pool.query(`UPDATE operators SET role = $2 WHERE operator_id = $1
       RETURNING ${COLUMNS}`, [id, role]);
        const row = result.rows[0];
        return row ? toOperator(row) : null;
    }
    /** Soft delete: access ends, the row (and every reference to it) survives. */
    async revoke(id) {
        const result = await this.pool.query(`UPDATE operators SET revoked_at = now()
        WHERE operator_id = $1 AND revoked_at IS NULL
       RETURNING ${COLUMNS}`, [id]);
        const row = result.rows[0];
        return row ? toOperator(row) : null;
    }
    /** Re-whitelists a revoked member: same id, so their history stays attached. */
    async reactivate(id, input) {
        const result = await this.pool.query(`UPDATE operators
          SET revoked_at = NULL, display_name = $2, email = $3, role = $4
        WHERE operator_id = $1
       RETURNING ${COLUMNS}`, [id, input.displayName, input.email, input.role]);
        const row = result.rows[0];
        return row ? toOperator(row) : null;
    }
}
//# sourceMappingURL=operators.js.map