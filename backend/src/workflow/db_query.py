"""CASE — the only SQL a `db_query` node may run.

Table and column names come from fixed constants, never from the template, so a
node cannot read an arbitrary table or inject SQL. The filter value is always a
bound parameter and the result is capped.
"""

from __future__ import annotations

from typing import Any

from ..storage.database import Database
from .schemas import QUERY_COLUMNS, QUERYABLE_TABLES


class QueryNotAllowed(Exception):
    pass


async def run_query(
    database: Database, table: str, column: str, value: str, limit: int
) -> list[dict[str, Any]]:
    if table not in QUERYABLE_TABLES:
        raise QueryNotAllowed("table not allowed")
    columns = QUERY_COLUMNS[table]
    if column and column not in {part.strip() for part in columns.split(",")}:
        raise QueryNotAllowed("column not allowed")
    capped = max(1, min(int(limit or 10), 50))
    sql = f"SELECT {columns} FROM {table}"  # noqa: S608 - both parts are constants
    params: list[Any] = []
    if value != "":
        sql += f" WHERE {column}::text = %s"
        params.append(value)
    sql += " LIMIT %s"
    params.append(capped)
    async with database.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
            names = [item.name for item in cur.description or []]
    return [dict(zip(names, row)) for row in rows]


__all__ = ["run_query", "QueryNotAllowed"]
