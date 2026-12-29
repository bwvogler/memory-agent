-- Rights for the database role a developer session reads production with
-- (PROD_READONLY_DATABASE_URL, scripts/prod_query.py, the prod-query skill).
--
-- It can read everything - the wiki, conversations, transcripts and every
-- ledger - and change nothing. That is the household's choice, made on
-- purpose: debugging a turn means reading what was said in it. The owning
-- role, which the app and a writable mount use, is not for a session that
-- only wants to look.
--
-- Run as the role that owns the database, after creating the role yourself,
-- with plain SQL so it inherits nothing:
--
--     CREATE ROLE dev_readonly LOGIN PASSWORD '...';
--
-- The password is not in this file on purpose. A role made through a hosting
-- console may be granted a broad default membership; check with
--     SELECT rolname FROM pg_roles WHERE pg_has_role('dev_readonly', oid, 'member');
-- which should list dev_readonly and nothing else.
--
-- Two layers, because either alone has a hole. The grants are SELECT only, so
-- a write is refused whatever the session sets. The role's default
-- transaction is read-only as well, which also refuses a temporary table and
-- is what a tool sees if it asks. A session can turn that default off for
-- itself; it cannot give itself a grant.
--
-- ALTER DEFAULT PRIVILEGES covers tables the owning role creates later, so a
-- new ledger table is readable without running this again. It applies to the
-- role that runs this file, which is why that must be the owner.
-- tests/test_dev_readonly_role.py runs this file. Idempotent.

GRANT USAGE ON SCHEMA public TO dev_readonly;
GRANT USAGE ON SCHEMA tigerfs TO dev_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dev_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA tigerfs TO dev_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO dev_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA tigerfs GRANT SELECT ON TABLES TO dev_readonly;
ALTER ROLE dev_readonly SET default_transaction_read_only = on;
ALTER ROLE dev_readonly SET statement_timeout = '30s';
