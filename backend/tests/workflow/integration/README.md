# Workflow Engine integration tests — real PostgreSQL

These tests run the real `InstanceService` against a real PostgreSQL server: the
real migrations, the real `AsyncPostgresSaver` checkpointer and the real audit
repository. Nothing here is mocked at the checkpointer or the database — a run
that "resumed" from `MemorySaver` would prove nothing about surviving a restart.

## Setup

1. Start PostgreSQL (the compose file publishes it on 5433):

   ```bash
   docker compose up -d
   ```

2. The roles `case_owner` and `case_app` must exist. The container applies
   `backend/db/init/01_roles.sql` on first start.

3. Point the suite at the admin connection:

   ```bash
   export CASE_TEST_ADMIN_URL='postgresql://postgres:postgres@127.0.0.1:5433/postgres'
   export CASE_TEST_OWNER_PASSWORD='case_owner_dev'   # default when unset
   export CASE_TEST_APP_PASSWORD='case_app_dev'       # default when unset
   ```

   Without `CASE_TEST_ADMIN_URL` the fixtures try `127.0.0.1:5433` and then
   `127.0.0.1:5432`. If neither answers, the whole directory *skips* with the
   reason (57 skipped in the last run) — it never passes without a database.

## Which database is touched

- The only database the suite creates and drops is `case_test_workflow`
  (`TEST_DB` in `conftest.py`), once per pytest run, with
  `DROP DATABASE … WITH (FORCE)`.
- The admin URL is used only to `CREATE`/`DROP` that database, to create the
  four checkpointer tables as `case_owner`, and to `GRANT` them to `case_app`.
- Every `Database` fixture connects to `case_test_workflow` as `case_app`; none
  inherits the database named in the admin URL. The suite therefore cannot drop
  or modify a development database (`template_module`, `case_dev`, …).
- `test_reproducibility.py` guards both properties from the conftest source and
  runs without PostgreSQL.

## Run

```bash
cd backend
python -m pytest tests/workflow/integration -q
```

For the whole backend suite with the database configured:

```bash
cd backend
CASE_TEST_ADMIN_URL='postgresql://postgres:postgres@127.0.0.1:5433/postgres' python -m pytest tests -q
```
