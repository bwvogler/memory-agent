"""The table checks, one test per code (app/tablecheck.py).

Each test fails if its check is removed, and the last one fails if a code is
added without being explained where the agent reads about it.
"""

from __future__ import annotations

from pathlib import Path

from app import tablecheck

CHECKS_MD = Path(__file__).parent.parent / "skills/kb-curator/references/checks.md"


def _table(name="things", *, key=("id",), columns=None, links=(), rows=3):
    columns = columns or [("id", "bigint", True), ("name", "text", False)]
    return {
        "name": name,
        "kind": "r",
        "key": list(key),
        "rows": rows,
        "links": list(links),
        "columns": [
            {"name": n, "type": t, "identity": identity} for n, t, identity in columns
        ],
    }


def _facts(rows=3, columns=None, **over):
    return {
        "rows": rows,
        "columns": columns or {},
        "duplicates": 0,
        "orphans": {},
        **over,
    }


def _full(table, rows=3):
    """Per-column counts saying every column is filled with ordinary text."""
    return {
        c["name"]: {"filled": rows, "blank": 0, "numeric": 0, "dates": 0}
        for c in table["columns"]
    }


def _codes(found):
    return [f["code"] for f in found]


def test_a_healthy_table_has_no_findings():
    table = _table()
    assert tablecheck.check([table], {"things": _facts(columns=_full(table))}) == []


def test_a_table_without_a_single_key_is_found():
    for key in ((), ("a", "b")):
        table = _table(key=key)
        found = tablecheck.check([table], {"things": _facts(columns=_full(table))})
        assert _codes(found) == ["table-no-key"]
        assert found[0]["subject"] == "things"


def test_a_link_to_a_missing_row_or_table_is_found_and_a_live_one_is_not():
    table = _table()
    links = [
        {"path": "wiki/a.md", "table": "things", "row": "1", "state": "ok"},
        {"path": "wiki/a.md", "table": "things", "row": "9", "state": "no-row"},
        {"path": "wiki/b.md", "table": "gone", "row": None, "state": "no-table"},
        {"path": "wiki/c.md", "table": "things", "row": "1", "state": "no-key"},
    ]
    found = tablecheck.check([table], {"things": _facts(columns=_full(table))}, links)

    assert _codes(found) == ["table-dead-link"] * 3
    assert found[0]["subject"] == "wiki/a.md -> /tables/things/9"
    assert found[1]["subject"] == "wiki/b.md -> /tables/gone"
    assert all(f["severity"] == tablecheck.PROBLEM for f in found)


def test_a_column_no_row_fills_is_found_and_blank_text_counts_as_empty():
    table = _table()
    columns = _full(table)
    columns["name"] = {"filled": 3, "blank": 3, "numeric": 0, "dates": 0}
    found = tablecheck.check([table], {"things": _facts(columns=columns)})

    assert _codes(found) == ["table-empty-column"]
    assert found[0]["subject"] == "things.name"


def test_an_empty_table_is_not_also_reported_column_by_column():
    table = _table(rows=0)
    found = tablecheck.check([table], {"things": _facts(rows=0)})
    assert _codes(found) == ["table-empty"]


def test_text_that_is_all_numbers_or_all_dates_is_found():
    table = _table(
        columns=[
            ("id", "bigint", True),
            ("price", "text", False),
            ("day", "text", False),
        ]
    )
    columns = _full(table)
    columns["price"]["numeric"] = 3
    columns["day"]["dates"] = 3
    found = tablecheck.check([table], {"things": _facts(columns=columns)})

    assert _codes(found) == ["table-text-numbers"] * 2
    assert [f["subject"] for f in found] == ["things.price", "things.day"]


def test_text_with_one_stray_word_or_too_few_values_is_left_alone():
    table = _table(columns=[("id", "bigint", True), ("price", "text", False)])
    mixed = _full(table)
    mixed["price"]["numeric"] = 2
    assert tablecheck.check([table], {"things": _facts(columns=mixed)}) == []

    few = _full(table, rows=2)
    few["price"]["numeric"] = 2
    assert tablecheck.check([table], {"things": _facts(rows=2, columns=few)}) == []


def test_a_number_column_of_numbers_is_not_text_numbers():
    table = _table(columns=[("id", "bigint", True), ("price", "numeric(8,2)", False)])
    columns = _full(table)
    columns["price"]["numeric"] = 3
    assert tablecheck.check([table], {"things": _facts(columns=columns)}) == []


def test_an_undeclared_pointer_at_another_table_is_a_candidate():
    things = _table()
    loans = _table(
        "loans",
        columns=[
            ("id", "bigint", True),
            ("thing_id", "bigint", False),
            ("who", "text", False),
        ],
    )
    assert tablecheck.reference_candidates([things, loans]) == [
        {"table": "loans", "column": "thing_id", "target": "things", "target_key": "id"}
    ]


def test_a_declared_link_or_a_text_column_is_not_a_candidate():
    things = _table()
    declared = _table(
        "loans",
        columns=[("id", "bigint", True), ("thing_id", "bigint", False)],
        links=[{"name": "fk", "def": "", "to": "things", "columns": ["thing_id"]}],
    )
    texty = _table(
        "notes", columns=[("id", "bigint", True), ("thing_id", "text", False)]
    )
    assert tablecheck.reference_candidates([things, declared, texty]) == []


def test_values_that_match_no_row_are_found():
    loans = _table(
        "loans", columns=[("id", "bigint", True), ("thing_id", "bigint", False)]
    )
    facts = _facts(
        columns=_full(loans), orphans={"thing_id": {"target": "things", "count": 2}}
    )
    found = tablecheck.check([loans], {"loans": facts})

    assert _codes(found) == ["table-orphan-reference"]
    assert "2 row(s)" in found[0]["detail"]

    facts["orphans"]["thing_id"]["count"] = 0
    assert tablecheck.check([loans], {"loans": facts}) == []


def test_duplicate_rows_are_found():
    table = _table()
    found = tablecheck.check(
        [table], {"things": _facts(columns=_full(table), duplicates=1)}
    )
    assert _codes(found) == ["table-duplicate-rows"]


def test_an_empty_table_is_found_unless_a_page_or_site_uses_it():
    table = _table(rows=0)
    facts = {"things": _facts(rows=0)}

    assert _codes(tablecheck.check([table], facts)) == ["table-empty"]
    linked = [{"path": "wiki/a.md", "table": "things", "row": None, "state": "ok"}]
    assert tablecheck.check([table], facts, linked) == []
    assert tablecheck.check([table], facts, used=["things"]) == []


def test_a_very_large_table_is_found():
    table = _table(rows=tablecheck.LARGE_ROWS + 1)
    facts = _facts(
        rows=tablecheck.LARGE_ROWS + 1, columns=_full(table, tablecheck.LARGE_ROWS + 1)
    )
    assert _codes(tablecheck.check([table], {"things": facts})) == ["table-large"]


def test_links_are_read_out_of_page_text_once_each():
    text = (
        "See [the ladder](/tables/things/12), [again](/tables/things/12), "
        "[all](/tables/things) and https://example.org/tables/loans/a-b_c. "
        "Not /tables/Bad or /tablesx/things."
    )
    assert tablecheck.links_in("wiki/a.md", text) == [
        {"path": "wiki/a.md", "table": "things", "row": "12"},
        {"path": "wiki/a.md", "table": "things", "row": None},
        {"path": "wiki/a.md", "table": "loans", "row": "a-b_c"},
    ]


def test_a_finding_has_a_stable_title_to_file_it_under():
    table = _table(key=())
    first = tablecheck.check([table], {"things": _facts(columns=_full(table))})
    again = tablecheck.check([table], {"things": _facts(columns=_full(table))})

    assert first[0]["title"] == again[0]["title"] == "[table-no-key] things"
    assert first[0]["title"] in tablecheck.render(first)


def test_a_page_lists_every_check_and_says_none():
    table = _table(key=())
    found = tablecheck.check([table], {"things": _facts(columns=_full(table))})
    listed = tablecheck.by_code(found)

    assert [c["code"] for c in listed] == list(tablecheck.CODES)
    assert [len(c["findings"]) for c in listed] == [1, 0, 0, 0, 0, 0, 0, 0]


def test_every_code_a_check_can_emit_is_one_of_the_listed_codes():
    """`by_code` only shows listed codes, so an unlisted one would vanish."""
    table = _table(
        "loans",
        key=(),
        rows=tablecheck.LARGE_ROWS + 1,
        columns=[
            ("thing_id", "bigint", False),
            ("price", "text", False),
            ("x", "text", False),
        ],
    )
    n = tablecheck.LARGE_ROWS + 1
    columns = _full(table, n)
    columns["price"]["numeric"] = n
    columns["x"]["filled"] = 0
    facts = _facts(
        rows=n,
        columns=columns,
        duplicates=1,
        orphans={"thing_id": {"target": "things", "count": 1}},
    )
    links = [{"path": "p.md", "table": "gone", "row": None, "state": "no-table"}]
    empty = _table("empty", rows=0)
    found = tablecheck.check(
        [table, empty], {"loans": facts, "empty": _facts(rows=0)}, links
    )

    assert set(_codes(found)) == set(tablecheck.CODES)


def test_every_code_is_explained_where_the_agent_reads_about_it():
    text = CHECKS_MD.read_text(encoding="utf-8")
    missing = [code for code in tablecheck.CODES if f"## {code}\n" not in text]
    assert not missing, f"not documented in {CHECKS_MD.name}: {missing}"
