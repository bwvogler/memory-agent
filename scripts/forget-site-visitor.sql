-- Delete what a household's database keeps about one visitor to its public
-- sites, when they ask (publicsite/about.py promises it, docs/decisions/0032).
--
-- Run it LAST, as the role that owns the KB database, with psql, and with
-- nobody working in the wiki. First:
--
--   1. Note their id:
--        SELECT id, email, name FROM public.site_visitors
--        WHERE email = lower('someone@example.com');
--   2. Have the household delete what they put on its pages, in the Tables
--      view or by asking the agent. Those rows hold `v<id>`, and sometimes
--      their name or address. This file does not find them: which columns
--      hold a visitor is each table's own.
--
-- It comes last because deleting a row writes a copy of it into the history
-- this clears.
--
-- **It clears the household's whole undo history for its tables**, not one
-- person's part of it: a copy is a copy of every table, and a row deleted or
-- changed by hand is kept whole in the record of that change. Afterwards no
-- earlier table change can be undone. The tables themselves are not touched.
--
-- Not reached, because nothing here can say where they are: the household's
-- chats with its assistant, pages written from them, savepoints, the
-- host's database backups and its logs.
--
-- Write the address here, in place of the example:
\set visitor 'someone@example.com'

BEGIN;

-- Their name, address, account ID, first and last visit. What they opened and
-- changed stays in site_events tied to nobody (ON DELETE SET NULL).
DELETE FROM public.site_visitors WHERE email = lower(trim(:'visitor'));

-- Pages shared with them by address, and every past request to share one.
-- Without their address on the list they can no longer open the page.
UPDATE public.sites
SET allowed_emails = array_remove(allowed_emails, lower(trim(:'visitor')))
WHERE lower(trim(:'visitor')) = ANY (allowed_emails);
UPDATE public.site_proposals
SET emails = array_remove(emails, lower(trim(:'visitor')))
WHERE lower(trim(:'visitor')) = ANY (emails);

-- The history of table changes, and the copies an undo would use. The copies
-- belong to household_agent, which the owner may act as and inherits
-- nothing from (scripts/household-roles.sql).
DELETE FROM public.table_changes;
SET LOCAL ROLE household_agent;
DO $$
DECLARE
    copy text;
BEGIN
    FOR copy IN SELECT tablename FROM pg_tables WHERE schemaname = 'household_undo'
    LOOP
        EXECUTE format('DROP TABLE household_undo.%I', copy);
    END LOOP;
END
$$;
RESET ROLE;

COMMIT;
