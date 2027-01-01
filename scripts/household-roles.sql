-- Rights for the two database roles household tables use
-- (docs/decisions/0032, app/tablestore.py).
--
-- A household table is a real table in the `household` schema, and the agent
-- creates and restructures it by writing SQL. So that SQL runs as a role
-- which owns that schema and can touch nothing else: not the wiki, not the
-- ledgers, not app tables. The role is the control; the checks in
-- app/tablesql.py only keep the tables to a shape that can be undone.
--
--   household_agent  LOGIN. The app's second connection
--                    (KB_TABLES_DATABASE_URL): the agent's SQL, the Tables
--                    view's reads and its cell edits, snapshots and undo.
--   household_site   NOLOGIN. Will own the one function that runs a site's
--                    approved statements, so those run with row access to
--                    `household` and no more. Nothing logs in as it.
--
-- Run as the role that owns the KB database, after creating both roles
-- yourself, with plain SQL so they inherit nothing:
--
--     CREATE ROLE household_agent LOGIN PASSWORD '...';
--     CREATE ROLE household_site NOLOGIN;
--
-- The password is not in this file on purpose. Check that a hosting console
-- did not grant either a broad default membership:
--     SELECT rolname FROM pg_roles
--     WHERE pg_has_role('household_agent', oid, 'member');
-- which should list household_agent and nothing else.
--
-- The owning role must never read or write `household.*` itself. Everything
-- there was written by the agent; if a view or trigger ever got in, touching
-- it as the owner would run it as the owner.
--
-- tests/test_household_roles.py runs this file. Idempotent.

-- An owner that is not a superuser (a managed database's is not) is given a
-- role it creates with ADMIN and nothing else, and making a schema that
-- belongs to another role needs the right to become it. SET without
-- INHERIT: the owner can act as household_agent for the lines below and
-- gains none of its reach otherwise.
GRANT household_agent TO CURRENT_USER WITH INHERIT FALSE, SET TRUE;

CREATE SCHEMA IF NOT EXISTS household AUTHORIZATION household_agent;
-- A copy of every table as it was before each change, for Undo.
CREATE SCHEMA IF NOT EXISTS household_undo AUTHORIZATION household_agent;

-- As the schemas' owner: only an owner may change who can use one.
SET ROLE household_agent;

REVOKE ALL ON SCHEMA household FROM PUBLIC;
REVOKE ALL ON SCHEMA household_undo FROM PUBLIC;

GRANT USAGE ON SCHEMA household TO household_site;
-- No table is granted here, and none by default. The app grants each table
-- to household_site itself, together with the row-level policies that hold
-- a site's statement to the tables it was approved for
-- (app/tablestore.py `_guard`). The REVOKE takes back the default an
-- earlier version of this file set.
ALTER DEFAULT PRIVILEGES FOR ROLE household_agent IN SCHEMA household
    REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM household_site;

RESET ROLE;

-- Unqualified names resolve to the household's tables, so the agent writes
-- `things`, and a restored link between tables reads back the same.
ALTER ROLE household_agent SET search_path = household;
-- What runs here is small. A statement that is not is a mistake or a stall.
ALTER ROLE household_agent SET statement_timeout = '20s';
ALTER ROLE household_agent SET lock_timeout = '5s';
ALTER ROLE household_agent SET idle_in_transaction_session_timeout = '60s';
