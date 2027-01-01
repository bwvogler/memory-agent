"""Household tables: the connection they are reached on, and what is done there.

A household table is a real Postgres table in the `household` schema, and
the agent creates, fills and restructures it by writing SQL
(docs/decisions/0032). Everything in this module runs on a second connection,
`KB_TABLES_DATABASE_URL`, as a role that owns that schema and can touch
nothing else (`scripts/household-roles.sql`). That role is the control. The
owning role's pool (`app/kb.py`) never reads or writes `household.*`: it keeps
only the record of who changed what, in `public.table_changes`.

A savepoint does not cover these tables, so a Revert leaves them alone. Undo
is their own:

- before SQL from the agent runs, every table is copied into `household_undo`
  in the same transaction as the SQL, so the copy and the change commit or
  roll back together. Undo drops the tables and rebuilds them from the copy;
- a row changed by hand in the Tables view keeps its before and after, and is
  put back only if the row still holds what the edit left.

Whole-schema copies are sized for a household: a few tables of a few hundred
rows. `SNAPSHOTS_KEPT` bounds how many are held.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import asyncpg

from . import kb, pool_close, tablesql
from .config import config
from .tablesql import SCHEMA, UNDO_SCHEMA, TableError, qualified, quote_ident

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

log = logging.getLogger(__name__)

# How many changes keep the copies taken before them. Older ones stay in the
# history and can no longer be undone.
SNAPSHOTS_KEPT = 50
# The most rows the Tables view loads, and the most a query hands the agent.
# Both say so when they cut.
VIEW_ROW_LIMIT = 5000
QUERY_ROW_LIMIT = 200

CONNECT_TIMEOUT_SECONDS = 15.0
COMMAND_TIMEOUT_SECONDS = 30.0
IDLE_EXPIRE_SECONDS = 240.0

_CONNECTION_FAULTS = (
    TimeoutError,
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
)


class NotFoundError(TableError):
    """No such table, row or change."""


class ConflictError(TableError):
    """The thing moved since the caller last saw it, or cannot be undone now."""


_TEXT_TYPES = ("text", "character varying", "character")


def _is_text(type_name: object) -> bool:
    """Whether a catalog type is text itself: `text[]` starts the same way."""
    name = str(type_name)
    return not name.endswith("]") and name.startswith(_TEXT_TYPES)


_pool: asyncpg.Pool | None = None
_last_used = 0.0
# What /healthz reports: `off` (no connection configured), `ready`,
# `unavailable` (could not connect, or the schema is not there), `refused`
# (the connection is not the narrow role it must be) or `unknown`.
_state: dict[str, Any] = {"state": "unknown"}

# Run inside a change's transaction after its SQL, before it commits; each
# raises TableError to roll the change back. app/sites.py adds one, so a
# restructure cannot break a published site's statements unnoticed.
commit_checks: list[Callable[[asyncpg.Connection, Mapping[str, Any]], Awaitable[None]]]
commit_checks = []
# One change or undo at a time: each copies every table first, and two at once
# would each hold a copy the other's change is missing from.
_change_lock = asyncio.Lock()


def enabled() -> bool:
    """Whether a tables connection is configured at all."""
    return bool(config.kb_tables_database_url)


def ready() -> bool:
    return _state["state"] == "ready"


def status() -> dict[str, Any]:
    """For /healthz. Never touches the database."""
    return dict(_state) if enabled() else {"state": "off"}


def _number(text: str) -> float | str:
    """A JSON number as a float if that loses nothing, else as its digits.

    `12.50` in a price column should come back `12.50`, not `12.5`.
    """
    value = float(text)
    return value if repr(value) == text else text


def _loads(text: str) -> Any:
    return json.loads(text, parse_float=_number)


async def _init(conn: asyncpg.Connection) -> None:
    for kind in ("jsonb", "json"):
        await conn.set_type_codec(
            kind, encoder=json.dumps, decoder=_loads, schema="pg_catalog"
        )


async def _get_pool() -> asyncpg.Pool:
    global _pool, _last_used  # noqa: PLW0603 - one pool per process
    now = time.time()
    if _pool is None:
        _pool = await asyncpg.create_pool(
            config.kb_tables_database_url,
            min_size=0,
            max_size=3,
            init=_init,
            command_timeout=COMMAND_TIMEOUT_SECONDS,
            timeout=CONNECT_TIMEOUT_SECONDS,
            # No cached plans: tables here change shape between statements,
            # and a cached `RETURNING *` then fails on its next use.
            statement_cache_size=0,
            server_settings={"search_path": SCHEMA},
        )
    elif now - _last_used > IDLE_EXPIRE_SECONDS:
        await _pool.expire_connections()
    _last_used = now
    return _pool


@contextlib.asynccontextmanager
async def _conn() -> AsyncIterator[asyncpg.Connection]:
    """One connection as the tables role, never left waiting on a dead socket.

    The posture of `PostgresSessionStore._conn`: terminated rather than
    released on a connection fault or a cancel.
    """
    if not enabled():
        msg = "Household tables are not set up in this deployment."
        raise TableError(msg)
    pool = await _get_pool()
    conn = await pool.acquire(timeout=CONNECT_TIMEOUT_SECONDS)
    try:
        yield conn
    except _CONNECTION_FAULTS:
        conn.terminate()
        await pool.expire_connections()
        raise
    except asyncio.CancelledError:
        conn.terminate()
        raise
    finally:
        await pool.release(conn)


async def close() -> None:
    global _pool
    if _pool is not None:
        pool, _pool = _pool, None
        await pool_close.close_pool(pool, "tables")


# Whether this connection is the narrow role it has to be. The change record
# is readable by the owning role and nobody else, so a connection that can
# read it is the owner's URL under the tables name - which would hand the
# agent's SQL the wiki. Refused, not warned about. Two more signs of an
# owner that do not wait on a table this app creates: it can read the wiki,
# or it can make a schema in this database.
_ROLE_CHECK = f"""
SELECT current_user AS role,
       (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS super,
       to_regnamespace('{SCHEMA}') IS NOT NULL
           AND has_schema_privilege('{SCHEMA}', 'CREATE') AS owns,
       to_regnamespace('{UNDO_SCHEMA}') IS NOT NULL
           AND has_schema_privilege('{UNDO_SCHEMA}', 'CREATE') AS owns_undo,
       COALESCE(has_table_privilege(
           to_regclass('public.table_changes'), 'SELECT'), false)
           OR COALESCE(has_table_privilege(
               to_regclass('public.memory'), 'SELECT'), false)
           OR has_database_privilege(current_database(), 'CREATE') AS reads_app
"""  # noqa: S608 - module constants


async def start() -> bool:
    """Check the connection and settle changes a crash left open. Never raises."""
    if not enabled():
        _state.clear()
        _state["state"] = "off"
        return False
    try:
        # Before the check, not after it: the check asks whether this
        # connection can read the change record, and on a first start there
        # was none yet, so the owner's URL passed until the next restart.
        recorded = await kb.ensure_table_changes()
        async with _conn() as conn:
            row = await conn.fetchrow(_ROLE_CHECK)
        if row["super"] or row["reads_app"]:
            log.error(
                "KB_TABLES_DATABASE_URL connects as %s, which can read app "
                "tables. Household tables stay off: that connection runs SQL "
                "the agent wrote. See scripts/household-roles.sql.",
                row["role"],
            )
            _state.update(state="refused", role=row["role"])
            return False
        if not (row["owns"] and row["owns_undo"]):
            log.error(
                "the tables role %s does not own the %s and %s schemas; run "
                "scripts/household-roles.sql",
                row["role"],
                SCHEMA,
                UNDO_SCHEMA,
            )
            _state.update(state="unavailable", role=row["role"])
            return False
        if not recorded:
            _state.update(state="unavailable", role=row["role"])
            return False
        _state.update(state="ready", role=row["role"])
        await _settle_pending()
        # Tables from before the guard existed, or left by a crash.
        try:
            await guard_all()
        except Exception:  # sitestore.start tries again and turns sites off
            log.exception("could not put the site guard on the household's tables")
    except Exception:  # an app with no tables still answers
        log.exception("could not start household tables")
        _state.update(state="unavailable")
        return False
    return True


async def _settle_pending() -> None:
    """Decide the changes a restart cut off between commit and record.

    The copies are taken in the change's own transaction, so they exist only
    if it committed.
    """
    for change in await kb.list_table_changes(state="pending", limit=200):
        async with _conn() as conn:
            copies = await _snapshot_tables(conn, change["id"])
        if copies and change["detail"].get("snapshot"):
            await kb.finish_table_change(
                change["id"], tables=[], detail=change["detail"], snapshot=True
            )
        else:
            await kb.discard_table_change(change["id"])


# --- holding a site's statements to their tables -------------------------------

# A public site's approved statement runs as SITE_ROLE (app/sitestore.py).
# That role is given a table only together with four row-level policies that
# ask `public.site_may` whether the statement running in this transaction
# was approved for that table. So a statement that reaches another table,
# however it got there, finds no rows in it and can change none: the
# database holds it to its plan, and no reading of its text does.
#
# The policies name the table, so they are put back after every change and
# every undo, in the same transaction. A table they are not on is one the
# role has no grant on.
SITE_ROLE = "household_site"
GUARD_FUNCTION = "public.site_may"
_GUARD = (
    ("site_read", "SELECT", "r", "USING ({ask})"),
    ("site_add", "INSERT", "w", "WITH CHECK ({ask})"),
    ("site_change", "UPDATE", "w", "USING ({ask}) WITH CHECK ({ask})"),
    ("site_remove", "DELETE", "w", "USING ({ask})"),
)
_GUARD_NAMES = ", ".join(f"'{name}'" for name, *_ in _GUARD)

_GUARD_STATE_SQL = f"""
SELECT c.relname AS name,
       c.relrowsecurity AND NOT c.relforcerowsecurity AS secured,
       COALESCE((
           SELECT jsonb_agg(jsonb_build_array(
                      p.polname, p.polcmd::text, p.polpermissive,
                      (SELECT jsonb_agg(r.rolname ORDER BY r.rolname)
                       FROM pg_roles r WHERE r.oid = ANY (p.polroles)),
                      pg_get_expr(p.polqual, p.polrelid),
                      pg_get_expr(p.polwithcheck, p.polrelid)) ORDER BY p.polname)
           FROM pg_policy p WHERE p.polrelid = c.oid), '[]'::jsonb)::text AS policies,
       COALESCE((
           SELECT bool_and(has_table_privilege(r.oid, c.oid, priv))
           FROM pg_roles r, unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) priv
           WHERE r.rolname = '{SITE_ROLE}'), false) AS granted,
       COALESCE((
           SELECT bool_or(has_table_privilege(r.oid, c.oid, priv))
           FROM pg_roles r,
                unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE',
                             'REFERENCES','TRIGGER']) priv
           WHERE r.rolname = '{SITE_ROLE}'), false) AS reachable
FROM pg_class c
WHERE c.relnamespace = '{SCHEMA}'::regnamespace AND c.relkind = 'r'
ORDER BY c.relname
"""  # noqa: S608 - module constants only

_GUARD_MEANS_SQL = f"""
SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{SITE_ROLE}') AS role,
       to_regprocedure('{GUARD_FUNCTION}(text, text)') IS NOT NULL AS ask
"""  # noqa: S608 - module constants only


def _ask(table: str, mode: str) -> str:
    # A subquery, so it is asked once for the scan and not once for each row.
    return f"(SELECT {GUARD_FUNCTION}({_literal(table)}, '{mode}'))"


def _expected_policies(table: str) -> str:
    """What `_GUARD_STATE_SQL` reads back for a table guarded as it should be.

    The expression text is how PostgreSQL 16 prints it. Printed another way
    the comparison fails and the policies are made again, which is only work.
    """
    rows = []
    for name, command, mode, _shape in sorted(_GUARD):
        shown = (
            f"( SELECT {GUARD_FUNCTION.partition('.')[2]}"
            f"({_literal(table)}::text, '{mode}'::text) AS "
            f"{GUARD_FUNCTION.partition('.')[2]})"
        )
        rows.append(
            [
                name,
                {"SELECT": "r", "INSERT": "a", "UPDATE": "w", "DELETE": "d"}[command],
                True,
                [SITE_ROLE],
                None if command == "INSERT" else shown,
                shown if command in ("INSERT", "UPDATE") else None,
            ]
        )
    return json.dumps(rows, sort_keys=True)


async def _guard(conn: asyncpg.Connection) -> list[str]:
    """Leave every table reachable by the site role only through its policies.

    Called inside a change's transaction before it commits, and at startup.
    A table already as it should be is not touched, so a change to one table
    takes no lock on the others. Returns the tables it put right.
    """
    means = await conn.fetchrow(_GUARD_MEANS_SQL)
    fixed = []
    for row in await conn.fetch(_GUARD_STATE_SQL):
        name = row["name"]
        table = qualified(name)
        if not means["role"] or not means["ask"]:
            # Nothing to ask yet, so the role is given no table at all.
            if row["reachable"]:
                await conn.execute(f"REVOKE ALL ON {table} FROM {SITE_ROLE}")
                fixed.append(name)
            if not row["secured"]:
                await conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
                await conn.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
            continue
        # Printed with or without its schema, by the reader's search path.
        found = json.dumps(json.loads(row["policies"]), sort_keys=True).replace(
            f" {GUARD_FUNCTION}(", f" {GUARD_FUNCTION.partition('.')[2]}("
        )
        if row["secured"] and row["granted"] and found == _expected_policies(name):
            continue
        await conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        await conn.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        for policy in json.loads(row["policies"]):
            await conn.execute(f"DROP POLICY {quote_ident(policy[0])} ON {table}")
        for policy, command, mode, shape in _GUARD:
            await conn.execute(
                f"CREATE POLICY {policy} ON {table} FOR {command} TO {SITE_ROLE} "
                + shape.format(ask=_ask(name, mode))
            )
        await conn.execute(f"REVOKE ALL ON {table} FROM {SITE_ROLE}")
        await conn.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {SITE_ROLE}"
        )
        fixed.append(name)
    return fixed


async def guard_all() -> list[str]:
    """Put the guard on every table there is. Raises on failure."""
    async with _change_lock, _conn() as conn, conn.transaction():
        return await _guard(conn)


# --- reading the catalog -------------------------------------------------------

_SHAPE_SQL = f"""
SELECT c.relname AS name, c.relkind::text AS kind,
       EXISTS (SELECT 1 FROM pg_inherits i WHERE i.inhrelid = c.oid) AS inherits,
       COALESCE((
           SELECT jsonb_agg(jsonb_build_object(
                      'name', a.attname,
                      'type', format_type(a.atttypid, a.atttypmod),
                      'nullable', NOT a.attnotnull,
                      'default', pg_get_expr(d.adbin, d.adrelid),
                      'identity', a.attidentity <> '',
                      'generated', a.attgenerated <> '') ORDER BY a.attnum)
           FROM pg_attribute a
           LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
           WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
       ), '[]'::jsonb) AS columns,
       (
           SELECT jsonb_agg(a.attname ORDER BY k.ord)
           FROM pg_index i
           CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
           WHERE i.indrelid = c.oid AND i.indisprimary
       ) AS key,
       COALESCE((
           SELECT jsonb_agg(jsonb_build_object(
                      'name', con.conname,
                      'def', pg_get_constraintdef(con.oid),
                      'to', f.relname,
                      'columns', (
                          SELECT jsonb_agg(a.attname ORDER BY k.ord)
                          FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
                          JOIN pg_attribute a
                            ON a.attrelid = con.conrelid AND a.attnum = k.attnum),
                      'to_columns', (
                          SELECT jsonb_agg(a.attname ORDER BY k.ord)
                          FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
                          JOIN pg_attribute a
                            ON a.attrelid = con.confrelid AND a.attnum = k.attnum)
                  ) ORDER BY con.conname)
           FROM pg_constraint con
           JOIN pg_class f ON f.oid = con.confrelid
           WHERE con.conrelid = c.oid AND con.contype = 'f'
       ), '[]'::jsonb) AS links
FROM pg_class c
WHERE c.relnamespace = '{SCHEMA}'::regnamespace
  AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
ORDER BY c.relname
"""  # noqa: S608 - a module constant

# Everything else a statement could leave in the schema, which a copy would
# not carry. `tablesql.unsupported` turns a non-zero count into a refusal.
_EXTRAS_SQL = f"""
SELECT
  (SELECT count(*) FROM pg_proc
    WHERE pronamespace = '{SCHEMA}'::regnamespace) AS functions,
  (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
    WHERE c.relnamespace = '{SCHEMA}'::regnamespace
      AND NOT t.tgisinternal) AS triggers,
  (SELECT count(*) FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class
    WHERE c.relnamespace = '{SCHEMA}'::regnamespace
      AND c.relkind = 'r') AS rules,
  (SELECT count(*) FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
    WHERE c.relnamespace = '{SCHEMA}'::regnamespace
      AND p.polname <> ALL (ARRAY[{_GUARD_NAMES}])) AS policies,
  (SELECT count(*) FROM pg_class s
    WHERE s.relnamespace = '{SCHEMA}'::regnamespace AND s.relkind = 'S'
      AND NOT EXISTS (SELECT 1 FROM pg_depend d
                      WHERE d.objid = s.oid AND d.deptype = 'i')) AS loose_sequences,
  (SELECT count(*) FROM pg_type t LEFT JOIN pg_class c ON c.oid = t.typrelid
    WHERE t.typnamespace = '{SCHEMA}'::regnamespace
      AND (t.typtype IN ('e', 'd', 'r', 'm')
           OR (t.typtype = 'c' AND c.relkind = 'c'))) AS types
"""  # noqa: S608 - a module constant


def _plain(table: Mapping[str, Any]) -> bool:
    return table["kind"] == "r"


async def _shape(conn: asyncpg.Connection, *, measure: bool = True) -> dict[str, Any]:
    """The schema as the catalog has it, with each plain table measured.

    `rows` and `checksum` are what tell which tables a change touched without
    reading its SQL: the checksum is over every row's text and does not
    depend on their order.
    """
    tables = [dict(r) for r in await conn.fetch(_SHAPE_SQL)]
    for table in tables:
        table["key"] = table["key"] or []
        if measure and _plain(table):
            measured = await conn.fetchrow(
                "SELECT count(*) AS rows, "  # noqa: S608 - a quoted catalog name
                "COALESCE(sum(hashtextextended(t::text, 0)), 0)::text AS checksum "
                f"FROM {qualified(table['name'])} t"
            )
            table["rows"] = measured["rows"]
            table["checksum"] = measured["checksum"]
    extras = dict(await conn.fetchrow(_EXTRAS_SQL))
    return {"tables": tables, **extras}


def _key_of(table: Mapping[str, Any]) -> str | None:
    """The table's single-column primary key, or None.

    A row is addressed, edited and linked to by this one value; a table with
    no key, or a key of several columns, is read-only in the view.
    """
    key = table.get("key") or []
    return key[0] if len(key) == 1 else None


async def catalog() -> list[dict[str, Any]]:
    """Every household table: columns, key, links to other tables, row count."""
    async with _conn() as conn, conn.transaction(readonly=True):
        return (await _shape(conn))["tables"]


async def _table(conn: asyncpg.Connection, name: str) -> dict[str, Any]:
    if not tablesql.NAME.fullmatch(name or ""):
        msg = f"There is no table `{name}`."
        raise NotFoundError(msg)
    for table in (await _shape(conn, measure=False))["tables"]:
        if table["name"] == name and _plain(table):
            return table
    msg = f"There is no table `{name}`."
    raise NotFoundError(msg)


def _column(table: Mapping[str, Any], name: str) -> dict[str, Any]:
    for column in table["columns"]:
        if column["name"] == name:
            return column
    msg = f"`{table['name']}` has no column `{name}`."
    raise NotFoundError(msg)


# --- facts for the checks (app/tablecheck.py) ------------------------------------

_NUMBER = r"^\s*[-+]?[0-9][0-9,]*(\.[0-9]+)?\s*$"
_DATE = r"^\s*[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}\s*$"


async def profile(
    candidates: Callable[[list[dict[str, Any]]], list[dict[str, str]]],
) -> dict[str, dict[str, Any]]:
    """Per table: rows, per-column counts, exact duplicates, loose references.

    `candidates` is `tablecheck.reference_candidates`, passed in so that the
    rule about which columns look like a pointer stays in the pure module.
    Returns `{}` for a table that could not be read; a check is not worth a
    failed turn.
    """
    facts: dict[str, dict[str, Any]] = {}
    async with _conn() as conn, conn.transaction(readonly=True):
        tables = [t for t in (await _shape(conn))["tables"] if _plain(t)]
        # As literals, not parameters: a table with no text column uses
        # neither, and a statement may not be sent arguments it has no use for.
        number, date = _literal(_NUMBER), _literal(_DATE)
        for table in tables:
            name, target = table["name"], qualified(table["name"])
            parts = ["count(*) AS rows"]
            for i, column in enumerate(table["columns"]):
                ident = quote_ident(column["name"])
                parts.append(f"count({ident}) AS f{i}")
                if _is_text(column["type"]):
                    parts.append(f"count(*) FILTER (WHERE {ident} ~ {number}) AS n{i}")
                    parts.append(f"count(*) FILTER (WHERE {ident} ~ {date}) AS d{i}")
                    parts.append(
                        f"count(*) FILTER (WHERE btrim({ident}::text) = '') AS b{i}"
                    )
            key = _key_of(table)
            body = f"to_jsonb(t) - {_literal(key)}" if key else "to_jsonb(t)"
            parts.append(f"count(*) - count(DISTINCT {body}) AS duplicates")
            row = await conn.fetchrow(
                f"SELECT {', '.join(parts)} FROM {target} t"  # noqa: S608 - quoted catalog names and two module constants
            )
            facts[name] = {
                "rows": row["rows"],
                "duplicates": row["duplicates"],
                "orphans": {},
                "columns": {
                    column["name"]: {
                        "filled": row[f"f{i}"],
                        "numeric": row.get(f"n{i}", 0),
                        "dates": row.get(f"d{i}", 0),
                        "blank": row.get(f"b{i}", 0),
                    }
                    for i, column in enumerate(table["columns"])
                },
            }
        for ref in candidates(tables):
            count = await conn.fetchval(
                f"SELECT count(*) FROM {qualified(ref['table'])} t "  # noqa: S608 - quoted catalog names
                f"WHERE t.{quote_ident(ref['column'])} IS NOT NULL AND NOT EXISTS ("
                f"SELECT 1 FROM {qualified(ref['target'])} k "
                f"WHERE k.{quote_ident(ref['target_key'])}::text = "
                f"t.{quote_ident(ref['column'])}::text)"
            )
            facts[ref["table"]]["orphans"][ref["column"]] = {
                "target": ref["target"],
                "count": count,
            }
    return facts


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


async def existing_keys(wanted: Mapping[str, list[str]]) -> dict[str, set[str] | None]:
    """Which of the given row keys exist, per table.

    None for a table that is not there or has no single key.
    """
    found: dict[str, set[str] | None] = {}
    async with _conn() as conn, conn.transaction(readonly=True):
        tables = {t["name"]: t for t in (await _shape(conn, measure=False))["tables"]}
        for name, keys in wanted.items():
            table = tables.get(name)
            key = _key_of(table) if table and _plain(table) else None
            if key is None:
                found[name] = None
                continue
            rows = await conn.fetch(
                f"SELECT t.{quote_ident(key)}::text AS k FROM {qualified(name)} t "  # noqa: S608 - quoted catalog names
                f"WHERE t.{quote_ident(key)}::text = ANY ($1::text[])",
                list(keys),
            )
            found[name] = {r["k"] for r in rows}
    return found


# --- copies, for Undo ----------------------------------------------------------


def _copy_name(change_id: int, table: str) -> str:
    return f"c{change_id}__{table}"


async def _snapshot_tables(conn: asyncpg.Connection, change_id: int) -> list[str]:
    rows = await conn.fetch(
        "SELECT relname FROM pg_class "
        "WHERE relnamespace = $1::regnamespace AND relkind = 'r' "
        "AND left(relname, $2) = $3",
        UNDO_SCHEMA,
        len(f"c{change_id}__"),
        f"c{change_id}__",
    )
    return [r["relname"] for r in rows]


def _insertable(table: Mapping[str, Any]) -> list[str]:
    """The columns a copy carries: every one but those the table computes."""
    return [c["name"] for c in table["columns"] if not c["generated"]]


async def _identity_next(
    conn: asyncpg.Connection, table: str, column: str
) -> int | None:
    """The value an identity column would hand out next."""
    # Already quoted and qualified: it is the catalog's own text.
    sequence = await conn.fetchval(
        "SELECT pg_get_serial_sequence($1, $2)", qualified(table), column
    )
    if not sequence:
        return None
    step = await conn.fetchval(
        "SELECT seqincrement FROM pg_sequence WHERE seqrelid = $1::regclass", sequence
    )
    at = await conn.fetchrow(f"SELECT last_value, is_called FROM {sequence}")  # noqa: S608 - the catalog's own name for it
    return at["last_value"] + (step if at["is_called"] else 0)


async def _copy_rows(
    conn: asyncpg.Connection, source: str, target: str, columns: list[str]
) -> None:
    if not columns:
        return
    cols = ", ".join(quote_ident(c) for c in columns)
    await conn.execute(
        f"INSERT INTO {target} ({cols}) OVERRIDING SYSTEM VALUE "  # noqa: S608 - quoted catalog names
        f"SELECT {cols} FROM {source}"
    )


async def _snapshot(
    conn: asyncpg.Connection, change_id: int, shape: Mapping[str, Any]
) -> dict[str, Any]:
    """Copy every plain table as it is now. Returns what a restore needs.

    `LIKE ... INCLUDING ALL` carries columns, defaults, checks, keys, indexes
    and identity. It does not carry links between tables or where an identity
    column had got to, so those are written down beside it.
    """
    copied: list[dict[str, Any]] = []
    for table in shape["tables"]:
        if not _plain(table):
            continue
        name = table["name"]
        copy = qualified(_copy_name(change_id, name), UNDO_SCHEMA)
        await conn.execute(
            f"CREATE TABLE {copy} (LIKE {qualified(name)} INCLUDING ALL)"
        )
        columns = _insertable(table)
        await _copy_rows(conn, qualified(name), copy, columns)
        copied.append(
            {
                "name": name,
                "columns": columns,
                "identity": [
                    {
                        "column": c["name"],
                        "next": await _identity_next(conn, name, c["name"]),
                    }
                    for c in table["columns"]
                    if c["identity"]
                ],
                "links": [{"name": k["name"], "def": k["def"]} for k in table["links"]],
            }
        )
    return {"tables": copied}


async def _restore(
    conn: asyncpg.Connection, change_id: int, snapshot: Mapping[str, Any]
) -> None:
    """Replace every table with the copies taken before `change_id`."""
    for table in (await _shape(conn, measure=False))["tables"]:
        kind = {"v": "VIEW", "m": "MATERIALIZED VIEW"}.get(table["kind"], "TABLE")
        await conn.execute(f"DROP {kind} IF EXISTS {qualified(table['name'])} CASCADE")
    tables = list(snapshot.get("tables") or [])
    for table in tables:
        name = table["name"]
        copy = qualified(_copy_name(change_id, name), UNDO_SCHEMA)
        await conn.execute(
            f"CREATE TABLE {qualified(name)} (LIKE {copy} INCLUDING ALL)"
        )
        await _copy_rows(conn, copy, qualified(name), list(table["columns"]))
    # After every table exists, since a link may point at any of them.
    for table in tables:
        for link in table.get("links") or []:
            await conn.execute(
                f"ALTER TABLE {qualified(table['name'])} "
                f"ADD CONSTRAINT {quote_ident(link['name'])} {link['def']}"
            )
        for identity in table.get("identity") or []:
            if identity.get("next") is not None:
                await conn.execute(
                    f"ALTER TABLE {qualified(table['name'])} ALTER COLUMN "
                    f"{quote_ident(identity['column'])} "
                    f"RESTART WITH {int(identity['next'])}"
                )


async def _prune() -> None:
    """Drop copies older than the newest `SNAPSHOTS_KEPT`. Never raises."""
    try:
        old = await kb.table_snapshots_beyond(SNAPSHOTS_KEPT)
        if not old:
            return
        async with _conn() as conn, conn.transaction():
            for change_id in old:
                for copy in await _snapshot_tables(conn, change_id):
                    await conn.execute(
                        f"DROP TABLE IF EXISTS {qualified(copy, UNDO_SCHEMA)}"
                    )
        await kb.mark_table_snapshots_dropped(old)
    except Exception:
        log.exception("could not prune old table copies")


# --- what a change did ----------------------------------------------------------


def diff(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """What differs between two shapes, in terms a person reads. Pure."""
    old = {t["name"]: t for t in before["tables"] if _plain(t)}
    new = {t["name"]: t for t in after["tables"] if _plain(t)}
    changed: list[dict[str, Any]] = []
    for name in sorted(old.keys() & new.keys()):
        was, now = old[name], new[name]
        was_cols = {c["name"]: c["type"] for c in was["columns"]}
        now_cols = {c["name"]: c["type"] for c in now["columns"]}
        entry: dict[str, Any] = {
            "name": name,
            "columns_added": sorted(now_cols.keys() - was_cols.keys()),
            "columns_removed": sorted(was_cols.keys() - now_cols.keys()),
            "columns_retyped": sorted(
                c
                for c in was_cols.keys() & now_cols.keys()
                if was_cols[c] != now_cols[c]
            ),
            "rows_before": was.get("rows"),
            "rows_after": now.get("rows"),
            "data_changed": was.get("checksum") != now.get("checksum"),
        }
        if (
            entry["columns_added"]
            or entry["columns_removed"]
            or entry["columns_retyped"]
            or entry["data_changed"]
            or entry["rows_before"] != entry["rows_after"]
        ):
            changed.append(entry)
    return {
        "created": sorted(new.keys() - old.keys()),
        "dropped": sorted(old.keys() - new.keys()),
        "changed": changed,
    }


def touched(change: Mapping[str, Any]) -> list[str]:
    """Every table a `diff` names."""
    return sorted(
        {
            *change["created"],
            *change["dropped"],
            *(c["name"] for c in change["changed"]),
        }
    )


def describe(change: Mapping[str, Any]) -> str:
    """A `diff` in a few lines, for the tool result and the chat card."""
    lines: list[str] = []
    lines.extend(f"Created table {name}." for name in change["created"])
    lines.extend(f"Dropped table {name}." for name in change["dropped"])
    for entry in change["changed"]:
        parts: list[str] = []
        if entry["columns_added"]:
            parts.append("added " + ", ".join(entry["columns_added"]))
        if entry["columns_removed"]:
            parts.append("removed " + ", ".join(entry["columns_removed"]))
        if entry["columns_retyped"]:
            parts.append("retyped " + ", ".join(entry["columns_retyped"]))
        before, after = entry["rows_before"], entry["rows_after"]
        if before != after:
            parts.append(f"rows {before} -> {after}")
        elif entry["data_changed"] and not parts:
            # Only when the columns are as they were: a new or dropped column
            # changes every row's contents by itself, and is already named.
            parts.append(f"changed values in its {after} rows")
        lines.append(f"{entry['name']}: {'; '.join(parts)}.")
    return "\n".join(lines) or "Nothing changed."


def _pg_message(exc: asyncpg.PostgresError) -> str:
    text = str(getattr(exc, "message", "") or exc)
    detail = getattr(exc, "detail", None)
    hint = getattr(exc, "hint", None)
    return " ".join(p for p in (text, detail, f"Hint: {hint}" if hint else "") if p)


def _is_fault(exc: BaseException) -> bool:
    return isinstance(exc, _CONNECTION_FAULTS)


# --- the agent's SQL ------------------------------------------------------------


async def _one(conn: asyncpg.Connection, statement: str) -> None:
    """Run exactly one statement of the agent's.

    Over the extended protocol, which refuses text holding more than one
    command. `conn.execute` with no arguments uses the simple protocol, which
    runs them all, and `tablesql.split` can be made to miscount: a string
    continued across a newline keeps its first piece's escape rules, so a
    COMMIT can sit inside what the scanner read as one literal. That COMMIT
    ended the change's transaction ahead of every check in it.
    """
    await conn.fetch(statement)


async def explain(sql: str, *, after: str = "") -> Any:
    """The database's plan for one statement, as the tables role. Nothing runs.

    Raises TableError with the database's own message when the statement
    would not: a column that is not there, a table this role cannot reach.

    `after` is a table change that has not been made: it is run first, inside
    the transaction that is then rolled back, so the plan is for the tables
    as they would be. Nothing of it is kept.
    """
    ahead = tablesql.check_run(after) if after.strip() else []
    async with _conn() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            for statement in ahead:
                await _one(conn, statement)
            plan = await conn.fetchval("EXPLAIN (VERBOSE, FORMAT JSON) " + sql)
        except asyncpg.PostgresError as exc:
            if _is_fault(exc):
                raise
            raise TableError(_pg_message(exc)) from exc
        finally:
            await tx.rollback()
    return json.loads(plan) if isinstance(plan, str) else plan


async def query(sql: str, *, limit: int = QUERY_ROW_LIMIT) -> dict[str, Any]:
    """Run one read. Returns `columns`, `rows` (dicts) and `truncated`."""
    statement = tablesql.check_query(sql)
    # The newline keeps a trailing `-- comment` from swallowing the bracket.
    wrapped = f"SELECT to_jsonb(q) AS r FROM (\n{statement}\n) q LIMIT {int(limit) + 1}"  # noqa: S608 - one checked read, in a read-only transaction, as the tables role
    try:
        async with _conn() as conn, conn.transaction(readonly=True):
            prepared = await conn.prepare(statement)
            columns = [a.name for a in prepared.get_attributes()]
            twice = sorted({c for c in columns if columns.count(c) > 1})
            if twice:
                # Rows come back as one JSON object each, which holds one
                # value per name: the second `id` would replace the first.
                msg = (
                    f"Two columns of this result are both named "
                    f"{', '.join(f'`{c}`' for c in twice)}, so one value would "
                    "be shown for both. Give each its own name with AS."
                )
                raise TableError(msg)
            rows = [r["r"] for r in await conn.fetch(wrapped)]
    except asyncpg.PostgresError as exc:
        if _is_fault(exc):
            raise
        raise TableError(_pg_message(exc)) from exc
    return {"columns": columns, "rows": rows[:limit], "truncated": len(rows) > limit}


async def run(
    sql: str,
    *,
    summary: str,
    actor: str,
    turn_id: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Run a change in one transaction, with a copy of every table taken first.

    Returns `id`, `summary`, `diff`, `tables` and `shape` (the schema after).
    Raises TableError, with nothing changed, if a statement fails or would
    leave something that could not be copied and put back.
    """
    statements = tablesql.check_run(sql)
    async with _change_lock:
        return await _run(
            statements,
            sql,
            summary=summary,
            actor=actor,
            turn_id=turn_id,
            conversation_id=conversation_id,
        )


async def _run(
    statements: list[str],
    sql: str,
    *,
    summary: str,
    actor: str,
    turn_id: str | None,
    conversation_id: str | None,
) -> dict[str, Any]:
    change_id = await kb.begin_table_change(
        "run",
        summary=summary,
        sql=sql,
        actor=actor,
        turn_id=turn_id,
        conversation_id=conversation_id,
    )
    try:
        async with _conn() as conn, conn.transaction():
            before = await _shape(conn)
            snapshot = await _snapshot(conn, change_id, before)
            # Written down before the SQL runs: if the process dies between
            # this transaction's commit and the record below, the next start
            # still has what a restore needs.
            await kb.finish_pending_detail(change_id, {"snapshot": snapshot})
            for number, statement in enumerate(statements, 1):
                try:
                    await _one(conn, statement)
                except asyncpg.PostgresError as exc:
                    if _is_fault(exc):
                        raise
                    msg = (
                        f"Statement {number} of {len(statements)} failed and "
                        f"nothing was changed: {_pg_message(exc)}"
                    )
                    raise TableError(msg) from exc
            after = await _shape(conn)
            _refuse_unsupported(after)
            for check in commit_checks:
                await check(conn, after)
            await _guard(conn)
    except BaseException:
        await _discard(change_id)
        raise
    change = diff(before, after)
    tables = touched(change)
    await kb.finish_table_change(
        change_id,
        tables=tables,
        detail={"snapshot": snapshot, "diff": change},
        snapshot=True,
    )
    await _prune()
    return {
        "id": change_id,
        "summary": summary,
        "diff": change,
        "tables": tables,
        "shape": after,
    }


def _refuse_unsupported(shape: Mapping[str, Any]) -> None:
    problems = tablesql.unsupported(shape)
    if problems:
        msg = "Nothing was changed. " + " ".join(problems)
        raise TableError(msg)


async def _discard(change_id: int) -> None:
    try:
        await kb.discard_table_change(change_id)
    except Exception:  # the next start settles it
        log.exception("could not discard table change %s", change_id)


# --- the Tables view: reading and editing rows -----------------------------------


async def read_table(name: str, *, limit: int = VIEW_ROW_LIMIT) -> dict[str, Any]:
    """One table for the view: its shape, and rows each with a version.

    `v` is the row's `xmin`, which changes whenever the row does. An edit
    sends it back, so a row that moved underneath is a conflict and not an
    overwrite.
    """
    async with _conn() as conn, conn.transaction(readonly=True):
        table = await _table(conn, name)
        key = _key_of(table)
        order = quote_ident(key) if key else "t.ctid"
        records = await conn.fetch(
            "SELECT to_jsonb(t) AS r, t.xmin::text AS v "  # noqa: S608 - a quoted catalog name
            f"FROM {qualified(name)} t ORDER BY {order} LIMIT {int(limit) + 1}"
        )
    rows = [{"row": r["r"], "v": r["v"]} for r in records[:limit]]
    return {"table": table, "rows": rows, "truncated": len(records) > limit}


async def _row(
    conn: asyncpg.Connection, table: Mapping[str, Any], key_value: str
) -> asyncpg.Record | None:
    key = _key_of(table)
    if key is None:
        msg = (
            f"`{table['name']}` has no single-column primary key, so its rows "
            "cannot be addressed. Ask for one to be added."
        )
        raise TableError(msg)
    return await conn.fetchrow(
        "SELECT to_jsonb(t) AS r, t.xmin::text AS v "  # noqa: S608 - quoted catalog names
        f"FROM {qualified(table['name'])} t WHERE t.{quote_ident(key)}::text = $1",
        key_value,
    )


async def read_row(name: str, key_value: str) -> dict[str, Any]:
    async with _conn() as conn, conn.transaction(readonly=True):
        table = await _table(conn, name)
        record = await _row(conn, table, key_value)
    if record is None:
        msg = f"`{name}` has no row {key_value}."
        raise NotFoundError(msg)
    return {"table": table, "row": record["r"], "v": record["v"]}


def _as_parameter(column: Mapping[str, Any], value: Any) -> str | None:
    """A value from the view as the text Postgres will cast to the column.

    An empty box means "no value" for everything but text, where an empty
    string is a value of its own.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (dict, list)):
        text = json.dumps(value)
    else:
        text = str(value)
    if text == "" and not _is_text(column["type"]):
        return None
    return text


def _writable(table: Mapping[str, Any], name: str) -> dict[str, Any]:
    column = _column(table, name)
    if column["identity"] or column["generated"]:
        msg = f"`{name}` is filled in by the table itself and cannot be edited."
        raise TableError(msg)
    return column


async def _record(
    kind: str, *, actor: str, summary: str, table: str, detail: dict[str, Any]
) -> int | None:
    """Write a row-level change down. A failure loses the Undo, not the edit."""
    try:
        change_id = await kb.begin_table_change(kind, summary=summary, actor=actor)
        await kb.finish_table_change(
            change_id, tables=[table], detail=detail, snapshot=False
        )
    except Exception:
        log.exception("a %s on %s was made but could not be recorded", kind, table)
        return None
    return change_id


async def update_cell(
    name: str, key_value: str, column: str, value: Any, *, version: str, actor: str
) -> dict[str, Any]:
    """Set one cell by hand. Returns the row as it now is, with its version."""
    try:
        async with _conn() as conn, conn.transaction():
            table = await _table(conn, name)
            col = _writable(table, column)
            if column == _key_of(table):
                # The key is the row's address: the change record, its Undo
                # and every link to the row are written against it.
                msg = (
                    f"`{column}` is the key of `{name}` and is not edited "
                    "here. Ask the agent to change it, or add the row again "
                    "under the new key."
                )
                raise TableError(msg)
            before = await _row(conn, table, key_value)
            if before is None:
                msg = f"`{name}` has no row {key_value}."
                raise NotFoundError(msg)
            if before["v"] != version:
                msg = "That row changed since you opened it. Reload and try again."
                raise ConflictError(msg)
            key = quote_ident(_key_of(table) or "")
            after = await conn.fetchrow(
                f"UPDATE {qualified(name)} t SET {quote_ident(column)} = "  # noqa: S608 - quoted catalog names; the type is the catalog's own text
                f"($2::text)::{col['type']} WHERE t.{key}::text = $1 "
                "RETURNING to_jsonb(t) AS r, t.xmin::text AS v",
                key_value,
                _as_parameter(col, value),
            )
    except asyncpg.PostgresError as exc:
        if _is_fault(exc):
            raise
        raise TableError(_pg_message(exc)) from exc
    change_id = await _record(
        "cell",
        actor=actor,
        summary=f"{name} row {key_value}: {column}",
        table=name,
        detail={
            "table": name,
            "key": key_value,
            "column": column,
            "before": before["r"].get(column),
            "after": after["r"].get(column),
        },
    )
    return {"row": after["r"], "v": after["v"], "change_id": change_id}


async def add_row(
    name: str, values: Mapping[str, Any], *, actor: str
) -> dict[str, Any]:
    """Add one row by hand from `values` (column -> text)."""
    try:
        async with _conn() as conn, conn.transaction():
            table = await _table(conn, name)
            columns = [_writable(table, c) for c in values]
            target = qualified(name)
            if columns:
                names = ", ".join(quote_ident(c["name"]) for c in columns)
                casts = ", ".join(
                    f"(${i}::text)::{c['type']}" for i, c in enumerate(columns, 1)
                )
                sql = f"INSERT INTO {target} AS t ({names}) VALUES ({casts})"  # noqa: S608 - quoted catalog names
            else:
                sql = f"INSERT INTO {target} AS t DEFAULT VALUES"
            after = await conn.fetchrow(
                sql + " RETURNING to_jsonb(t) AS r, t.xmin::text AS v",
                *(_as_parameter(c, values[c["name"]]) for c in columns),
            )
    except asyncpg.PostgresError as exc:
        if _is_fault(exc):
            raise
        raise TableError(_pg_message(exc)) from exc
    key = _key_of(table)
    key_value = "" if key is None else str(after["r"].get(key))
    change_id = None
    if key is not None:
        change_id = await _record(
            "add",
            actor=actor,
            summary=f"{name}: added row {key_value}",
            table=name,
            detail={"table": name, "key": key_value, "after": after["r"]},
        )
    return {"row": after["r"], "v": after["v"], "change_id": change_id}


async def delete_row(
    name: str, key_value: str, *, version: str, actor: str
) -> dict[str, Any]:
    """Delete one row by hand, if it is still the row the caller saw."""
    try:
        async with _conn() as conn, conn.transaction():
            table = await _table(conn, name)
            before = await _row(conn, table, key_value)
            if before is None:
                msg = f"`{name}` has no row {key_value}."
                raise NotFoundError(msg)
            if before["v"] != version:
                msg = "That row changed since you opened it. Reload and try again."
                raise ConflictError(msg)
            await conn.execute(
                f"DELETE FROM {qualified(name)} t "  # noqa: S608 - quoted catalog names
                f"WHERE t.{quote_ident(_key_of(table) or '')}::text = $1",
                key_value,
            )
    except asyncpg.PostgresError as exc:
        if _is_fault(exc):
            raise
        raise TableError(_pg_message(exc)) from exc
    change_id = await _record(
        "delete",
        actor=actor,
        summary=f"{name}: deleted row {key_value}",
        table=name,
        detail={"table": name, "key": key_value, "before": before["r"]},
    )
    return {"change_id": change_id}


# --- undo -------------------------------------------------------------------------

# Asked before a copy is put back: has anyone outside the household written
# since this moment? app/sites.py sets it. Putting the copy back would lose
# their rows, and they cannot be asked.
visitor_wrote_since: Callable[[Any], Awaitable[bool]] | None = None

_undo_lock = asyncio.Lock()


async def undo(change_id: int, *, by: str) -> dict[str, Any]:
    """Put one change back. Returns `{id, summary, tables, undo_id}`.

    Raises NotFoundError for no such change, and ConflictError when putting
    it back would lose something: it was already undone, later changes still
    stand, its copies are gone, or the row no longer holds what it left.
    """
    # One undo at a time, and the change is read inside the lock: two
    # requests for the same change otherwise both passed "not undone yet".
    async with _undo_lock:
        return await _undo(change_id, by)


async def _undo(change_id: int, by: str) -> dict[str, Any]:
    change = await kb.get_table_change(change_id)
    if change is None or change["state"] != "done":
        msg = "There is no such change."
        raise NotFoundError(msg)
    if change["undone_at"] is not None:
        msg = "That change was already undone."
        raise ConflictError(msg)
    if change["kind"] in ("run", "undo"):
        async with _change_lock:
            undo_id = await _undo_run(change, by)
    else:
        undo_id = None
        await _undo_row(change)
    await kb.mark_table_change_undone(change_id, by)
    if change["kind"] == "undo" and change["undoes"]:
        # Undoing an undo puts the original change back in force.
        await kb.restore_table_change(change["undoes"])
    return {
        "id": change_id,
        "summary": change["summary"],
        "tables": list(change["tables"]),
        "undo_id": undo_id,
        # Where the change's own card is, so the undo can be marked on it.
        "conversation_id": change["conversation_id"],
    }


async def _undo_run(change: Mapping[str, Any], by: str) -> int:
    change_id = change["id"]
    if not change["snapshot"]:
        msg = (
            "That change is too old to undo: only the newest "
            f"{SNAPSHOTS_KEPT} keep the copies an undo needs."
        )
        raise ConflictError(msg)
    # Putting an undo back (a redo) is only safe while it is the newest thing
    # that happened; an undo and its change otherwise cancel out.
    later = await kb.table_changes_after(
        change_id, include_undos=change["kind"] == "undo"
    )
    if later:
        named = "; ".join(f"#{c['id']} {c['summary']}".strip() for c in later[:5])
        msg = (
            f"{len(later)} later change(s) still stand and would be lost: "
            f"{named}. Undo those first, newest first."
        )
        raise ConflictError(msg)
    if visitor_wrote_since is not None and await visitor_wrote_since(
        change["created_at"]
    ):
        msg = (
            "A visitor to one of your sites has written since that change, "
            "and undoing it would lose what they wrote."
        )
        raise ConflictError(msg)
    undo_id = await kb.begin_table_change(
        "undo", summary=f"Undo: {change['summary']}".strip(), actor=by, undoes=change_id
    )
    try:
        async with _conn() as conn, conn.transaction():
            before = await _shape(conn)
            snapshot = await _snapshot(conn, undo_id, before)
            await kb.finish_pending_detail(undo_id, {"snapshot": snapshot})
            await _restore(conn, change_id, change["detail"].get("snapshot") or {})
            after = await _shape(conn)
            for check in commit_checks:
                await check(conn, after)
            await _guard(conn)
    except asyncpg.PostgresError as exc:
        await _discard(undo_id)
        if _is_fault(exc):
            raise
        raise ConflictError(_pg_message(exc)) from exc
    except BaseException:
        await _discard(undo_id)
        raise
    restored = diff(before, after)
    await kb.finish_table_change(
        undo_id,
        tables=touched(restored),
        detail={"snapshot": snapshot, "diff": restored},
        snapshot=True,
    )
    await _prune()
    return undo_id


_MOVED = "That row has changed since, so it was left as it is."


async def _undo_row(change: Mapping[str, Any]) -> None:
    detail = change["detail"]
    name, key_value = str(detail.get("table")), str(detail.get("key"))
    try:
        async with _conn() as conn, conn.transaction():
            table = await _table(conn, name)
            key = _key_of(table)
            if key is None:
                raise ConflictError(_MOVED)
            target = qualified(name)
            where = f"t.{quote_ident(key)}::text = $1"
            current = await _row(conn, table, key_value)
            if change["kind"] == "cell":
                column = str(detail.get("column"))
                if current is None or column not in current["r"]:
                    raise ConflictError(_MOVED)
                if current["r"][column] != detail.get("after"):
                    raise ConflictError(_MOVED)
                await conn.execute(
                    f"UPDATE {target} t SET {quote_ident(column)} = "  # noqa: S608 - quoted catalog names
                    f"(jsonb_populate_record(NULL::{target}, $2::jsonb))."
                    f"{quote_ident(column)} WHERE {where}",
                    key_value,
                    {column: detail.get("before")},
                )
            elif change["kind"] == "add":
                if current is None:
                    return  # already gone, which is what the undo wanted
                if current["r"] != detail.get("after"):
                    raise ConflictError(_MOVED)
                await conn.execute(f"DELETE FROM {target} t WHERE {where}", key_value)  # noqa: S608 - quoted catalog names
            else:  # delete
                if current is not None:
                    msg = "A row with that key exists again, so it was left alone."
                    raise ConflictError(msg)
                cols = ", ".join(quote_ident(c) for c in _insertable(table))
                await conn.execute(
                    f"INSERT INTO {target} ({cols}) OVERRIDING SYSTEM VALUE "  # noqa: S608 - quoted catalog names
                    f"SELECT {cols} "
                    f"FROM jsonb_populate_record(NULL::{target}, $1::jsonb)",
                    detail.get("before") or {},
                )
    except asyncpg.PostgresError as exc:
        if _is_fault(exc):
            raise
        raise ConflictError(_pg_message(exc)) from exc
