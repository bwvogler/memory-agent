"""The Tables view's sorting, searching, sums and undo rules (app/tableview.py)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app import tableview

TABLE = {
    "name": "presents",
    "kind": "r",
    "key": ["id"],
    "links": [
        {
            "name": "fk",
            "def": "",
            "to": "people",
            "columns": ["person_id"],
            "to_columns": ["id"],
        }
    ],
    "columns": [
        {
            "name": "id",
            "type": "bigint",
            "nullable": False,
            "default": None,
            "identity": True,
            "generated": False,
        },
        {
            "name": "who",
            "type": "text",
            "nullable": False,
            "default": None,
            "identity": False,
            "generated": False,
        },
        {
            "name": "price",
            "type": "numeric(8,2)",
            "nullable": True,
            "default": None,
            "identity": False,
            "generated": False,
        },
        {
            "name": "bought",
            "type": "boolean",
            "nullable": True,
            "default": "false",
            "identity": False,
            "generated": False,
        },
        {
            "name": "person_id",
            "type": "bigint",
            "nullable": True,
            "default": None,
            "identity": False,
            "generated": False,
        },
    ],
}


def _rows():
    data: list[dict[str, Any]] = [
        {"id": 1, "who": "Ben", "price": "12.50", "bought": False, "person_id": 7},
        {"id": 2, "who": "ada", "price": 9, "bought": True, "person_id": None},
        {"id": 3, "who": "Cy", "price": None, "bought": None, "person_id": 7},
        {"id": 4, "who": "Dee", "price": "100.00", "bought": False, "person_id": 8},
    ]
    return [{"row": row, "v": str(100 + row["id"])} for row in data]


def _column(view, index):
    return [row["cells"][index]["text"] for row in view["rows"]]


def test_columns_carry_what_the_view_needs():
    columns = {c["name"]: c for c in tableview.build(TABLE, _rows())["columns"]}

    assert columns["id"]["key"] is True
    assert columns["id"]["editable"] is False  # filled in by the table
    assert columns["who"]["editable"] is True
    assert columns["who"]["required"] is True
    assert columns["bought"]["required"] is False
    assert columns["price"]["kind"] == "number"
    assert columns["bought"]["kind"] == "bool"
    assert columns["person_id"]["links_to"] == "people"


def test_rows_are_cells_in_column_order_with_their_key_and_version():
    view = tableview.build(TABLE, _rows())
    first = view["rows"][0]

    assert first["id"] == "1"
    assert first["v"] == "101"
    assert [c["text"] for c in first["cells"]] == ["1", "Ben", "12.50", "false", "7"]
    assert view["rows"][2]["cells"][2] == {"text": "", "null": True, "cut": False}


def test_numbers_sort_as_numbers_and_empty_cells_go_last_either_way():
    up = tableview.build(TABLE, _rows(), sort="price")
    down = tableview.build(TABLE, _rows(), sort="price", desc=True)

    assert _column(up, 1) == ["ada", "Ben", "Dee", "Cy"]
    assert _column(down, 1) == ["Dee", "Ben", "ada", "Cy"]
    assert down["desc"] is True


def test_text_sorts_without_regard_to_case():
    assert _column(tableview.build(TABLE, _rows(), sort="who"), 1) == [
        "ada",
        "Ben",
        "Cy",
        "Dee",
    ]


def test_a_sort_on_a_column_that_is_not_there_is_ignored():
    view = tableview.build(TABLE, _rows(), sort="nope; DROP TABLE x", desc=True)
    assert view["sort"] is None
    assert view["desc"] is False
    assert _column(view, 0) == ["1", "2", "3", "4"]


def test_a_search_says_how_many_rows_it_hides():
    view = tableview.build(TABLE, _rows(), q="  DEE ")

    assert _column(view, 1) == ["Dee"]
    assert view["total"] == 4
    assert view["shown"] == 1
    assert view["hidden"] == [{"filter": "q", "label": "search:   DEE ", "count": 3}]
    assert sum(h["count"] for h in view["hidden"]) == view["total"] - view["shown"]


def test_no_search_hides_nothing():
    assert tableview.build(TABLE, _rows())["hidden"] == []


def test_number_columns_are_summed_over_what_is_shown_and_keys_are_not():
    view = tableview.build(TABLE, _rows())
    assert view["totals"] == [None, None, "121.50", None, "22"]

    narrowed = tableview.build(TABLE, _rows(), q="ben")
    assert narrowed["totals"][2] == "12.50"


def test_a_long_cell_is_cut_in_the_list_and_whole_on_the_rows_own_page():
    long = "x" * (tableview.CELL_CHARS + 50)
    rows = [
        {
            "row": {
                "id": 1,
                "who": long,
                "price": None,
                "bought": None,
                "person_id": None,
            },
            "v": "1",
        }
    ]

    cell = tableview.build(TABLE, rows)["rows"][0]["cells"][1]
    assert cell["cut"] is True
    assert len(cell["text"]) == tableview.CELL_CHARS

    detail = tableview.row_detail(TABLE, rows[0]["row"], "1")
    assert detail["cells"][1]["text"] == long
    assert detail["id"] == "1"


def test_a_table_without_a_single_key_is_read_only_and_says_why():
    for key in ([], ["id", "who"]):
        view = tableview.build({**TABLE, "key": key}, _rows())
        assert view["readonly"]
        assert view["key"] is None
        assert all(row["id"] is None for row in view["rows"])
        assert not any(c["editable"] for c in view["columns"])


def test_lists_and_json_are_shown_as_json_text():
    assert tableview.text_of(["a", "b"]) == '["a", "b"]'
    assert tableview.text_of({"a": 1}) == '{"a": 1}'
    assert tableview.text_of(None) == ""
    assert tableview.kind_of("text[]") == "list"
    assert tableview.kind_of("timestamp with time zone") == "date"


def test_the_summary_lists_plain_tables_only():
    view = {**TABLE, "rows": 4}
    other = {**TABLE, "name": "v", "kind": "v"}
    assert tableview.summary([view, other]) == [
        {
            "name": "presents",
            "rows": 4,
            "columns": ["id", "who", "price", "bought", "person_id"],
            "readonly": None,
            "links_to": ["people"],
        }
    ]


def _change(id_, kind="run", *, undone=False, snapshot=True):
    return {
        "id": id_,
        "kind": kind,
        "summary": f"change {id_}",
        "sql": "",
        "actor": "a@x",
        "created_at": datetime(2026, 1, id_, tzinfo=UTC),
        "tables": ["presents"],
        "detail": {},
        "snapshot": snapshot,
        "undone_at": datetime(2026, 2, 1, tzinfo=UTC) if undone else None,
        "undone_by": "a@x" if undone else None,
    }


def _undoable(changes):
    return {c["id"]: c["undoable"] for c in tableview.history(changes)}


def test_only_the_newest_standing_change_can_be_undone():
    assert _undoable([_change(1), _change(2), _change(3)]) == {
        3: True,
        2: False,
        1: False,
    }


def test_an_undo_and_the_change_it_undid_cancel_out():
    """After undoing the newest change, the one before it can be undone too."""
    changes = [_change(1), _change(2, undone=True), _change(3, "undo")]
    assert _undoable(changes) == {3: True, 2: False, 1: True}


def test_an_undo_can_be_put_back_only_while_nothing_newer_stands():
    changes = [_change(1), _change(2, undone=True), _change(3, "undo"), _change(4)]
    assert _undoable(changes) == {4: True, 3: False, 2: False, 1: False}


def test_a_row_edit_can_always_be_tried_and_blocks_older_sql():
    changes = [
        _change(1),
        _change(2, "cell", snapshot=False),
        _change(3, "delete", snapshot=False),
    ]
    assert _undoable(changes) == {3: True, 2: True, 1: False}


def test_a_change_whose_copies_are_gone_says_so():
    listed = tableview.history([_change(1, snapshot=False)])
    assert listed[0]["undoable"] is False
    assert "Too old" in listed[0]["why_not"]


def test_history_is_newest_first_whatever_order_it_arrives_in():
    assert [
        c["id"] for c in tableview.history([_change(1), _change(3), _change(2)])
    ] == [3, 2, 1]
