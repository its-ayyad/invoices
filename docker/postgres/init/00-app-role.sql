-- Creates the LEAST-PRIVILEGED application role.
--
-- This split is what makes row-level security real rather than declared
-- (DATA_MODEL.md §2, layer 3):  a table's OWNER bypasses RLS in PostgreSQL,
-- so if the API connected as `chase` — the role that owns the tables — every
-- policy would be inert and the Phase 1 exit criterion "GUC unset returns zero
-- rows, not all rows" could never pass.
--
-- `chase`     — owner. Runs Alembic. Bypasses RLS. Never serves a request.
-- `chase_app` — the API and the workers. Subject to every policy. Granted
--               INSERT-only on audit_logs so the append-only rule is enforced
--               by the database, not by code review.
--
-- Table-level grants are issued by the migration that creates each table, so
-- they travel with the schema instead of drifting from it.

CREATE ROLE chase_app WITH LOGIN PASSWORD 'chase_app' NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE;

GRANT CONNECT ON DATABASE chase TO chase_app;
GRANT USAGE ON SCHEMA public TO chase_app;

-- The app role must never be able to create objects in the schema it queries.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM chase_app;
