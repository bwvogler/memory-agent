"""Checks over household tables: pure, each with a code and a test.

A rule a prompt states gets ignored (docs/decisions/0007), and a skill here
cannot ship a script, so "lint the tables" is code. `check` turns facts the
database and the wiki already hold into findings; `app/tables.py` gathers the
facts and decides when to say them - in a tool's result as it happens, to the
lint skill through `mcp__tables__check`, and on a table's own page, where
every check is listed and one that found nothing says so.

Every code here is explained in `skills/kb-curator/references/checks.md`; a
test fails if one is not.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# A problem is wrong now; a warning will go wrong; a note is worth a look.
PROBLEM, WARNING, NOTE = "problem", "warning", "note"

# Every code, with the one line a table's page shows beside its result.
CODES: dict[str, str] = {
    "table-no-key": "Rows can be edited and linked to",
    "table-dead-link": "Wiki links to this table and its rows still lead somewhere",
    "table-empty-column": "Every column holds something",
    "table-text-numbers": "Numbers and dates are stored as numbers and dates",
    "table-orphan-reference": "Rows that point at another table point at a row",
    "table-duplicate-rows": "No two rows are the same",
    "table-empty": "The table is in use",
    "table-large": "The table is small enough to copy before each change",
}

# Copies of every table are taken before each change, so size is a cost.
LARGE_ROWS = 20_000
# A column is called numbers-as-text only with this many values to judge by.
MIN_VALUES = 3

_TEXT_TYPES = ("text", "character varying", "character")
_INTEGER_TYPES = ("integer", "bigint", "smallint")

# `/tables/<name>` or `/tables/<name>/<row>`, as a markdown link, a bare
# address or a full URL. The row stops at whatever ends a link, and does not
# end in a full stop: that is the sentence's, far more often than the key's.
_LINK = re.compile(
    r"/tables/([a-z][a-z0-9_]{0,39})(?![a-zA-Z0-9_])"
    r"(?:/([A-Za-z0-9_.~%-]{0,199}[A-Za-z0-9_~%-]))?"
)


def links_in(path: str, text: str) -> list[dict[str, Any]]:
    """Every table or row address a page's text holds, once each."""
    seen: set[tuple[str, str | None]] = set()
    found: list[dict[str, Any]] = []
    for match in _LINK.finditer(text or ""):
        table, row = match.group(1), match.group(2)
        if (table, row) in seen:
            continue
        seen.add((table, row))
        found.append({"path": path, "table": table, "row": row})
    return found


def _is_text(column: Mapping[str, Any]) -> bool:
    return str(column.get("type", "")).startswith(_TEXT_TYPES)


def key_of(table: Mapping[str, Any]) -> str | None:
    key = table.get("key") or []
    return key[0] if len(key) == 1 else None


def reference_candidates(tables: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Columns named like a pointer at another table that are not declared one.

    `thing_id` with no link, where a table `thing` or `things` has a single
    key: the caller counts the values that match no row there.
    """
    tables = list(tables)
    keyed = {t["name"]: key_of(t) for t in tables if key_of(t)}
    found: list[dict[str, str]] = []
    for table in tables:
        linked = {c for link in table.get("links") or [] for c in link["columns"]}
        for column in table["columns"]:
            name = column["name"]
            if not name.endswith("_id") or name in linked:
                continue
            if not str(column.get("type", "")).startswith(_INTEGER_TYPES):
                continue
            stem = name[: -len("_id")]
            for target in (stem, f"{stem}s", f"{stem}es"):
                if target in keyed and target != table["name"]:
                    found.append(
                        {
                            "table": table["name"],
                            "column": name,
                            "target": target,
                            "target_key": str(keyed[target]),
                        }
                    )
                    break
    return found


def _finding(
    code: str, severity: str, subject: str, detail: str, fix: str
) -> dict[str, str]:
    return {
        "code": code,
        "severity": severity,
        "subject": subject,
        "detail": detail,
        "fix": fix,
        # Stable, so a weekly lint pass finds last week's task and does not
        # file it again.
        "title": f"[{code}] {subject}",
    }


def _column_findings(
    table: Mapping[str, Any], facts: Mapping[str, Any]
) -> list[dict[str, str]]:
    name, rows = table["name"], int(facts.get("rows") or 0)
    found: list[dict[str, str]] = []
    if not rows:
        return found
    for column in table["columns"]:
        seen = (facts.get("columns") or {}).get(column["name"]) or {}
        filled = int(seen.get("filled") or 0) - int(seen.get("blank") or 0)
        subject = f"{name}.{column['name']}"
        if filled <= 0 and not column.get("identity"):
            found.append(
                _finding(
                    "table-empty-column",
                    NOTE,
                    subject,
                    f"No row of `{name}` has a value in `{column['name']}`.",
                    "Fill it in, or ask whether the column is still wanted "
                    "before dropping it.",
                )
            )
            continue
        if not _is_text(column) or filled < MIN_VALUES:
            continue
        for kind, label in (("numeric", "a number"), ("dates", "a date")):
            if int(seen.get(kind) or 0) == filled:
                found.append(
                    _finding(
                        "table-text-numbers",
                        NOTE,
                        subject,
                        f"`{column['name']}` is text, and every value in it "
                        f"is {label}.",
                        "Change the column's type with ALTER TABLE ... ALTER "
                        "COLUMN ... TYPE ... USING, so it sorts and adds up.",
                    )
                )
                break
    return found


def _link_findings(links: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for link in links:
        state = link.get("state")
        if state in (None, "ok"):
            continue
        address = f"/tables/{link['table']}" + (
            f"/{link['row']}" if link.get("row") else ""
        )
        why = {
            "no-table": f"there is no table `{link['table']}`",
            "no-row": f"`{link['table']}` has no row {link.get('row')}",
            "no-key": f"`{link['table']}` has no single key, so no row addresses",
        }.get(str(state), "it does not resolve")
        found.append(
            _finding(
                "table-dead-link",
                PROBLEM,
                f"{link['path']} -> {address}",
                f"`{link['path']}` links to {address}, and {why}.",
                "Edit the page: point the link at the row or table that "
                "replaced it, or take the link out.",
            )
        )
    return found


def check(
    tables: Iterable[Mapping[str, Any]],
    profile: Mapping[str, Mapping[str, Any]],
    links: Iterable[Mapping[str, Any]] = (),
    *,
    used: Iterable[str] = (),
) -> list[dict[str, str]]:
    """Findings for `tables`.

    `profile` is `tablestore.profile()`: per table, row and per-column counts,
    duplicates and unmatched references. `links` are the wiki's row and table
    addresses, each with a `state`. `used` names tables a site reads or
    writes.
    """
    links = list(links)
    in_use = {str(link["table"]) for link in links} | set(used)
    found: list[dict[str, str]] = []
    for table in tables:
        if table.get("kind", "r") != "r":
            continue
        name = table["name"]
        facts = profile.get(name) or {}
        rows = int(facts.get("rows") or table.get("rows") or 0)
        if key_of(table) is None:
            found.append(
                _finding(
                    "table-no-key",
                    WARNING,
                    name,
                    f"`{name}` has no single-column primary key, so its rows "
                    "cannot be edited by hand or linked to.",
                    "Add one: ALTER TABLE ... ADD COLUMN id bigint GENERATED "
                    "ALWAYS AS IDENTITY PRIMARY KEY.",
                )
            )
        found.extend(_column_findings(table, facts))
        for column, orphan in sorted((facts.get("orphans") or {}).items()):
            if int(orphan.get("count") or 0):
                found.append(
                    _finding(
                        "table-orphan-reference",
                        PROBLEM,
                        f"{name}.{column}",
                        f"{orphan['count']} row(s) of `{name}` have a "
                        f"`{column}` that matches no row of "
                        f"`{orphan['target']}`.",
                        "Correct or clear those values, then declare the "
                        "link (ALTER TABLE ... ADD FOREIGN KEY) so it cannot "
                        "happen again.",
                    )
                )
        if int(facts.get("duplicates") or 0):
            found.append(
                _finding(
                    "table-duplicate-rows",
                    NOTE,
                    name,
                    f"{facts['duplicates']} row(s) of `{name}` repeat another "
                    "row exactly, apart from the key.",
                    "Ask which to keep before deleting any.",
                )
            )
        if not rows and name not in in_use:
            found.append(
                _finding(
                    "table-empty",
                    NOTE,
                    name,
                    f"`{name}` has no rows, and no page or site uses it.",
                    "Ask whether it is still wanted before dropping it.",
                )
            )
        if rows > LARGE_ROWS:
            found.append(
                _finding(
                    "table-large",
                    WARNING,
                    name,
                    f"`{name}` has {rows} rows. Every table is copied before "
                    "each change so it can be undone, and that gets slow.",
                    "Move rows nobody needs to hand into an archive page, or "
                    "say so and leave it.",
                )
            )
    found.extend(_link_findings(links))
    return found


def by_code(findings: Iterable[Mapping[str, str]]) -> list[dict[str, Any]]:
    """Every table check with what it found, for a page: none is said."""
    findings = list(findings)
    return [
        {
            "code": code,
            "label": label,
            "findings": [f for f in findings if f["code"] == code],
        }
        for code, label in CODES.items()
    ]


def render(findings: Iterable[Mapping[str, str]]) -> str:
    """Findings as text for a tool result."""
    # The title leads, whole and unchanged: it is what a task is filed under,
    # and what the next pass looks for before filing the same one again.
    lines = [
        f"- {f['title']} ({f['severity']}): {f['detail']} Fix: {f['fix']}"
        for f in findings
    ]
    return "\n".join(lines)
