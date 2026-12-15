-- CASE — development database setup (runs ONCE, when the Docker volume is first created)
--
-- Docker's postgres image runs every file in /docker-entrypoint-initdb.d as the
-- superuser `postgres`. With a native Postgres install, run this file once
-- yourself:  psql -U postgres -f backend/db/init/01_roles.sql
--
-- The passwords are for local development only. Real deployments set their own.

--tuan rumah
CREATE ROLE case_owner LOGIN PASSWORD 'case_owner_dev';   -- owns the tables, runs migrations

--penyewa rumah (CASE punya app)
CREATE ROLE case_app   LOGIN PASSWORD 'case_app_dev';     -- the app connects as this

-- "case" is an SQL keyword, hence case_dev. Tests create their own case_test.
CREATE DATABASE case_dev OWNER case_owner;

-- The Compose service creates POSTGRES_DB=case_workflow_db as `postgres` before
-- this file runs. Hand it to case_owner so migrations (run as owner) can create
-- tables in the public schema; the app still connects as case_app.
ALTER DATABASE case_workflow_db OWNER TO case_owner;
ALTER SCHEMA public OWNER TO case_owner;
GRANT CONNECT ON DATABASE case_workflow_db TO case_app;
