"""A site's statements: the SQL a person approves (docs/decisions/0032).

A site's whole access to the household's tables is a short list of named
statements, stored with its design as one version. This module is the pure
half: it checks a statement's form and compiles its named parameters into
the one-argument SQL `site_api.run` executes. What a statement may *reach* is
decided by the database role it runs as, not here; `app/sitestore.py` proves
each one against that role before it is saved.

Named parameters, not positional, for two reasons. The page calls
`site.run('claim', {id: 7})` and the names are what a person reads on the
approval card. And three names belong to the server: `:visitor`,
`:visitor_name` and `:visitor_email` are filled from the signed-in visitor's
own record, whatever the page sent.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from .tablesql import TableError, split

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

READ = "read"
WRITE = "write"
KINDS = (READ, WRITE)

# A statement's name, as the page calls it and the card shows it.
NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
PARAM = re.compile(r"[a-z][a-z0-9_]{0,39}")
# What a page-supplied value may be cast to. A fixed list: the type's name is
# written into the SQL.
TYPES = (
    "text",
    "bigint",
    "integer",
    "numeric",
    "boolean",
    "date",
    "timestamptz",
    "uuid",
)
# Filled by the server from the visitor's record; a page cannot supply them.
VISITOR_PARAMS = ("visitor", "visitor_name", "visitor_email")

MAX_STATEMENTS = 12
MAX_PARAMS = 12
MAX_SQL_CHARS = 4_000

_READ_LEADS = ("select", "with", "table", "values")
_WRITE_LEADS = ("insert", "update", "delete")
# Refused wherever they appear: the functions that are the public surface,
# the undo copies, and advisory locks (kb.claim_schedule uses one).
# `_to_xml` is `query_to_xml`, `table_to_xml` and their kin: each runs or
# reads whatever its text argument names, which the plan cannot show, so a
# statement using one read tables its review said it did not.
_FORBIDDEN = ("site_api", "household_undo", "pg_advisory", "_to_xml")
# A name list cannot be the rule for functions: `ts_stat` runs its text as a
# query too, and there will be another. So a statement may call only the
# functions named here, none of which runs SQL or reads a table it is not
# given. One that is missing is refused by name, and the fix is to add it
# here after checking what it does, or to write the statement without it.
_FUNCTIONS = frozenset(
    [
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "bool_and",
        "bool_or",
        "every",
        "string_agg",
        "array_agg",
        "jsonb_agg",
        "json_agg",
        "jsonb_object_agg",
        "json_object_agg",
        "row_number",
        "rank",
        "dense_rank",
        "ntile",
        "lag",
        "lead",
        "first_value",
        "last_value",
        "coalesce",
        "nullif",
        "greatest",
        "least",
        "lower",
        "upper",
        "initcap",
        "trim",
        "btrim",
        "ltrim",
        "rtrim",
        "length",
        "char_length",
        "substring",
        "substr",
        "left",
        "right",
        "replace",
        "concat",
        "concat_ws",
        "position",
        "strpos",
        "split_part",
        "starts_with",
        "lpad",
        "rpad",
        "repeat",
        "reverse",
        "format",
        "regexp_replace",
        "regexp_match",
        "array_length",
        "cardinality",
        "unnest",
        "array_to_string",
        "string_to_array",
        "array_position",
        "array_remove",
        "array_append",
        "round",
        "floor",
        "ceil",
        "ceiling",
        "abs",
        "mod",
        "trunc",
        "sign",
        "power",
        "sqrt",
        "random",
        "now",
        "date_trunc",
        "date_part",
        "extract",
        "age",
        "to_char",
        "to_date",
        "to_timestamp",
        "make_date",
        "make_interval",
        "generate_series",
        "gen_random_uuid",
        "jsonb_build_object",
        "json_build_object",
        "jsonb_build_array",
        "json_build_array",
        "to_jsonb",
        "to_json",
        "jsonb_array_elements",
        "jsonb_array_elements_text",
        "jsonb_array_length",
        "to_tsvector",
        "to_tsquery",
        "plainto_tsquery",
        "websearch_to_tsquery",
        "ts_rank",
    ]
)
# Words that take a parenthesis without being a call, and types written
# with a length.
_NOT_CALLS = frozenset(
    [
        "select",
        "from",
        "where",
        "and",
        "or",
        "not",
        "in",
        "exists",
        "any",
        "all",
        "some",
        "values",
        "as",
        "on",
        "using",
        "when",
        "then",
        "else",
        "case",
        "by",
        "over",
        "filter",
        "having",
        "union",
        "intersect",
        "except",
        "join",
        "into",
        "set",
        "returning",
        "with",
        "distinct",
        "array",
        "row",
        "limit",
        "offset",
        "between",
        "like",
        "ilike",
        "is",
        "group",
        "order",
        "partition",
        "within",
        "cast",
        "interval",
        "conflict",
        "lateral",
        "rollup",
        "cube",
        "sets",
        "overlaps",
        "to",
        "numeric",
        "decimal",
        "varchar",
        "char",
        "character",
        "varying",
        "time",
        "timestamp",
        "timestamptz",
        "bit",
        "float",
    ]
)
_CALL = re.compile(r"([a-z_][a-z0-9_]*)\s*\(")
# A table's column list, and an alias's, are a name and a parenthesis too.
_COLUMN_LIST = re.compile(r"(?:\binsert\s+into|\bas)\s+(?:[a-z_][a-z0-9_]*\s*\.\s*)?$")
_FIELD_CALL = re.compile(r"[)\]]\s*\.|:[a-z_][a-z0-9_]*\s*\.")
_QUOTED_TABLE = re.compile(r"\binsert\s+into\s+(?:[a-z_][a-z0-9_]*\s*\.\s*)?$")
_PLAIN_ONLY = (
    ("--", "a comment (`--`)"),
    ("/*", "a comment (`/*`)"),
    ("\\", "a backslash"),
    ("$", "a `$`: write parameters as `:name`"),
)
# Stands where a quoted name was, so `"any name"(...)` is seen as a call.
_QUOTED = "\x00"


def _refuse_calls(name: str, source: str) -> None:
    """Refuse a call to any function outside `_FUNCTIONS`.

    The plan lists the tables a statement touches, and the review is worded
    from that. A function that runs query text reads tables the plan cannot
    show, so "reads no table" was a line a visitor could make untrue.
    """
    if re.search(r"\bU&\s*[\"']", source, re.IGNORECASE):
        msg = f"Statement `{name}`: write names and text plainly, not as `U&`."
        raise SiteError(msg)
    # This check reads the statement its own way and Postgres reads it
    # another, and each place the two can disagree hid a call: a comment
    # between a name and its bracket, a backslash in an `E''` string
    # continued on the next line, a `$` in a name read as a dollar quote.
    # So a site statement has none of them. What is left is `'text'` and
    # `"name"`, each ended by its own quote, which both readers agree on.
    for mark, what in _PLAIN_ONLY:
        if mark in source:
            msg = f"Statement `{name}` may not hold {what}."
            raise SiteError(msg)
    code = "".join(
        text.lower() if is_code else (_QUOTED if text.startswith('"') else " '' ")
        for is_code, text in _segments(source)
    )
    for match in re.finditer(_QUOTED + r"\s*\(", code):
        # A quoted table's column list is not a call.
        if _QUOTED_TABLE.search(code[: match.start()]):
            continue
        msg = (
            f"Statement `{name}` calls a function by a quoted name. Write "
            "the function's name plainly."
        )
        raise SiteError(msg)
    # `(x).f` is `f(x)` to Postgres: a call with no bracket after the name.
    # The cost is `(row).column`, which a statement can write as a join.
    if _FIELD_CALL.search(code):
        msg = (
            f"Statement `{name}` takes a field of a bracketed value, "
            "`(x).name`, which is also how a function is called. Write it "
            "without that."
        )
        raise SiteError(msg)
    for match in _CALL.finditer(code):
        word = match.group(1)
        if word in _FUNCTIONS or word in _NOT_CALLS:
            continue
        if _COLUMN_LIST.search(code[: match.start()]):
            continue
        msg = (
            f"Statement `{name}` calls `{word}`, which a site statement may "
            "not: only functions known to read nothing but what they are "
            "given. Write it without that function."
        )
        raise SiteError(msg)


# The argument, as `site_api.run` passes it and as a check stands in for it.
# The stand-in is a subquery so that the planner cannot work it out: written
# as a constant, every parameter folded to NULL, `col = NULL` was proven
# empty, and the plan named no table at all. The row-level guard holds a
# statement to the tables its plan named, so that statement then read nothing.
ARG = "$1::jsonb"
CHECK_ARG = "(SELECT '{}'::jsonb)"


class SiteError(TableError):
    """A site, version or statement that cannot be saved as given."""


def _lead(sql: str) -> str:
    match = re.match(r"\s*\(*\s*([A-Za-z]+)", sql)
    return match.group(1).lower() if match else ""


def _segments(sql: str) -> Iterable[tuple[bool, str]]:
    """`sql` as `(is_code, text)` pieces: strings, quoted names and comments
    are passed over whole, so a `:name` inside one is never a parameter."""
    i, n, start = 0, len(sql), 0
    while i < n:
        ch = sql[i]
        end = None
        if ch == "'":
            j = i + 1
            while j < n:
                doubled = sql[j] == "'" and sql[j + 1 : j + 2] == "'"
                escaped = sql[j] == "\\" and i > 0 and sql[i - 1] in "eE"
                if doubled or escaped:
                    j += 2
                elif sql[j] == "'":
                    break
                else:
                    j += 1
            end = j + 1
        elif ch == '"':
            j = sql.find('"', i + 1)
            end = n if j < 0 else j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            end = n if j < 0 else j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            end = n if j < 0 else j + 2
        elif ch == "$":
            tag = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if tag:
                j = sql.find(tag.group(0), i + len(tag.group(0)))
                end = n if j < 0 else j + len(tag.group(0))
        if end is None:
            i += 1
            continue
        if start < i:
            yield True, sql[start:i]
        yield False, sql[i:end]
        i = start = end
    if start < n:
        yield True, sql[start:]


# `:name`, but not the second colon of a `::cast` and not `a:b` slices.
_PLACEHOLDER = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


def _substitute(sql: str, types: Mapping[str, str], arg: str) -> tuple[str, list[str]]:
    used: list[str] = []

    def swap(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in types:
            msg = (
                f"`:{name}` is used but not declared. Declare it in `params` "
                f"with a type, or use one of the visitor's own: "
                f"{', '.join(':' + v for v in VISITOR_PARAMS)}."
            )
            raise SiteError(msg)
        if name not in used:
            used.append(name)
        return f"(({arg})->>'{name}')::{types[name]}"

    out = "".join(
        _PLACEHOLDER.sub(swap, text) if is_code else text
        for is_code, text in _segments(sql)
    )
    return out, used


def compile_statement(
    name: str, kind: str, sql: str, params: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """One statement, checked and compiled. Raises SiteError saying why not.

    Returns `{name, kind, source, sql, check_sql, params, visitor}`: `source`
    is what the person reads, `sql` is what runs (its one argument is the
    values as JSON), `check_sql` is the same with an empty argument written
    in, for a dry run, and `visitor` says whether a write names the visitor.
    """
    if not isinstance(name, str) or not NAME.fullmatch(name):
        msg = (
            f"A statement's name is lower-case letters, digits and "
            f"underscores, starting with a letter; got {name!r}."
        )
        raise SiteError(msg)
    if kind not in KINDS:
        msg = f"Statement `{name}`: kind is `read` or `write`, not {kind!r}."
        raise SiteError(msg)
    source = (sql or "").strip().rstrip(";").strip()
    if not source:
        msg = f"Statement `{name}` has no SQL."
        raise SiteError(msg)
    if len(source) > MAX_SQL_CHARS:
        msg = f"Statement `{name}` is over {MAX_SQL_CHARS} characters."
        raise SiteError(msg)
    try:
        parts = split(source)
    except TableError as exc:
        msg = f"Statement `{name}`: {exc}"
        raise SiteError(msg) from exc
    if len(parts) != 1:
        msg = f"Statement `{name}` must be exactly one SQL statement."
        raise SiteError(msg)
    code = "".join(t for is_code, t in _segments(source) if is_code).lower()
    # Anywhere at all, quoted names and strings included: a false refusal
    # costs a rewording, and a quoted name is still a name.
    for word in _FORBIDDEN:
        if word in source.lower():
            msg = f"Statement `{name}` may not name `{word}`."
            raise SiteError(msg)
    _refuse_calls(name, source)
    if "$" in code:
        msg = (
            f"Statement `{name}`: write parameters as `:name`, not `$1`, so "
            "the approval card can say what each one is."
        )
        raise SiteError(msg)
    lead = _lead(source)
    if kind == READ and lead not in _READ_LEADS:
        msg = f"Statement `{name}` is a read, so it must be one SELECT."
        raise SiteError(msg)
    if kind == WRITE and lead not in _WRITE_LEADS:
        msg = (
            f"Statement `{name}` is a write, so it must be one INSERT, "
            "UPDATE or DELETE."
        )
        raise SiteError(msg)

    declared = dict(params or {})
    if len(declared) > MAX_PARAMS:
        msg = f"Statement `{name}` declares more than {MAX_PARAMS} parameters."
        raise SiteError(msg)
    for param, kind_of in declared.items():
        if not isinstance(param, str) or not PARAM.fullmatch(param):
            msg = f"Statement `{name}`: {param!r} is not a parameter name."
            raise SiteError(msg)
        if param in VISITOR_PARAMS:
            msg = (
                f"Statement `{name}`: `:{param}` is filled in by the server "
                "from who is signed in. Do not declare it."
            )
            raise SiteError(msg)
        if kind_of not in TYPES:
            msg = (
                f"Statement `{name}`: `:{param}` has type {kind_of!r}; use "
                f"one of {', '.join(TYPES)}."
            )
            raise SiteError(msg)
    types = {**declared, **dict.fromkeys(VISITOR_PARAMS, "text")}
    compiled, used = _substitute(source, types, ARG)
    check_sql, _ = _substitute(source, types, CHECK_ARG)
    unused = [p for p in declared if p not in used]
    if unused:
        msg = (
            f"Statement `{name}` declares {', '.join(':' + p for p in unused)} "
            "and never uses it."
        )
        raise SiteError(msg)
    return {
        "name": name,
        "kind": kind,
        "source": source,
        "sql": compiled,
        "check_sql": check_sql,
        "params": declared,
        "visitor": _limits_to_visitor(source, used),
    }


_VISITOR_ID = re.compile(r":visitor\b(?!_)")


def _limits_to_visitor(source: str, used: list[str]) -> bool:
    """Whether a statement uses who is signed in: `:visitor` itself.

    The name and the email are text a row may share with someone else, so a
    statement that only stores one of them is tied to nobody. Where the
    parameter sits is not judged: `SET who = :visitor WHERE who IS NULL` is
    a claim, and the SQL is on the card for a person to read.
    """
    return "visitor" in used and bool(_VISITOR_ID.search(source))


def compile_all(statements: Any) -> dict[str, dict[str, Any]]:
    """A site's whole list, keyed by name. Raises SiteError on the first fault.

    Takes a list of `{name, kind, sql, params}`.
    """
    if not isinstance(statements, list):
        msg = "Statements are a list of {name, kind, sql, params}."
        raise SiteError(msg)
    if len(statements) > MAX_STATEMENTS:
        msg = f"A site may have at most {MAX_STATEMENTS} statements."
        raise SiteError(msg)
    out: dict[str, dict[str, Any]] = {}
    for item in statements:
        if not isinstance(item, dict):
            msg = "Each statement is {name, kind, sql, params}."
            raise SiteError(msg)
        params = item.get("params") or {}
        if not isinstance(params, dict):
            msg = "A statement's params are {name: type}."
            raise SiteError(msg)
        one = compile_statement(
            item.get("name") or "",
            item.get("kind") or "",
            item.get("sql") or "",
            params,
        )
        if one["name"] in out:
            msg = f"Two statements are named `{one['name']}`."
            raise SiteError(msg)
        out[one["name"]] = one
    return out


def tables_of(plan: Any) -> dict[str, list[str]]:
    """Which tables a statement reads and writes, from the database's own plan.

    `plan` is the parsed result of `EXPLAIN (VERBOSE, FORMAT JSON)`. A table a
    write changes is listed under `writes` only. Names are schema-qualified
    unless the schema is `household`.
    """
    reads: set[str] = set()
    writes: set[str] = set()

    def named(node: Mapping[str, Any]) -> str | None:
        relation = node.get("Relation Name")
        if not relation:
            return None
        schema = node.get("Schema") or "household"
        return str(relation) if schema == "household" else f"{schema}.{relation}"

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        name = named(node)
        if name:
            (writes if node.get("Node Type") == "ModifyTable" else reads).add(name)
        for value in node.values():
            if isinstance(value, (dict, list)):
                walk(value)

    walk(plan)
    return {"reads": sorted(reads - writes), "writes": sorted(writes)}


SLUG = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])")
SITE_NAME = re.compile(r"[a-z][a-z0-9-]{1,39}")
AUDIENCES = ("link", "emails")
MAX_HTML_BYTES = 400_000
MAX_EMAILS = 200
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def clean_slug(slug: str) -> str:
    """A chosen address, checked. Raises SiteError saying what it may be."""
    text = (slug or "").strip().lower()
    if not SLUG.fullmatch(text):
        msg = (
            "An address is 3 to 40 lower-case letters, digits and hyphens, "
            "starting and ending with a letter or digit."
        )
        raise SiteError(msg)
    return text


def clean_emails(emails: Any) -> list[str]:
    if not isinstance(emails, list) or len(emails) > MAX_EMAILS:
        msg = f"Allowed emails are a list of at most {MAX_EMAILS} addresses."
        raise SiteError(msg)
    out: list[str] = []
    for email in emails:
        text = str(email).strip().lower()
        if not _EMAIL.fullmatch(text):
            msg = f"{email!r} is not an email address."
            raise SiteError(msg)
        if text not in out:
            out.append(text)
    return out
