import pg from "pg";
export function createPool(connectionString) {
    return new pg.Pool({
        connectionString,
        max: 10,
        idleTimeoutMillis: 30_000,
        connectionTimeoutMillis: 5_000,
    });
}
//# sourceMappingURL=pool.js.map