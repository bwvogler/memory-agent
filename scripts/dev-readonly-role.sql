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
-- a write to any table is refused whatever the session sets. The role's
-- default transaction is read-only as well, and a session can turn that
-- default off for itself; it cannot give itself a grant.
--
-- What the grants alone do NOT stop, measured on Postgres 16, is whatever
-- PUBLIC may do: with the read-only default switched off the role can make a
-- temporary table, create a large object, and call any function PUBLIC may
-- execute, including a SECURITY DEFINER one (the app defines none). With the
-- default on, all of those are refused, but an advisory lock is still taken,
-- and app/kb.py claims a schedule with one - so do not call pg_advisory_lock
-- as this role. scripts/prod_query.py also asks the server for a read-only
-- transaction on every query, which a query cannot switch off.
--
-- One database, one owner. If the session tables (SESSION_DATABASE_URL) are
-- in a different database from the wiki (KB_DATABASE_URL), run this in each
-- and expect one URL to reach only that database's tables. If a different
-- role creates tables in either schema, run the ALTER DEFAULT PRIVILEGES
-- lines as that role too, or its future tables will be unreadable.
--
-- ALTER DEFAULT PRIVILEGES covers tables the owning role creates later, so a
-- new ledger table is readable without running this again. It applies to the
-- role that runs this file, which is why that must be the owner.
-- tests/test_dev_readonly_role.py runs this file. Idempotent.

GRANT USAGE ON SCHEMA public TO dev_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dev_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO dev_readonly;
-- Only where the wiki is: a database holding just the session tables has no
-- `tigerfs` schema, and a bare GRANT on it would abort the whole file.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'tigerfs') THEN
        GRANT USAGE ON SCHEMA tigerfs TO dev_readonly;
        GRANT SELECT ON ALL TABLES IN SCHEMA tigerfs TO dev_readonly;
        ALTER DEFAULT PRIVILEGES IN SCHEMA tigerfs
            GRANT SELECT ON TABLES TO dev_readonly;
    END IF;
END
$$;
ALTER ROLE dev_readonly SET default_transaction_read_only = on;
ALTER ROLE dev_readonly SET statement_timeout = '30s';
