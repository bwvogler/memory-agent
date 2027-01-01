"""What SQL the agent may run on household tables, as pure checks.

None of this is the control. The control is the database role the SQL runs
as (`scripts/household-roles.sql`): it owns the `household` schema and can
touch nothing else, whatever a statement says. These checks do two smaller
jobs (docs/decisions/0032):

- keep a change inside one transaction, so the snapshot taken before it and
  the change itself commit or roll back together. That needs statements split
  here and run one at a time, and no `COMMIT` among them;
- keep the tables to a shape `tablestore` can copy and put back: plain
  tables with identity keys, constraints and indexes. A view, a trigger or a
  `serial` column would make Undo restore something other than what was there.

Pure and stdlib-only, so the fast tier covers every branch.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

SCHEMA = "household"
UNDO_SCHEMA = "household_undo"

# A table or column the Tables view can address in a URL and a page can use
# as a JavaScript key without quoting. Forty characters leaves room for the
# snapshot prefix inside Postgres's 63.
NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
MAX_TABLES = 100
MAX_COLUMNS = 60
MAX_SQL_CHARS = 20_000
MAX_STATEMENTS = 40


class TableError(Exception):
    """A refusal or a database complaint, worded for the agent to read."""


def quote_ident(name: str) -> str:
    """`name` as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def qualified(name: str, schema: str = SCHEMA) -> str:
    return f"{quote_ident(schema)}.{quote_ident(name)}"


_IDENT_CHAR = re.compile(r"[A-Za-z0-9_$\x80-\uffff]")
_DOLLAR_TAG = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def _scan(sql: str) -> list[tuple[str, str]]:
    """`sql` as (statement, statement without comments or literal bodies).

    The second is what keyword checks read: a `COMMIT` inside a string or a
    comment is not a command. Raises TableError for a string or comment that
    never ends, since everything after it would be read as its body.
    """
    out: list[tuple[str, str]] = []
    raw: list[str] = []
    code: list[str] = []
    i, n = 0, len(sql)

    def flush() -> None:
        text, bare = "".join(raw).strip(), "".join(code).strip()
        if bare:
            out.append((text, bare))
        raw.clear()
        code.clear()

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            end = n if end == -1 else end
            raw.append(sql[i:end])
            code.append(" ")
            i = end
        elif ch == "/" and nxt == "*":
            depth, j = 1, i + 2
            while j < n and depth:
                if sql.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif sql.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if depth:
                msg = "A /* comment is never closed."
                raise TableError(msg)
            raw.append(sql[i:j])
            code.append(" ")
            i = j
        elif ch in "'\"":
            # E'...' takes backslash escapes; a plain string and an
            # identifier double the quote instead.
            escapes = (
                ch == "'"
                and i > 0
                and sql[i - 1] in "eE"
                and not (i > 1 and _IDENT_CHAR.match(sql[i - 2]))
            )
            j = i + 1
            while j < n:
                if escapes and sql[j] == "\\":
                    j += 2
                elif sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                    else:
                        break
                else:
                    j += 1
            if j >= n:
                msg = f"A {ch} quote is never closed."
                raise TableError(msg)
            raw.append(sql[i : j + 1])
            # An identifier keeps its text: it can be a name a check reads.
            code.append(sql[i : j + 1] if ch == '"' else "''")
            i = j + 1
        elif (
            ch == "$"
            and (tag := _DOLLAR_TAG.match(sql, i))
            and not (i > 0 and _IDENT_CHAR.match(sql[i - 1]))
        ):
            end = sql.find(tag.group(0), tag.end())
            if end == -1:
                msg = f"A {tag.group(0)} quote is never closed."
                raise TableError(msg)
            end += len(tag.group(0))
            raw.append(sql[i:end])
            code.append("''")
            i = end
        elif ch == ";":
            flush()
            i += 1
        else:
            raw.append(ch)
            code.append(ch)
            i += 1
    flush()
    return out


def split(sql: str) -> list[str]:
    """The statements in `sql`, in order, each without its semicolon."""
    return [text for text, _ in _scan(sql)]


_WORD = re.compile(r"[A-Za-z_]+")


def _leading(bare: str) -> list[str]:
    """The first three keywords of a statement, upper case."""
    return [w.upper() for w in _WORD.findall(bare.lstrip("( \t\r\n"))[:3]]


# Reads. `TABLE x` is `SELECT * FROM x`.
_QUERY_STARTS = {"SELECT", "WITH", "VALUES", "TABLE"}
# Writes to rows, and the DDL a plain table needs. Anything else - a view, a
# function, a trigger, COPY, DO, SET, and every transaction command - is not
# here, and `unsupported` below catches what a permitted statement can still
# leave behind.
_RUN_STARTS = {"INSERT", "UPDATE", "DELETE", "TRUNCATE", "WITH", "COMMENT"}
_DDL_OBJECTS = {
    "CREATE": {("TABLE",), ("INDEX",), ("UNIQUE", "INDEX")},
    "ALTER": {("TABLE",), ("INDEX",)},
    "DROP": {("TABLE",), ("INDEX",)},
}
# Named anywhere, quoted or not. An advisory lock outlives a statement and
# `kb.claim_schedule` depends on one; the undo copies are not the agent's to
# edit, since Undo trusts them; a temporary table outlives the change on a
# pooled connection and no copy holds it.
_REFUSED_NAMES = ("pg_advisory", "pg_temp", UNDO_SCHEMA)

_HOW_TO_READ = "Use mcp__tables__query for a read."


# `U&"..."` and `U&'...'` spell a name or a string by code point, so
# `U&"household\005Fundo"` names the undo schema without containing its name.
_UNICODE_ESCAPED = re.compile(r"\bU&\s*[\"']", re.IGNORECASE)


def _refuse_names(sql: str) -> None:
    lowered = sql.lower()
    if _UNICODE_ESCAPED.search(sql):
        msg = (
            "Refused: a statement may not use a Unicode-escaped name or "
            'string (U&"..."). Write the name itself.'
        )
        raise TableError(msg)
    for name in _REFUSED_NAMES:
        if name in lowered:
            msg = f"Refused: a statement may not name `{name}`."
            raise TableError(msg)


def _bounded(sql: str) -> str:
    sql = (sql or "").strip()
    if not sql:
        msg = "No SQL was given."
        raise TableError(msg)
    if len(sql) > MAX_SQL_CHARS:
        msg = f"That is over {MAX_SQL_CHARS:,} characters. Send it in parts."
        raise TableError(msg)
    _refuse_names(sql)
    return sql


def check_query(sql: str) -> str:
    """The one read statement in `sql`, or TableError."""
    scanned = _scan(_bounded(sql))
    if len(scanned) != 1:
        msg = "A query is exactly one statement."
        raise TableError(msg)
    text, bare = scanned[0]
    words = _leading(bare)
    if not words or words[0] not in _QUERY_STARTS:
        msg = (
            "A query starts with SELECT, WITH, VALUES or TABLE. "
            "Use mcp__tables__run to change anything."
        )
        raise TableError(msg)
    return text


def check_run(sql: str) -> list[str]:
    """The statements of one change, in order, or TableError."""
    scanned = _scan(_bounded(sql))
    if not scanned:
        msg = "No SQL was given."
        raise TableError(msg)
    if len(scanned) > MAX_STATEMENTS:
        msg = f"That is over {MAX_STATEMENTS} statements. Send it in parts."
        raise TableError(msg)
    for text, bare in scanned:
        words = _leading(bare)
        first = words[0] if words else ""
        if first in _RUN_STARTS:
            continue
        if first in _DDL_OBJECTS:
            rest = tuple(words[1:])
            if any(rest[: len(obj)] == obj for obj in _DDL_OBJECTS[first]):
                continue
            msg = (
                f"Refused: `{first} {' '.join(rest[:1])}`. Household tables are "
                "plain tables and their indexes: CREATE/ALTER/DROP TABLE and "
                "INDEX only."
            )
            raise TableError(msg)
        if first in _QUERY_STARTS:
            msg = f"`{text[:60]}` only reads. {_HOW_TO_READ}"
            raise TableError(msg)
        msg = (
            f"Refused: a change may not contain `{first or text[:20]}`. It is "
            "INSERT, UPDATE, DELETE, TRUNCATE, and CREATE/ALTER/DROP of tables "
            "and indexes, all in one transaction that this tool opens and "
            "closes."
        )
        raise TableError(msg)
    return [text for text, _ in scanned]


def unsupported(shape: Mapping[str, Any]) -> list[str]:
    """Why the schema `shape` describes could not be copied and put back.

    `shape` is what `tablestore._shape` reads from the catalog after a
    change's statements have run and before it commits: `tables` (each with
    `name`, `kind`, `columns` of `name`/`default`/`identity`), and the counts
    of other things found in the schema. Empty means the change may commit.
    """
    problems: list[str] = []
    tables: Iterable[Mapping[str, Any]] = shape.get("tables") or []
    count = 0
    for table in tables:
        count += 1
        name = str(table.get("name") or "")
        kind = str(table.get("kind") or "r")
        if kind != "r":
            what = {"v": "a view", "m": "a materialized view", "p": "partitioned"}
            problems.append(
                f"`{name}` is {what.get(kind, 'not a plain table')}. Only plain "
                "tables are kept here; a join belongs in a query."
            )
            continue
        if not NAME.fullmatch(name):
            problems.append(
                f"Table name `{name}` must be lower-case letters, digits and "
                "underscores, starting with a letter, at most 40 characters."
            )
        columns = list(table.get("columns") or [])
        if len(columns) > MAX_COLUMNS:
            problems.append(f"`{name}` has over {MAX_COLUMNS} columns.")
        for column in columns:
            col = str(column.get("name") or "")
            if not NAME.fullmatch(col):
                problems.append(
                    f"Column `{name}.{col}` must be lower-case letters, digits "
                    "and underscores, starting with a letter."
                )
            default = str(column.get("default") or "")
            if "nextval(" in default.lower() and not column.get("identity"):
                problems.append(
                    f"`{name}.{col}` is a serial column. Use "
                    "`bigint GENERATED ALWAYS AS IDENTITY` instead, so an undo "
                    "can restore it."
                )
        if table.get("inherits"):
            problems.append(f"`{name}` inherits from another table.")
    if count > MAX_TABLES:
        problems.append(f"There would be over {MAX_TABLES} tables.")
    for key, what in (
        ("functions", "a function"),
        ("triggers", "a trigger"),
        ("rules", "a rule"),
        ("policies", "a row-level policy"),
        ("loose_sequences", "a sequence of its own"),
        ("types", "a type of its own"),
    ):
        if shape.get(key):
            problems.append(
                f"The change would leave {what} in the schema. Only tables, "
                "their constraints and their indexes are kept here."
            )
    return problems
