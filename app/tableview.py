"""The Tables view's filtering, sorting and sums, pure (docs/decisions/0032).

`static/tables.js` paints what `build` returns, the way `tasks.js` paints
`taskview`'s. The arithmetic is here so pytest sees it, and nothing from the
query string reaches SQL: the rows arrive whole and are narrowed in Python.

Two rules carried over from the Tasks view. A search says how many rows it
hides, beside the way to clear it. And a row is a list of cells in column
order, never an object keyed by column name, so no name chosen by an agent is
ever a property lookup in the page.
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# The most characters of one cell sent to the list; the row's own page sends
# all of it.
CELL_CHARS = 120

_NUMBER_TYPES = (
    "integer",
    "bigint",
    "smallint",
    "numeric",
    "real",
    "double precision",
    "money",
)
_DATE_TYPES = ("date", "timestamp", "time")


def kind_of(type_name: str) -> str:
    """How a column is drawn and sorted: number, date, bool, list, json, text."""
    name = str(type_name)
    if name.endswith("[]"):
        return "list"
    if name.startswith(_NUMBER_TYPES):
        return "number"
    if name.startswith(_DATE_TYPES):
        return "date"
    if name == "boolean":
        return "bool"
    if name in ("json", "jsonb"):
        return "json"
    return "text"


def text_of(value: Any) -> str:
    """A cell's value as the text a person reads and an edit box holds."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).replace(",", ""))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _sort_key(value: Any, kind: str) -> tuple[int, Any]:
    """Empty cells last whichever way the column is sorted."""
    if value is None or value == "":
        return (1, 0)
    if kind == "number":
        number = _number(value)
        return (0, number) if number is not None else (1, 0)
    if kind == "bool":
        return (0, bool(value))
    return (0, text_of(value).casefold())


def columns_of(table: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The table's columns as the view needs them."""
    key = table.get("key") or []
    single = key[0] if len(key) == 1 else None
    links = {
        link["columns"][0]: link["to"]
        for link in table.get("links") or []
        if len(link["columns"]) == 1
    }
    return [
        {
            "name": c["name"],
            "type": c["type"],
            "kind": kind_of(c["type"]),
            "key": c["name"] == single,
            # Filled in by the table, so not something a person types.
            "editable": bool(single)
            and not c.get("identity")
            and not c.get("generated"),
            "required": not c.get("nullable", True) and c.get("default") is None,
            "links_to": links.get(c["name"]),
        }
        for c in table["columns"]
    ]


def readonly_reason(table: Mapping[str, Any]) -> str | None:
    """Why this table's rows cannot be edited or linked to, or None."""
    key = table.get("key") or []
    if len(key) == 1:
        return None
    if not key:
        return (
            "This table has no key column, so its rows cannot be edited or "
            "linked to here. Ask for an id column to be added."
        )
    return (
        "This table's key is several columns, so its rows cannot be edited "
        "or linked to here."
    )


def _clip(text: str) -> tuple[str, bool]:
    if len(text) <= CELL_CHARS:
        return text, False
    return text[:CELL_CHARS], True


def build(
    table: Mapping[str, Any],
    rows: Iterable[Mapping[str, Any]],
    *,
    sort: str | None = None,
    desc: bool = False,
    q: str = "",
    truncated: bool = False,
) -> dict[str, Any]:
    """Everything the Tables view draws for one table.

    `rows` are `tablestore.read_table`'s: each `{"row": {...}, "v": "..."}`.
    """
    columns = columns_of(table)
    names = [c["name"] for c in columns]
    kinds = {c["name"]: c["kind"] for c in columns}
    key = next((c["name"] for c in columns if c["key"]), None)
    rows = list(rows)
    total = len(rows)

    needle = " ".join(q.split()).casefold()
    if needle:
        rows = [
            r
            for r in rows
            if needle in " ".join(text_of(r["row"].get(n)) for n in names).casefold()
        ]
    hidden = []
    if needle and total - len(rows):
        hidden.append(
            {"filter": "q", "label": f"search: {q}", "count": total - len(rows)}
        )

    if sort not in kinds:
        sort = None
    if sort:
        rows.sort(key=lambda r: _sort_key(r["row"].get(sort), kinds[sort]))
        if desc:
            # Reversed by hand so that empty cells stay last.
            filled = [
                r for r in rows if _sort_key(r["row"].get(sort), kinds[sort])[0] == 0
            ]
            empty = [
                r for r in rows if _sort_key(r["row"].get(sort), kinds[sort])[0] == 1
            ]
            rows = filled[::-1] + empty

    totals: list[str | None] = []
    for column in columns:
        numbers = [_number(r["row"].get(column["name"])) for r in rows]
        numbers = [n for n in numbers if n is not None]
        summed = column["kind"] == "number" and not column["key"] and numbers
        totals.append(str(sum(numbers, Decimal(0))) if summed else None)

    out_rows = []
    for r in rows:
        cells = []
        for name in names:
            value = r["row"].get(name)
            text, cut = _clip(text_of(value))
            cells.append({"text": text, "null": value is None, "cut": cut})
        out_rows.append(
            {
                "id": None if key is None else text_of(r["row"].get(key)),
                "v": r["v"],
                "cells": cells,
            }
        )
    return {
        "name": table["name"],
        "columns": columns,
        "key": key,
        "readonly": readonly_reason(table),
        "rows": out_rows,
        "total": total,
        "shown": len(out_rows),
        "hidden": hidden,
        "totals": totals,
        "sort": sort,
        "desc": bool(desc and sort),
        "q": q,
        # More rows exist than were loaded: sums and searches cover only these.
        "truncated": truncated,
    }


def row_detail(
    table: Mapping[str, Any], row: Mapping[str, Any], version: str
) -> dict[str, Any]:
    """One row in full, for its own address."""
    columns = columns_of(table)
    key = next((c["name"] for c in columns if c["key"]), None)
    return {
        "name": table["name"],
        "columns": columns,
        "key": key,
        "readonly": readonly_reason(table),
        "id": None if key is None else text_of(row.get(key)),
        "v": version,
        "cells": [
            {"text": text_of(row.get(c["name"])), "null": row.get(c["name"]) is None}
            for c in columns
        ],
    }


def summary(tables: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The list of tables: name, size, and whether rows can be edited."""
    return [
        {
            "name": t["name"],
            "rows": t.get("rows"),
            "columns": [c["name"] for c in t["columns"]],
            "readonly": readonly_reason(t),
            "links_to": sorted({link["to"] for link in t.get("links") or []}),
        }
        for t in tables
        if t.get("kind", "r") == "r"
    ]


def history(changes: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Recent changes, newest first, each saying whether it can be undone.

    The same rule `tablestore.undo` enforces, worked out here so the view
    offers a button only where it would work, and says why elsewhere:

    - a row changed by hand can always be tried (the row itself is checked);
    - SQL the agent ran needs its copies, and nothing later still standing -
      an undo and the change it undid cancel out and do not count;
    - an undo can be put back only while it is the newest thing that stands.
    """
    rows = sorted(changes, key=lambda c: c["id"], reverse=True)
    out: list[dict[str, Any]] = []
    later_any = False  # some newer change still stands
    later_real = False  # some newer change that is not an undo still stands
    for change in rows:
        kind = change["kind"]
        undone = change.get("undone_at") is not None
        why: str | None = None
        if undone:
            why = "Already undone."
        elif kind in ("run", "undo"):
            if not change.get("snapshot"):
                why = "Too old to undo: the copies it needs are no longer kept."
            elif kind == "run" and later_real:
                why = "Undo the later changes first, newest first."
            elif kind == "undo" and later_any:
                why = "Something has changed since, so this cannot be put back."
        detail = change.get("detail") or {}
        out.append(
            {
                "id": change["id"],
                "kind": kind,
                "summary": change.get("summary") or "",
                "sql": change.get("sql") or "",
                "actor": change.get("actor") or "",
                "at": change.get("created_at"),
                "tables": list(change.get("tables") or []),
                "diff": detail.get("diff"),
                "undone": undone,
                "undone_by": change.get("undone_by"),
                "undoable": why is None,
                "why_not": why,
            }
        )
        if not undone:
            later_any = True
            if kind != "undo":
                later_real = True
    return out
