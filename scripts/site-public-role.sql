-- Rights for the role the public sites app connects as
-- (docs/decisions/0032, app/sitestore.py, publicsite/).
--
-- A public site is reached by people outside the household. The app that
-- serves them holds one credential per household, and this is the role
-- behind it: it may execute the functions in schema `site_api` and nothing
-- else. No table is granted to it, in any schema. What a visitor can read
-- or change is whatever SQL a person approved for a published site, which
-- `site_api.run` executes as `household_site` (scripts/household-roles.sql),
-- a role with row access to the household's tables and no more.
--
-- Run as the role that owns the KB database, AFTER scripts/household-roles.sql,
-- and after creating the role yourself with plain SQL so it inherits nothing:
--
--     CREATE ROLE site_public LOGIN PASSWORD '...';
--
-- The password is not in this file on purpose. Its connection string goes in
-- the public app's SITE_DATABASES secret and nowhere else. Check that a
-- hosting console did not grant it a broad default membership:
--     SELECT rolname FROM pg_roles WHERE pg_has_role('site_public', oid, 'member');
-- which should list site_public and nothing else.
--
-- The app creates the functions itself at startup, so this file holds only
-- what a function cannot grant itself. One grant needs a word. `site_api.run`
-- must be OWNED by household_site, so the app creates it while acting as
-- that role, and for that the owning role is made able to switch to it. It
-- inherits nothing from it (INHERIT FALSE), and nothing is granted the other
-- way: household_site cannot become the owner.
--
-- What this role keeps, because every role has it: whatever PUBLIC may do.
-- That is a temporary table in its own session, and the built-in functions
-- PUBLIC may call. It cannot create in schema public on PostgreSQL 15 or
-- later. `GRANT ... WITH INHERIT FALSE, SET TRUE` needs PostgreSQL 16.
--
-- tests/test_site_public_role.py runs this file. Idempotent.

CREATE SCHEMA IF NOT EXISTS site_api;
REVOKE ALL ON SCHEMA site_api FROM PUBLIC;
GRANT USAGE ON SCHEMA site_api TO site_public;
GRANT USAGE ON SCHEMA site_api TO household_site;

GRANT household_site TO CURRENT_USER WITH INHERIT FALSE, SET TRUE;

-- A request from a visitor is one small function call. Anything longer is a
-- mistake, and it is holding a connection a neighbour is waiting for.
ALTER ROLE site_public SET statement_timeout = '5s';
ALTER ROLE site_public SET lock_timeout = '2s';
ALTER ROLE site_public SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE site_public SET search_path = pg_catalog;
ALTER ROLE site_public CONNECTION LIMIT 10;
