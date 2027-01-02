"""Public sites over household tables: what is stored, and the database's own
half of the boundary (docs/decisions/0032).

A site is a design (one HTML document the agent wrote) and a short list of
named SQL statements, saved together as a version. Publishing a version is a
person's click, and it approves exactly both. Nothing here publishes on a
model's say-so; `publish` is called by a route.

The public app (`publicsite/`) connects as `site_public`, a role that may
execute the functions in schema `site_api` and nothing else. Those functions
are created here, at startup, and are the whole public surface:

    version()                       the shape of this surface, for /healthz
    resolve(slug)                   is there a published site, and its title
    visitor_upsert(sub, email, name)
    page(slug, visitor)             the published design, to someone admitted
    preview(token)                  the newest draft, to a household member
    run(slug, visitor, statement, args, preview)

`run` is the one that touches household data, and it is owned by
`household_site`, so the approved SQL executes with row access to schema
`household` and no more. It gets that SQL from `statement_for`, which is
owned by the owning role and granted only to `household_site`: it checks the
site is published and the visitor admitted, fills in the visitor's own
values over anything the page sent, counts writes against a cap and logs
them. The role is the control. The checks when a statement is saved
(`app/sitesql.py`, and a dry run here) are there so a person is never shown
a card for a statement that could not run.

The tables are in `public`, granted to nobody, for the task ledger's reason:
on a restricted mount they are not on the mount.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg

from . import kb, sitesql, tablesql, tablestore
from .config import config
from .sitesql import SiteError
from .tablesql import TableError

if TYPE_CHECKING:
    from collections.abc import Mapping

log = logging.getLogger(__name__)

API_VERSION = 1
PREVIEW_MINUTES = 30
EVENTS_KEPT_DAYS = 180
SLUG_CHARS = 12
VERSIONS_KEPT = 200
# Writes one visitor may make to one site in an hour, and everyone in a day.
VISITOR_WRITES_PER_HOUR = 120
SITE_WRITES_PER_DAY = 5000
READ_ROW_LIMIT = 500

SITE_TABLES = (
    "sites",
    "site_versions",
    "site_visitors",
    "site_events",
    "site_previews",
    "site_publications",
    "site_proposals",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS public.sites (
    id                bigserial PRIMARY KEY,
    name              text NOT NULL UNIQUE,
    slug              text NOT NULL UNIQUE,
    title             text NOT NULL DEFAULT '',
    audience          text NOT NULL DEFAULT 'link'
                      CHECK (audience IN ('link', 'emails')),
    allowed_emails    text[] NOT NULL DEFAULT '{}',
    state             text NOT NULL DEFAULT 'draft'
                      CHECK (state IN ('draft', 'published', 'unpublished')),
    published_version integer,
    published_at      timestamptz,
    -- A word someone chose can be guessed; a random one cannot.
    slug_chosen       boolean NOT NULL DEFAULT false,
    created_by        text NOT NULL DEFAULT '',
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS public.site_versions (
    site_id    bigint NOT NULL REFERENCES public.sites(id) ON DELETE CASCADE,
    n          integer NOT NULL,
    html       text NOT NULL DEFAULT '',
    statements jsonb NOT NULL DEFAULT '{}',
    note       text NOT NULL DEFAULT '',
    created_by text NOT NULL DEFAULT '',
    turn_id    text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (site_id, n)
);
CREATE TABLE IF NOT EXISTS public.site_visitors (
    id         bigserial PRIMARY KEY,
    google_sub text NOT NULL UNIQUE,
    email      text NOT NULL DEFAULT '',
    name       text NOT NULL DEFAULT '',
    first_seen timestamptz NOT NULL DEFAULT now(),
    last_seen  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS public.site_events (
    id         bigserial PRIMARY KEY,
    site_id    bigint NOT NULL REFERENCES public.sites(id) ON DELETE CASCADE,
    visitor_id bigint REFERENCES public.site_visitors(id) ON DELETE SET NULL,
    kind       text NOT NULL CHECK (kind IN ('open', 'write', 'refused')),
    statement  text NOT NULL DEFAULT '',
    -- For a write: how many rows it changed. NULL until it has run, and
    -- for good if it failed, so an attempt is told from a change.
    changed    integer,
    at         timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.site_events ADD COLUMN IF NOT EXISTS changed integer;
ALTER TABLE public.sites ADD COLUMN IF NOT EXISTS published_at timestamptz;
ALTER TABLE public.sites
    ADD COLUMN IF NOT EXISTS slug_chosen boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS site_events_site_at
    ON public.site_events (site_id, at DESC);
CREATE INDEX IF NOT EXISTS site_events_writes
    ON public.site_events (at) WHERE kind = 'write';
CREATE TABLE IF NOT EXISTS public.site_previews (
    token_hash text PRIMARY KEY,
    site_id    bigint NOT NULL REFERENCES public.sites(id) ON DELETE CASCADE,
    created_by text NOT NULL DEFAULT '',
    expires_at timestamptz NOT NULL
);
-- A preview runs a draft's reads on real rows, and nobody approved a draft.
-- So a preview is tied to the statements it was made for (`reads`, their
-- hash), and one is made without a person's click only for statements that
-- are the published ones or that a person already let a preview run
-- (`sites.preview_reads`). A draft whose statements changed since shows
-- nothing until someone presses the button on the site's page.
ALTER TABLE public.site_previews ADD COLUMN IF NOT EXISTS reads text;
ALTER TABLE public.sites ADD COLUMN IF NOT EXISTS preview_reads text;
-- Which tables the statement running in a transaction was approved for.
-- `statement_for` writes the row and the household tables' row-level
-- policies read it through `public.site_may`, so a statement sees and
-- changes only the tables its plan named when it was saved, whatever its
-- text turns out to do. One row per connection, and the first statement of
-- a transaction keeps it: the role a statement runs as can call
-- `statement_for` too, and must not be able to trade its row for another's.
CREATE TABLE IF NOT EXISTS public.site_running (
    pid    integer PRIMARY KEY,
    xid    xid8 NOT NULL,
    reads  text[] NOT NULL,
    writes text[] NOT NULL
);
-- The primary key is what makes one approval publish once.
CREATE TABLE IF NOT EXISTS public.site_publications (
    publish_id text PRIMARY KEY,
    site_id    bigint NOT NULL REFERENCES public.sites(id) ON DELETE CASCADE,
    version    integer NOT NULL,
    audience   text NOT NULL,
    by         text NOT NULL DEFAULT '',
    at         timestamptz NOT NULL DEFAULT now()
);
-- What the agent asked a person to publish. The card in chat names one of
-- these by id and the route reads it from here, so what is published is what
-- this row says and never what a later message claims.
CREATE TABLE IF NOT EXISTS public.site_proposals (
    publish_id          text PRIMARY KEY,
    site_id             bigint NOT NULL REFERENCES public.sites(id) ON DELETE CASCADE,
    version             integer NOT NULL,
    audience            text NOT NULL,
    emails              text[] NOT NULL DEFAULT '{}',
    restructure         text NOT NULL DEFAULT '',
    restructure_summary text NOT NULL DEFAULT '',
    proposed_by         text NOT NULL DEFAULT '',
    turn_id             text,
    conversation_id     text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    decision            text
                        CHECK (decision IN ('published', 'rejected', 'superseded')),
    decided_by          text,
    decided_at          timestamptz
);
"""

# Owned by the owning role. Every one is SECURITY DEFINER with a fixed
# search_path and static SQL: nothing a caller passes is ever executed.
_API = f"""
CREATE OR REPLACE FUNCTION site_api.version() RETURNS integer
LANGUAGE sql IMMUTABLE AS 'SELECT {API_VERSION}';

CREATE OR REPLACE FUNCTION site_api.names(p jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $fn$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'name', e.key, 'kind', e.value->>'kind',
        'params', (SELECT coalesce(jsonb_agg(k ORDER BY k), '[]'::jsonb)
                   FROM jsonb_object_keys(coalesce(e.value->'params', '{{}}')) k)
    ) ORDER BY e.key), '[]'::jsonb)
    FROM jsonb_each(coalesce(p, '{{}}'::jsonb)) e
$fn$;

CREATE OR REPLACE FUNCTION site_api.resolve(p_slug text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
    SELECT coalesce(
        (SELECT jsonb_build_object(
            'ok', true,
            'title', CASE WHEN s.audience = 'link' THEN s.title ELSE '' END)
         FROM public.sites s
         WHERE s.slug = p_slug AND s.state = 'published'
           AND s.published_version IS NOT NULL),
        jsonb_build_object('ok', false, 'error', 'not_found'))
$fn$;

CREATE OR REPLACE FUNCTION site_api.visitor_upsert(
    p_sub text, p_email text, p_name text) RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
    INSERT INTO public.site_visitors (google_sub, email, name)
    SELECT p_sub, lower(left(coalesce(p_email, ''), 320)),
           left(coalesce(p_name, ''), 200)
    WHERE length(coalesce(p_sub, '')) BETWEEN 1 AND 255
    ON CONFLICT (google_sub) DO UPDATE
        SET email = EXCLUDED.email, name = EXCLUDED.name, last_seen = now()
    RETURNING id
$fn$;

CREATE OR REPLACE FUNCTION site_api.page(p_slug text, p_visitor bigint)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    s public.sites;
    v public.site_visitors;
    ver public.site_versions;
BEGIN
    SELECT * INTO s FROM public.sites
    WHERE slug = p_slug AND state = 'published' AND published_version IS NOT NULL;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ok', false, 'error', 'not_found');
    END IF;
    SELECT * INTO v FROM public.site_visitors WHERE id = p_visitor;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ok', false, 'error', 'sign_in');
    END IF;
    IF s.audience = 'emails' AND NOT (v.email = ANY (s.allowed_emails)) THEN
        INSERT INTO public.site_events (site_id, visitor_id, kind)
        VALUES (s.id, v.id, 'refused');
        RETURN jsonb_build_object('ok', false, 'error', 'not_allowed');
    END IF;
    SELECT * INTO ver FROM public.site_versions
    WHERE site_id = s.id AND n = s.published_version;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ok', false, 'error', 'not_found');
    END IF;
    INSERT INTO public.site_events (site_id, visitor_id, kind)
    VALUES (s.id, v.id, 'open');
    RETURN jsonb_build_object(
        'ok', true, 'title', s.title, 'version', ver.n, 'html', ver.html,
        'statements', site_api.names(ver.statements),
        'me', jsonb_build_object('name', v.name));
END
$fn$;

CREATE OR REPLACE FUNCTION site_api.preview(p_token text) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    s public.sites;
    ver public.site_versions;
BEGIN
    SELECT st.* INTO s
    FROM public.site_previews p JOIN public.sites st ON st.id = p.site_id
    WHERE p.token_hash = encode(
              sha256(convert_to(coalesce(p_token, ''), 'UTF8')), 'hex')
      AND p.expires_at > now();
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ok', false, 'error', 'not_found');
    END IF;
    SELECT * INTO ver FROM public.site_versions
    WHERE site_id = s.id ORDER BY n DESC LIMIT 1;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ok', false, 'error', 'not_found');
    END IF;
    RETURN jsonb_build_object(
        'ok', true, 'slug', s.slug, 'title', s.title, 'version', ver.n,
        'html', ver.html, 'statements', site_api.names(ver.statements),
        'me', jsonb_build_object('name', 'Preview'));
END
$fn$;

-- The lookup `run` asks before it executes anything. Not for the public
-- role: it is granted to household_site alone, which is who `run` runs as.
CREATE OR REPLACE FUNCTION site_api.statement_for(
    p_slug text, p_visitor bigint, p_statement text, p_args jsonb, p_preview text)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    s public.sites;
    v public.site_visitors;
    ver public.site_versions;
    st jsonb;
    args jsonb;
    given jsonb := p_args;
    recent integer;
    event bigint;
BEGIN
    IF EXISTS (SELECT 1 FROM public.site_running
               WHERE pid = pg_backend_pid() AND xid = pg_current_xact_id()) THEN
        -- A statement is already running in this transaction. Asking again
        -- from inside it would swap its tables for another statement's.
        RETURN jsonb_build_object('ok', false, 'error', 'busy');
    END IF;
    IF p_preview IS NOT NULL THEN
        SELECT site.* INTO s
        FROM public.site_previews p JOIN public.sites site ON site.id = p.site_id
        WHERE p.token_hash = encode(sha256(convert_to(p_preview, 'UTF8')), 'hex')
          AND p.expires_at > now() AND site.slug = p_slug;
        IF NOT FOUND THEN
            RETURN jsonb_build_object('ok', false, 'error', 'not_found');
        END IF;
        SELECT * INTO ver FROM public.site_versions
        WHERE site_id = s.id ORDER BY n DESC LIMIT 1;
        -- The statements this preview was made for, and no later draft's.
        IF NOT EXISTS (
            SELECT 1 FROM public.site_previews p
            WHERE p.token_hash = encode(sha256(convert_to(p_preview, 'UTF8')), 'hex')
              AND p.reads = md5(ver.statements::text)) THEN
            RETURN jsonb_build_object('ok', false, 'error', 'preview_stale');
        END IF;
    ELSE
        SELECT * INTO s FROM public.sites
        WHERE slug = p_slug AND state = 'published'
          AND published_version IS NOT NULL;
        IF NOT FOUND THEN
            RETURN jsonb_build_object('ok', false, 'error', 'not_found');
        END IF;
        SELECT * INTO v FROM public.site_visitors WHERE id = p_visitor;
        IF NOT FOUND THEN
            RETURN jsonb_build_object('ok', false, 'error', 'sign_in');
        END IF;
        IF s.audience = 'emails' AND NOT (v.email = ANY (s.allowed_emails)) THEN
            RETURN jsonb_build_object('ok', false, 'error', 'not_allowed');
        END IF;
        SELECT * INTO ver FROM public.site_versions
        WHERE site_id = s.id AND n = s.published_version;
    END IF;
    st := ver.statements -> p_statement;
    IF st IS NULL THEN
        RETURN jsonb_build_object('ok', false, 'error', 'unknown_statement');
    END IF;
    IF p_preview IS NOT NULL AND st->>'kind' <> 'read' THEN
        -- A preview shows a draft nobody approved; it reads and never writes.
        RETURN jsonb_build_object('ok', false, 'error', 'preview_reads_only');
    END IF;
    IF given IS NULL OR jsonb_typeof(given) <> 'object' THEN
        given := '{{}}'::jsonb;
    END IF;
    IF length(given::text) > 20000 THEN
        RETURN jsonb_build_object('ok', false, 'error', 'too_large');
    END IF;
    -- Only the names the statement declares, then the visitor's own on top:
    -- a page cannot say who is signed in.
    SELECT coalesce(jsonb_object_agg(k, given -> k), '{{}}'::jsonb) INTO args
    FROM jsonb_object_keys(coalesce(st->'params', '{{}}'::jsonb)) k;
    IF p_preview IS NOT NULL THEN
        args := args || jsonb_build_object(
            'visitor', 'preview', 'visitor_name', 'Preview', 'visitor_email', '');
    ELSE
        args := args || jsonb_build_object(
            'visitor', 'v' || v.id, 'visitor_name', v.name,
            'visitor_email', v.email);
    END IF;
    IF st->>'kind' = 'write' THEN
        SELECT count(*) INTO recent FROM public.site_events
        WHERE site_id = s.id AND visitor_id = v.id AND kind = 'write'
          AND at > now() - interval '1 hour';
        IF recent < {VISITOR_WRITES_PER_HOUR} THEN
            SELECT count(*) INTO recent FROM public.site_events
            WHERE site_id = s.id AND kind = 'write'
              AND at > now() - interval '1 day';
            IF recent < {SITE_WRITES_PER_DAY} THEN
                recent := -1;
            END IF;
        END IF;
        IF recent >= 0 THEN
            INSERT INTO public.site_events (site_id, visitor_id, kind, statement)
            VALUES (s.id, v.id, 'refused', p_statement);
            RETURN jsonb_build_object('ok', false, 'error', 'rate_limited');
        END IF;
        -- Logged before it runs, so the cap counts attempts. `settle`
        -- records what it changed.
        INSERT INTO public.site_events (site_id, visitor_id, kind, statement)
        VALUES (s.id, v.id, 'write', p_statement) RETURNING id INTO event;
    END IF;
    -- What this statement was approved to touch, for the tables' policies.
    INSERT INTO public.site_running (pid, xid, reads, writes)
    VALUES (
        pg_backend_pid(), pg_current_xact_id(),
        ARRAY(SELECT jsonb_array_elements_text(
            CASE WHEN jsonb_typeof(st->'reads') = 'array'
                 THEN st->'reads' ELSE '[]'::jsonb END)),
        ARRAY(SELECT jsonb_array_elements_text(
            CASE WHEN jsonb_typeof(st->'writes') = 'array'
                 THEN st->'writes' ELSE '[]'::jsonb END)))
    ON CONFLICT (pid) DO UPDATE
    SET xid = EXCLUDED.xid, reads = EXCLUDED.reads, writes = EXCLUDED.writes;
    RETURN jsonb_build_object(
        'ok', true, 'kind', st->>'kind', 'sql', st->>'sql', 'args', args,
        'event', event);
END
$fn$;

-- What every household table's policies ask (app/tablestore.py `_guard`):
-- was the statement running in this transaction approved for this table?
-- A table a statement changes it may also read, since a write has a WHERE
-- and a RETURNING. In `public` because the tables' owner writes the
-- policies and has no right to look inside `site_api`.
CREATE OR REPLACE FUNCTION public.site_may(p_table text, p_mode text)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
    SELECT EXISTS (
        SELECT 1 FROM public.site_running r
        WHERE r.pid = pg_backend_pid()
          AND r.xid = pg_current_xact_id_if_assigned()
          AND CASE p_mode
                  WHEN 'r' THEN p_table = ANY (r.reads || r.writes)
                  WHEN 'w' THEN p_table = ANY (r.writes)
                  ELSE false END)
$fn$;
REVOKE ALL ON FUNCTION public.site_may(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.site_may(text, text) TO household_site;

-- Called by `run` once a write has run. It can only fill in a count nobody
-- has filled in, on a write logged in the last minute.
CREATE OR REPLACE FUNCTION site_api.settle(p_event bigint, p_changed bigint)
RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
    UPDATE public.site_events SET changed = least(p_changed, 2147483647)::integer
    WHERE id = p_event AND kind = 'write' AND changed IS NULL
      AND at > now() - interval '1 minute'
$fn$;

-- Each function this role owns, and not ALL FUNCTIONS IN SCHEMA: `run` is
-- household_site's, so from the second start on, an owner that is not a
-- superuser is refused the whole statement. `_RUN` revokes its own.
DO $do$
DECLARE
    fn regprocedure;
BEGIN
    FOR fn IN
        SELECT p.oid FROM pg_catalog.pg_proc p
        WHERE p.pronamespace = 'site_api'::regnamespace
          AND p.proowner = current_user::regrole
    LOOP
        EXECUTE 'REVOKE ALL ON FUNCTION ' || fn || ' FROM PUBLIC';
    END LOOP;
END
$do$;
GRANT EXECUTE ON FUNCTION site_api.version() TO site_public;
GRANT EXECUTE ON FUNCTION site_api.resolve(text) TO site_public;
GRANT EXECUTE ON FUNCTION site_api.visitor_upsert(text, text, text) TO site_public;
GRANT EXECUTE ON FUNCTION site_api.page(text, bigint) TO site_public;
GRANT EXECUTE ON FUNCTION site_api.preview(text) TO site_public;
GRANT EXECUTE ON FUNCTION site_api.statement_for(text, bigint, text, jsonb, text)
    TO household_site;
GRANT EXECUTE ON FUNCTION site_api.settle(bigint, bigint) TO household_site;
"""  # noqa: S608 - module constants only

# Created AS household_site, so it is that role's function and the approved
# SQL runs with that role's rights. The one argument a statement takes is
# the values as JSON; nothing a caller sends is concatenated into SQL.
_RUN = f"""
CREATE OR REPLACE FUNCTION site_api.run(
    p_slug text, p_visitor bigint, p_statement text,
    p_args jsonb DEFAULT '{{}}'::jsonb, p_preview text DEFAULT NULL)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = household, pg_temp AS $fn$
DECLARE
    spec jsonb;
    found jsonb;
    changed bigint;
BEGIN
    spec := site_api.statement_for(
        p_slug, p_visitor, p_statement, coalesce(p_args, '{{}}'::jsonb), p_preview);
    IF NOT coalesce((spec->>'ok')::boolean, false) THEN
        RETURN spec;
    END IF;
    BEGIN
        IF spec->>'kind' = 'read' THEN
            -- Wrapped as a subquery, a read cannot be anything but a read.
            EXECUTE format(
                'SELECT coalesce(jsonb_agg(to_jsonb(q)), ''[]''::jsonb) FROM '
                '(SELECT * FROM (%s' || chr(10) || ') s LIMIT {READ_ROW_LIMIT}) q',
                spec->>'sql')
            INTO found USING spec->'args';
            RETURN jsonb_build_object('ok', true, 'rows', found);
        END IF;
        EXECUTE spec->>'sql' USING spec->'args';
        GET DIAGNOSTICS changed = ROW_COUNT;
        PERFORM site_api.settle((spec->>'event')::bigint, changed);
        RETURN jsonb_build_object('ok', true, 'changed', changed);
    EXCEPTION WHEN OTHERS THEN
        -- The message could name a column or a value; the visitor gets the
        -- class of failure and no more.
        RETURN jsonb_build_object('ok', false, 'error', 'failed', 'state', SQLSTATE);
    END;
END
$fn$;
REVOKE ALL ON FUNCTION site_api.run(text, bigint, text, jsonb, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION site_api.run(text, bigint, text, jsonb, text) TO site_public;
"""  # noqa: S608 - module constants only

_ROLES = """
SELECT to_regnamespace('site_api') IS NOT NULL AS has_schema,
       EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'site_public') AS has_public,
       EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'household_site') AS has_site,
       COALESCE((SELECT pg_has_role(current_user, oid, 'SET')
                 FROM pg_roles WHERE rolname = 'household_site'), false) AS can_set
"""

_state: dict[str, Any] = {"state": "unknown"}
# During a publish that carries a restructure: the statements about to be
# published, by site id, checked in place of the published ones.
_proposed: contextvars.ContextVar[dict[int, dict[str, Any]] | None]
_proposed = contextvars.ContextVar("site_proposed", default=None)


def enabled() -> bool:
    """Whether this deployment has sites at all."""
    return bool(config.site_public_url and config.site_handle and tablestore.enabled())


def ready() -> bool:
    return _state["state"] == "ready"


def status() -> dict[str, Any]:
    return dict(_state) if enabled() else {"state": "off"}


def address(slug: str) -> str:
    """Where a site is reached."""
    return f"{config.site_public_url}/{config.site_handle}/{slug}"


def preview_address(token: str) -> str:
    return f"{config.site_public_url}/preview/{config.site_handle}/{token}"


async def ensure() -> None:
    """Create the tables and the functions. Idempotent; raises on failure."""
    async with kb.ledger_conn() as conn:
        await conn.execute(_SCHEMA, timeout=kb.KB_COMMAND_TIMEOUT_SECONDS)
        await conn.execute(_API, timeout=kb.KB_COMMAND_TIMEOUT_SECONDS)
        # `run` has to belong to household_site. The right to create in the
        # schema is lent for the length of this transaction and taken back.
        await conn.execute("GRANT CREATE ON SCHEMA site_api TO household_site")
        await conn.execute("SET LOCAL ROLE household_site")
        await conn.execute(_RUN, timeout=kb.KB_COMMAND_TIMEOUT_SECONDS)
        await conn.execute("RESET ROLE")
        await conn.execute("REVOKE CREATE ON SCHEMA site_api FROM household_site")


async def expire_events() -> None:
    """Delete the visitor log past EVENTS_KEPT_DAYS. Never raises.

    A page open and a refused call each leave a row, and nothing else removes
    one. The write cap reads a day of them and the site's page a summary, so
    half a year is more than either needs. Run whether or not sites are on:
    the public app's privacy policy says the log goes, and a household that
    switched its sites off has the least reason to keep it.
    """
    try:
        async with kb.ledger_conn() as conn:
            if await conn.fetchval("SELECT to_regclass('public.site_events') IS NULL"):
                return
            await conn.execute(
                "DELETE FROM public.site_events "
                "WHERE at < now() - make_interval(days => $1)",
                EVENTS_KEPT_DAYS,
                timeout=kb.KB_COMMAND_TIMEOUT_SECONDS,
            )
    except Exception:  # an app that cannot tidy up still answers
        log.exception("could not expire the visitor log")


async def start() -> bool:
    """Set the surface up and hook into table changes. Never raises."""
    if not enabled():
        _state.clear()
        _state["state"] = "off"
        return False
    try:
        if not tablestore.ready():
            _state.update(state="unavailable", why="tables are not ready")
            return False
        async with kb.ledger_conn() as conn:
            row = await conn.fetchrow(_ROLES)
        missing = [
            what
            for what, ok in (
                ("the site_api schema", row["has_schema"]),
                ("the site_public role", row["has_public"]),
                ("the household_site role", row["has_site"]),
                ("the right to act as household_site", row["can_set"]),
            )
            if not ok
        ]
        if missing:
            log.error(
                "sites are off: missing %s. Run scripts/site-public-role.sql.",
                ", ".join(missing),
            )
            _state.update(state="unavailable", why="missing " + ", ".join(missing))
            return False
        await ensure()
        # Now that there is something for a policy to ask: every table the
        # site role can reach, it reaches through one.
        await tablestore.guard_all()
    except Exception:  # an app with no sites still answers
        log.exception("could not set up public sites")
        _state.update(state="unavailable", why="setup failed")
        return False
    if _still_work not in tablestore.commit_checks:
        tablestore.commit_checks.append(_still_work)
    tablestore.visitor_wrote_since = wrote_since
    _state.clear()
    _state.update(state="ready", version=API_VERSION)
    return True


def stop() -> None:
    """Unhook from table changes (tests, and a shutdown)."""
    if _still_work in tablestore.commit_checks:
        tablestore.commit_checks.remove(_still_work)
    if tablestore.visitor_wrote_since is wrote_since:
        tablestore.visitor_wrote_since = None
    _state.clear()
    _state["state"] = "unknown"


# --- reading ---------------------------------------------------------------------

_SITE = """
SELECT s.*, (SELECT max(n) FROM public.site_versions v WHERE v.site_id = s.id) AS latest
FROM public.sites s
"""


def _site(row: Mapping[str, Any]) -> dict[str, Any]:
    site = dict(row)
    site["allowed_emails"] = list(site["allowed_emails"] or [])
    site["address"] = address(site["slug"])
    return site


def _version(row: Mapping[str, Any]) -> dict[str, Any]:
    version = dict(row)
    statements = version["statements"]
    if isinstance(statements, str):
        statements = json.loads(statements)
    version["statements"] = statements or {}
    return version


async def list_sites() -> list[dict[str, Any]]:
    async with kb.ledger_conn() as conn:
        rows = await conn.fetch(_SITE + " ORDER BY s.name")
    return [_site(r) for r in rows]


async def get(name: str) -> dict[str, Any]:
    """One site by its name. Raises NotFoundError."""
    async with kb.ledger_conn() as conn:
        row = await conn.fetchrow(_SITE + " WHERE s.name = $1", name)
    if row is None:
        msg = f"There is no site named `{name}`."
        raise tablestore.NotFoundError(msg)
    return _site(row)


async def version(name: str, n: int | None = None) -> dict[str, Any] | None:
    """A site's version `n`, or its newest. None when it has none yet."""
    site = await get(name)
    async with kb.ledger_conn() as conn:
        if n is None:
            row = await conn.fetchrow(
                "SELECT * FROM public.site_versions WHERE site_id = $1 "
                "ORDER BY n DESC LIMIT 1",
                site["id"],
            )
        else:
            row = await conn.fetchrow(
                "SELECT * FROM public.site_versions WHERE site_id = $1 AND n = $2",
                site["id"],
                n,
            )
    return _version(row) if row else None


async def versions(name: str, limit: int = 30) -> list[dict[str, Any]]:
    """A site's versions, newest first, without their HTML."""
    site = await get(name)
    async with kb.ledger_conn() as conn:
        rows = await conn.fetch(
            "SELECT n, note, created_by, turn_id, created_at, length(html) AS bytes, "
            "(SELECT count(*) FROM jsonb_object_keys(statements)) AS statements "
            "FROM public.site_versions WHERE site_id = $1 ORDER BY n DESC LIMIT $2",
            site["id"],
            limit,
        )
    return [dict(r) for r in rows]


async def activity(name: str, limit: int = 50) -> dict[str, Any]:
    """Who opened a site and who wrote to it, newest first, with totals."""
    site = await get(name)
    async with kb.ledger_conn() as conn:
        totals = await conn.fetch(
            "SELECT CASE WHEN kind = 'write' AND coalesce(changed, 0) = 0 "
            "THEN 'no_change' ELSE kind END AS kind, "
            "count(*) AS n, count(DISTINCT visitor_id) AS people "
            "FROM public.site_events WHERE site_id = $1 GROUP BY 1",
            site["id"],
        )
        people = await conn.fetch(
            "SELECT v.id, v.name, v.email, "
            "count(*) FILTER (WHERE e.kind = 'open') AS opens, "
            "count(*) FILTER (WHERE e.kind = 'write' AND e.changed > 0) AS writes, "
            "min(e.at) AS first_at, max(e.at) AS last_at "
            "FROM public.site_events e JOIN public.site_visitors v "
            "ON v.id = e.visitor_id WHERE e.site_id = $1 "
            "GROUP BY v.id ORDER BY max(e.at) DESC LIMIT $2",
            site["id"],
            limit,
        )
    return {
        "totals": {r["kind"]: {"count": r["n"], "people": r["people"]} for r in totals},
        "people": [dict(r) for r in people],
    }


async def wrote_since(moment: Any) -> bool:
    """Whether any visitor has changed a row through any site since `moment`.

    A write that failed, or matched no row, is not one.
    """
    async with kb.ledger_conn() as conn:
        return bool(
            await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM public.site_events "
                "WHERE kind = 'write' AND changed > 0 AND at >= $1)",
                moment,
            )
        )


async def tables_in_use() -> list[str]:
    """Tables a published site reads or writes, for the unused-table check."""
    used: set[str] = set()
    for _site_row, statements in await _published():
        for statement in statements.values():
            used.update(statement.get("reads") or [])
            used.update(statement.get("writes") or [])
    return sorted(used)


async def writable_tables() -> list[str]:
    """Tables a published site lets visitors write to."""
    out: set[str] = set()
    for _site_row, statements in await _published():
        for statement in statements.values():
            out.update(statement.get("writes") or [])
    return sorted(out)


async def _published() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    async with kb.ledger_conn() as conn:
        rows = await conn.fetch(
            "SELECT s.id, s.name, v.statements FROM public.sites s "
            "JOIN public.site_versions v "
            "ON v.site_id = s.id AND v.n = s.published_version "
            "WHERE s.state = 'published'"
        )
    out = []
    for row in rows:
        statements = row["statements"]
        if isinstance(statements, str):
            statements = json.loads(statements)
        out.append(({"id": row["id"], "name": row["name"]}, statements or {}))
    return out


# --- checking statements against the database --------------------------------------


async def check(
    compiled: Mapping[str, dict[str, Any]], *, after: str = ""
) -> dict[str, dict[str, Any]]:
    """Dry-run each statement and record what it reads and writes.

    As the tables role, and never executed: a statement that names anything
    outside the household's tables fails here, before a person is shown it.
    Returns what is stored: `{kind, source, sql, params, visitor, reads,
    writes}` per name. Raises SiteError naming the statement.

    `after` is a table change not yet made, for statements that only work
    once it has been: they are planned against the tables as it would leave
    them, and it is rolled back.
    """
    out: dict[str, dict[str, Any]] = {}
    for name, statement in compiled.items():
        try:
            plan = await tablestore.explain(statement["check_sql"], after=after)
        except TableError as exc:
            msg = f"Statement `{name}` does not work: {exc}"
            raise SiteError(msg) from exc
        tables = sitesql.tables_of(plan)
        outside = [t for t in tables["reads"] + tables["writes"] if "." in t]
        if outside:
            msg = (
                f"Statement `{name}` reaches {', '.join(outside)}, which is not "
                "one of the household's tables."
            )
            raise SiteError(msg)
        if statement["kind"] == sitesql.WRITE and len(tables["writes"]) != 1:
            msg = f"Statement `{name}` must change exactly one table."
            raise SiteError(msg)
        if statement["kind"] == sitesql.READ and tables["writes"]:
            msg = f"Statement `{name}` is a read but changes {tables['writes']}."
            raise SiteError(msg)
        out[name] = {
            "kind": statement["kind"],
            "source": statement["source"],
            "sql": statement["sql"],
            "params": statement["params"],
            "visitor": statement["visitor"],
            **tables,
        }
    return out


def _recompile(statements: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return sitesql.compile_all(
        [
            {"name": n, "kind": s["kind"], "sql": s["source"], "params": s["params"]}
            for n, s in statements.items()
        ]
    )


async def _still_work(conn: asyncpg.Connection, _shape: Mapping[str, Any]) -> None:
    """Inside a table change, before it commits: does every published
    statement still work against the tables as they are about to be?"""
    proposed = dict(_proposed.get() or {})
    live = await _published()
    # A site being published for the first time with this change is not in
    # `live` yet, and its statements have to work after it all the same.
    seen = {site["id"] for site, _ in live}
    first = [
        ({"id": site_id, "name": "the site being published"}, statements)
        for site_id, statements in proposed.items()
        if site_id not in seen
    ]
    for site, statements in [*live, *first]:
        current = proposed.get(site["id"], statements)
        for name, compiled in _recompile(current).items():
            try:
                await conn.execute("EXPLAIN " + compiled["check_sql"])
            except asyncpg.PostgresError as exc:
                msg = (
                    f"This change would break the published site "
                    f"`{site['name']}`: its statement `{name}` would stop "
                    f"working ({getattr(exc, 'message', exc)}). Nothing was "
                    "changed. Propose a publish that carries this change and "
                    "the statements to match, or unpublish the site first."
                )
                raise TableError(msg) from exc


# --- writing -----------------------------------------------------------------------


def _random_slug() -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"  # none that read alike
    return "".join(secrets.choice(alphabet) for _ in range(SLUG_CHARS))


async def create(
    name: str, *, title: str = "", slug: str | None = None, by: str = ""
) -> dict[str, Any]:
    """A new, unpublished site. Its address is random unless one is chosen."""
    if not sitesql.SITE_NAME.fullmatch(name or ""):
        msg = (
            "A site's name is 2 to 40 lower-case letters, digits and hyphens, "
            "starting with a letter."
        )
        raise SiteError(msg)
    chosen = sitesql.clean_slug(slug) if slug else _random_slug()
    try:
        async with kb.ledger_conn() as conn:
            await conn.execute(
                "INSERT INTO public.sites "
                "(name, slug, title, created_by, slug_chosen) "
                "VALUES ($1, $2, $3, $4, $5)",
                name,
                chosen,
                (title or name)[:200],
                by,
                bool(slug),
            )
    except asyncpg.UniqueViolationError as exc:
        taken = "address" if "slug" in str(exc) else "name"
        msg = f"That {taken} is already taken by another site."
        raise SiteError(msg) from exc
    return await get(name)


async def save_version(
    name: str,
    *,
    html: str | None = None,
    statements: Mapping[str, dict[str, Any]] | None = None,
    title: str | None = None,
    by: str = "",
    turn_id: str | None = None,
    note: str = "",
    base: int | None = None,
) -> dict[str, Any]:
    """A new version: what was given, and the rest carried from the last.

    `statements` must already be through `check`. `base` is the version
    `html` was made from, when it was made from one: if it is no longer the
    newest, this refuses. Returns the version, less its HTML.
    """
    if html is not None and len(html.encode()) > sitesql.MAX_HTML_BYTES:
        msg = f"A site's page is at most {sitesql.MAX_HTML_BYTES // 1000} kB."
        raise SiteError(msg)
    site = await get(name)
    async with kb.ledger_conn() as conn:
        # One writer per site at a time, so two saves cannot take the same n.
        last = await _lock_newest(conn, name, site["id"], base)
        n = (last["n"] if last else 0) + 1
        # The pool hands jsonb back as a dict and takes one (kb._register_codecs).
        carried = last["statements"] if last else {}
        row = await conn.fetchrow(
            "INSERT INTO public.site_versions "
            "(site_id, n, html, statements, note, created_by, turn_id) "
            "VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7) "
            "RETURNING n, note, created_by, created_at",
            site["id"],
            n,
            html if html is not None else (last["html"] if last else ""),
            dict(statements) if statements is not None else carried,
            note[:300],
            by,
            turn_id,
        )
        if title is not None:
            await conn.execute(
                "UPDATE public.sites SET title = $2, updated_at = now() WHERE id = $1",
                site["id"],
                title[:200],
            )
        else:
            await conn.execute(
                "UPDATE public.sites SET updated_at = now() WHERE id = $1", site["id"]
            )
        # A request to publish was about the draft as it then was. With a
        # newer one the preview no longer shows what approving would publish,
        # so the request lapses and the agent asks again.
        await conn.execute(
            "UPDATE public.site_proposals SET decision = 'superseded', "
            "decided_at = now() WHERE site_id = $1 AND decision IS NULL",
            site["id"],
        )
        # Old drafts go; the published version never does.
        await conn.execute(
            "DELETE FROM public.site_versions v USING public.sites s "
            "WHERE s.id = v.site_id AND v.site_id = $1 AND v.n <= $2 "
            "AND v.n IS DISTINCT FROM s.published_version",
            site["id"],
            n - VERSIONS_KEPT,
        )
    return dict(row)


async def restore(name: str, n: int, *, by: str = "") -> dict[str, Any]:
    """Version `n` again, as a new draft. Its statements are checked anew."""
    old = await version(name, n)
    if old is None:
        msg = f"`{name}` has no version {n}."
        raise tablestore.NotFoundError(msg)
    checked = await check(_recompile(old["statements"]))
    return await save_version(
        name, html=old["html"], statements=checked, by=by, note=f"Restored version {n}"
    )


_PREVIEW_FACTS = """
SELECT md5(d.statements::text) AS draft,
       d.statements = '{}'::jsonb AS empty,
       (SELECT md5(p.statements::text) FROM public.site_versions p
         WHERE p.site_id = s.id AND p.n = s.published_version) AS published,
       s.preview_reads AS allowed,
       ARRAY(SELECT k FROM jsonb_each(d.statements) AS e(k, v)
              WHERE v->>'kind' = 'read' ORDER BY k) AS reads
FROM public.sites s
LEFT JOIN LATERAL (
    SELECT statements FROM public.site_versions
    WHERE site_id = s.id ORDER BY n DESC LIMIT 1) d ON true
WHERE s.id = $1
"""


async def mint_preview(name: str, *, by: str = "", allow: str = "") -> dict[str, Any]:
    """A short-lived address that shows a site's newest draft.

    A preview runs the draft's reads on real rows, and the agent saves a
    draft's statements without asking anyone. So one is made unasked only
    when those statements are the published ones, or ones a person already
    let a preview run. Otherwise this returns `needs_click` and the names of
    the reads, and makes nothing, until it is called with `allow`: a
    person's press on the site's page. `allow` is the `draft` that answer
    carried, so a press allows the statements the person was shown; a draft
    saved in between is asked about again. The address made is good for
    those statements only (`site_api.statement_for`).
    """
    site = await get(name)
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    expires = datetime.now(UTC) + timedelta(minutes=PREVIEW_MINUTES)
    async with kb.ledger_conn() as conn:
        facts = await conn.fetchrow(_PREVIEW_FACTS, site["id"])
        draft = facts["draft"] if facts else None
        known = bool(facts) and (
            draft is None
            or facts["empty"]
            or draft in (facts["published"], facts["allowed"])
        )
        if not known and allow != draft:
            return {
                "needs_click": True,
                "reads": list(facts["reads"] or []),
                "draft": draft,
            }
        if not known:
            await conn.execute(
                "UPDATE public.sites SET preview_reads = $2 WHERE id = $1",
                site["id"],
                draft,
            )
        await conn.execute("DELETE FROM public.site_previews WHERE expires_at < now()")
        await conn.execute(
            "INSERT INTO public.site_previews "
            "(token_hash, site_id, created_by, expires_at, reads) "
            "VALUES ($1, $2, $3, $4, $5)",
            digest,
            site["id"],
            by,
            expires,
            draft,
        )
    return {"url": preview_address(token), "expires_at": expires}


async def publish(
    publish_id: str,
    name: str,
    n: int,
    *,
    audience: str = "link",
    emails: list[str] | None = None,
    by: str = "",
) -> dict[str, Any]:
    """Make version `n` what the public sees. Once per `publish_id`.

    Called by a route a person's click reaches, never by a tool. Returns the
    site, with `already` true when this approval was used before: a second
    click, or a second tab, publishes nothing new.
    """
    if audience not in sitesql.AUDIENCES:
        msg = f"Audience is one of {', '.join(sitesql.AUDIENCES)}."
        raise SiteError(msg)
    allowed = sitesql.clean_emails(emails or [])
    if audience == "emails" and not allowed:
        msg = "Name at least one email address, or let anyone with the link in."
        raise SiteError(msg)
    target = await version(name, n)
    if target is None:
        msg = f"`{name}` has no version {n}."
        raise tablestore.NotFoundError(msg)
    if not target["html"].strip():
        msg = "That version has no page to show."
        raise SiteError(msg)
    # Against the tables as they are now, not as they were when it was saved.
    await check(_recompile(target["statements"]))
    site = await get(name)
    async with kb.ledger_conn() as conn:
        first = await conn.fetchval(
            "INSERT INTO public.site_publications "
            "(publish_id, site_id, version, audience, by) "
            "VALUES ($1, $2, $3, $4, $5) "
            "ON CONFLICT (publish_id) DO NOTHING RETURNING publish_id",
            publish_id,
            site["id"],
            n,
            audience,
            by,
        )
        if first is not None:
            await conn.execute(
                "UPDATE public.sites SET state = 'published', published_version = $2, "
                "audience = $3, allowed_emails = $4, updated_at = now(), "
                "published_at = now() WHERE id = $1",
                site["id"],
                n,
                audience,
                allowed,
            )
    return {**await get(name), "already": first is None}


async def unpublish(name: str) -> dict[str, Any]:
    site = await get(name)
    async with kb.ledger_conn() as conn:
        await conn.execute(
            "UPDATE public.sites SET state = 'unpublished', updated_at = now() "
            "WHERE id = $1 AND state = 'published'",
            site["id"],
        )
    return await get(name)


def proposing(site_id: int, statements: Mapping[str, Any]) -> contextvars.Token[Any]:
    """For the length of one table change, check these statements for a site
    in place of its published ones. Reset the token afterwards."""
    return _proposed.set({site_id: dict(statements)})


def done_proposing(token: contextvars.Token[Any]) -> None:
    _proposed.reset(token)


# --- proposals: what a person is asked to publish ----------------------------------

_NEWEST = (
    "SELECT n, html, statements FROM public.site_versions "
    "WHERE site_id = $1 ORDER BY n DESC LIMIT 1"
)


async def _lock_newest(
    conn: asyncpg.Connection, name: str, site_id: int, expected: int | None
) -> asyncpg.Record | None:
    """The newest version, with the site held until the transaction ends.

    `expected` is the version the caller worked from. If another has been
    saved since, this refuses: no turn keeps two chats apart here, and
    without it the later save drops the earlier one's change unseen.
    """
    await conn.execute("SELECT 1 FROM public.sites WHERE id = $1 FOR UPDATE", site_id)
    last = await conn.fetchrow(_NEWEST, site_id)
    if expected is not None and (last is None or last["n"] != expected):
        msg = (
            f"`{name}` was changed while this was being done: version {expected} "
            f"is no longer its newest draft. Nothing was saved. Read the site "
            "again and redo it."
        )
        raise tablestore.ConflictError(msg)
    return last


_PROPOSAL = """
SELECT p.*, s.name AS site, s.slug, s.title FROM public.site_proposals p
JOIN public.sites s ON s.id = p.site_id WHERE p.publish_id = $1
"""


async def propose(
    name: str,
    n: int,
    *,
    audience: str = "link",
    emails: list[str] | None = None,
    restructure: str = "",
    restructure_summary: str = "",
    by: str = "",
    turn_id: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Record a request to publish version `n`, the newest. Publishes nothing.

    With no restructure the statements must work against the tables as they
    are. With one they cannot be tried until it has run, which happens only
    on approval, in `approve`. An older undecided proposal for the same site
    is superseded: one site, one question.
    """
    if audience not in sitesql.AUDIENCES:
        msg = f"Audience is one of {', '.join(sitesql.AUDIENCES)}."
        raise SiteError(msg)
    allowed = sitesql.clean_emails(emails or [])
    if audience == "emails" and not allowed:
        msg = "Name at least one email address, or use the `link` audience."
        raise SiteError(msg)
    target = await version(name, n)
    if target is None:
        msg = f"`{name}` has no version {n}."
        raise tablestore.NotFoundError(msg)
    if not target["html"].strip():
        msg = "That version has no page to show."
        raise SiteError(msg)
    restructure = restructure.strip()
    if restructure:
        tablesql.check_run(restructure)
        if not restructure_summary.strip():
            msg = "Say in `restructure_summary` what the table change does."
            raise SiteError(msg)
    # With a table change attached, against the tables as it would leave them.
    await check(_recompile(target["statements"]), after=restructure)
    site = await get(name)
    publish_id = secrets.token_hex(16)
    async with kb.ledger_conn() as conn:
        # A draft saved since would have lapsed this request, had it existed.
        await _lock_newest(conn, name, site["id"], n)
        await conn.execute(
            "UPDATE public.site_proposals SET decision = 'superseded', "
            "decided_at = now() WHERE site_id = $1 AND decision IS NULL",
            site["id"],
        )
        await conn.execute(
            "INSERT INTO public.site_proposals (publish_id, site_id, version, "
            "audience, emails, restructure, restructure_summary, proposed_by, "
            "turn_id, conversation_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
            publish_id,
            site["id"],
            n,
            audience,
            allowed,
            restructure,
            " ".join(restructure_summary.split())[:200],
            by,
            turn_id,
            conversation_id,
        )
    return await proposal(publish_id)


async def proposal(publish_id: str) -> dict[str, Any]:
    """One proposal with everything a person needs to judge it.

    The statements are read from the version it names, here, at the time of
    asking: the card shows what would be published, not what a message said.
    """
    async with kb.ledger_conn() as conn:
        row = await conn.fetchrow(_PROPOSAL, publish_id)
    if row is None:
        msg = "There is no such publish request."
        raise tablestore.NotFoundError(msg)
    out = dict(row)
    out["emails"] = list(out["emails"] or [])
    out["address"] = address(out["slug"])
    target = await version(out["site"], out["version"])
    out["statements"] = [
        {
            "name": statement,
            "kind": spec.get("kind"),
            "sql": spec.get("source"),
            "params": spec.get("params") or {},
            "visitor": bool(spec.get("visitor")),
            "reads": spec.get("reads") or [],
            "writes": spec.get("writes") or [],
        }
        for statement, spec in sorted((target or {}).get("statements", {}).items())
    ]
    out["html"] = (target or {}).get("html", "")
    return out


async def pending(name: str) -> str | None:
    """The id of a site's undecided request to publish, if it has one."""
    site = await get(name)
    async with kb.ledger_conn() as conn:
        return await conn.fetchval(
            "SELECT publish_id FROM public.site_proposals "
            "WHERE site_id = $1 AND decision IS NULL ORDER BY created_at DESC LIMIT 1",
            site["id"],
        )


async def _claim(publish_id: str, decision: str, by: str) -> dict[str, Any]:
    """Mark a proposal decided, once. Raises ConflictError if it already is."""
    async with kb.ledger_conn() as conn:
        claimed = await conn.fetchval(
            "UPDATE public.site_proposals SET decision = $2, decided_by = $3, "
            "decided_at = now() WHERE publish_id = $1 AND decision IS NULL "
            "RETURNING publish_id",
            publish_id,
            decision,
            by,
        )
    found = await proposal(publish_id)
    if claimed is None:
        said = {
            "published": "already been published",
            "rejected": "already been turned down",
            "superseded": "been replaced by a newer one",
        }.get(str(found.get("decision")), "already been decided")
        msg = f"That request has {said}."
        raise tablestore.ConflictError(msg)
    return found


async def _release(publish_id: str) -> None:
    async with kb.ledger_conn() as conn:
        await conn.execute(
            "UPDATE public.site_proposals SET decision = NULL, decided_by = NULL, "
            "decided_at = NULL WHERE publish_id = $1 AND decision = 'published'",
            publish_id,
        )


async def reject(publish_id: str, *, by: str = "") -> dict[str, Any]:
    return await _claim(publish_id, "rejected", by)


async def approve(publish_id: str, *, by: str = "") -> dict[str, Any]:
    """Do what a proposal asks: its table change if it has one, then publish.

    Called by the route a person's click reaches. Claimed first, so a second
    click finds it decided. The table change and the publish are two
    transactions as two roles; the change is checked against the statements
    being published before it commits, and if the publish then fails it is
    undone. Returns `{site, change}`; `change` is None without a restructure.
    """
    asked = await _claim(publish_id, "published", by)
    change: dict[str, Any] | None = None
    try:
        if asked["restructure"]:
            target = await version(asked["site"], asked["version"])
            token = proposing(asked["site_id"], (target or {}).get("statements", {}))
            try:
                change = await tablestore.run(
                    asked["restructure"],
                    summary=asked["restructure_summary"],
                    actor=by,
                    conversation_id=asked.get("conversation_id"),
                )
            finally:
                done_proposing(token)
        try:
            site = await publish(
                publish_id,
                asked["site"],
                asked["version"],
                audience=asked["audience"],
                emails=asked["emails"],
                by=by,
            )
        except Exception:
            if change is not None:
                try:
                    await tablestore.undo(change["id"], by=by)
                except Exception:
                    log.exception("could not undo table change %s", change["id"])
            raise
    except BaseException:
        await _release(publish_id)
        raise
    return {"site": site, "change": change}


async def broken_statements(name: str) -> dict[str, str]:
    """A site's published statements that would not run now, with why."""
    site = await get(name)
    if site["published_version"] is None:
        return {}
    target = await version(name, site["published_version"])
    out: dict[str, str] = {}
    statements = (target or {}).get("statements", {})
    for statement, compiled in _recompile(statements).items():
        try:
            await tablestore.explain(compiled["check_sql"])
        except TableError as exc:
            out[statement] = str(exc)
    return out
