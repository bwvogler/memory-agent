"""The Tasks tab: what a filter keeps, in what order, and what it says it hid.

ADR 0018 forbids a view that drops entries. The Tasks tab filters anyway, and
the condition it does so under is the thing these tests pin: every active
filter reports how many tasks it hides, and the counts add up to exactly what
is missing from the list. See the amendment in docs/decisions/0024.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app import kb, main, taskview
from app.auth import current_identity
from app.taskview import Filters


def task(
    task_id,
    *,
    status="open",
    priority=2,
    labels=(),
    filed_by="brian",
    created="2026-01-01T00:00:00+00:00",
    updated=None,
    blockers=0,
    title=None,
    description="",
):
    return {
        "id": task_id,
        "title": title or f"title of {task_id}",
        "description": description,
        "status": status,
        "priority": priority,
        "issue_type": "task",
        "labels": list(labels),
        "filed_by": filed_by,
        "close_reason": None,
        "created_at": created,
        "updated_at": updated or created,
        "closed_at": None,
        "dependency_count": blockers,
    }


LEDGER = [
    task("kb-a", priority=1, created="2026-01-03T00:00:00+00:00"),
    task("kb-b", priority=1, created="2026-01-01T00:00:00+00:00"),
    task("kb-c", status="in_progress", priority=0, filed_by="laura"),
    task("kb-d", priority=3, blockers=1, labels=["image"]),
    task("kb-e", status="deferred", labels=["signal", "reverted"]),
    task("kb-f", status="deferred", labels=["image"]),
    task("kb-g", status="closed", labels=["image"]),
    task("kb-h", status="closed", labels=["signal"]),
    task("kb-i", labels=["signal"], description="a revert of the soup page"),
]


def ids(result):
    return [t["id"] for t in result["tasks"]]


def hidden(result):
    return {h["filter"]: h["count"] for h in result["hidden"]}


def accounted_for(result):
    return result["shown"] + sum(h["count"] for h in result["hidden"])


# --- the landing view --------------------------------------------------------


def test_the_default_view_is_open_work_by_priority_then_age():
    result = taskview.build(LEDGER, Filters())

    # In progress and open; P0 first; of the two P1s the older one first.
    assert ids(result) == ["kb-c", "kb-b", "kb-a", "kb-d"]


def test_the_default_view_says_what_it_hides_and_the_counts_add_up():
    result = taskview.build(LEDGER, Filters())

    # Deferred or signal-labelled: e, f, h, i. Of what is left, closed: g.
    assert hidden(result) == {"quiet": 4, "status": 1}
    assert result["total"] == len(LEDGER)
    assert accounted_for(result) == result["total"]


def test_turning_the_toggle_off_shows_deferred_and_signal_work():
    result = taskview.build(LEDGER, Filters(quiet=False))

    assert set(ids(result)) == {"kb-a", "kb-b", "kb-c", "kb-d", "kb-e", "kb-f", "kb-i"}
    # Two closed tasks, and no toggle entry at all: it is off.
    assert hidden(result) == {"status": 2}


def test_everything_with_nothing_hidden_hides_nothing():
    result = taskview.build(LEDGER, Filters(quiet=False, status="all"))

    assert result["shown"] == len(LEDGER)
    assert result["hidden"] == []


def test_a_filter_that_hides_nothing_is_still_reported_because_it_is_on():
    result = taskview.build(LEDGER, Filters(status="closed", priority=2))

    # g is closed and P2; the priority filter hides nothing but is on.
    assert hidden(result)["priority"] == 0
    assert ids(result) == ["kb-g"]


@pytest.mark.parametrize(
    "filters",
    [
        Filters(),
        Filters(quiet=False),
        Filters(status="ready"),
        Filters(status="closed", label="image"),
        Filters(quiet=False, status="deferred", filed_by="brian", q="soup"),
        Filters(priority=1, q="kb-"),
        Filters(status="all", label="nothing-has-this"),
    ],
)
def test_every_hidden_task_is_counted_exactly_once(filters):
    result = taskview.build(LEDGER, filters)

    assert accounted_for(result) == len(LEDGER)
    assert [h["filter"] for h in result["hidden"]] == [
        name for name in taskview.FILTER_ORDER if name in hidden(result)
    ]


# --- each filter -------------------------------------------------------------


def test_ready_is_open_with_no_open_blocker():
    result = taskview.build(LEDGER, Filters(status="ready", quiet=False))

    # Not in_progress (c), not blocked (d), not deferred (e, f).
    assert set(ids(result)) == {"kb-a", "kb-b", "kb-i"}
    assert all(t["ready"] for t in result["tasks"])


def test_the_status_choices_select_one_status():
    closed = taskview.build(LEDGER, Filters(status="closed", quiet=False))
    deferred = taskview.build(LEDGER, Filters(status="deferred", quiet=False))

    assert set(ids(closed)) == {"kb-g", "kb-h"}
    assert set(ids(deferred)) == {"kb-e", "kb-f"}


def test_deferred_with_the_toggle_on_shows_nothing_and_says_why():
    """Asking for deferred work while it is hidden is not an empty ledger."""
    result = taskview.build(LEDGER, Filters(status="deferred"))

    assert result["shown"] == 0
    assert hidden(result)["quiet"] == 4


def test_label_priority_and_filer_narrow():
    assert ids(taskview.build(LEDGER, Filters(label="image"))) == ["kb-d"]
    assert ids(taskview.build(LEDGER, Filters(priority=0))) == ["kb-c"]
    assert ids(taskview.build(LEDGER, Filters(filed_by="laura"))) == ["kb-c"]


def test_text_search_reads_title_description_and_id_ignoring_case():
    by_description = taskview.build(LEDGER, Filters(quiet=False, q="SOUP"))
    by_id = taskview.build(LEDGER, Filters(q="kb-d"))
    by_title = taskview.build(LEDGER, Filters(q="Title Of kb-a"))

    assert ids(by_description) == ["kb-i"]
    assert ids(by_id) == ["kb-d"]
    assert ids(by_title) == ["kb-a"]


def test_newest_and_recently_updated_sort_descending():
    tasks = [
        task(
            "x",
            created="2026-01-01T00:00:00+00:00",
            updated="2026-03-01T00:00:00+00:00",
        ),
        task("y", created="2026-02-01T00:00:00+00:00"),
    ]
    assert ids(taskview.build(tasks, Filters(sort="newest"))) == ["y", "x"]
    assert ids(taskview.build(tasks, Filters(sort="updated"))) == ["x", "y"]


def test_a_list_row_carries_no_description_and_counts_its_blockers():
    (row,) = taskview.build(LEDGER, Filters(q="kb-d"))["tasks"]

    assert "description" not in row
    assert row["open_blockers"] == 1
    assert row["ready"] is False


# --- facets and normalising --------------------------------------------------


def test_facets_count_every_task_not_just_the_shown_ones():
    facets = taskview.build(LEDGER, Filters(label="image"))["facets"]

    assert dict(facets["labels"])["signal"] == 3
    assert facets["status"]["closed"] == 2
    assert facets["quiet"] == 4
    assert facets["ready"] == 3
    assert dict(facets["filed_by"]) == {"brian": 8, "laura": 1}


def test_labels_are_pairs_so_a_label_named_like_an_object_key_is_just_a_label():
    tasks = [task("kb-z", labels=["__proto__", "constructor"])]

    labels = taskview.build(tasks, Filters())["facets"]["labels"]

    assert [list(pair) for pair in labels] == [["__proto__", 1], ["constructor", 1]]


def test_unknown_values_fall_back_to_the_landing_view():
    f = taskview.normalise(status="nonsense", sort="sideways", priority="9")

    assert f == Filters()


def test_the_toggle_and_the_rest_read_from_a_query_string():
    assert taskview.normalise(quiet="0").quiet is False
    assert taskview.normalise(quiet="false").quiet is False
    assert taskview.normalise(quiet="1").quiet is True
    assert taskview.normalise(priority="0").priority == 0
    assert taskview.normalise(label="  ").label is None
    assert len(taskview.normalise(q="x" * 5000).q) == taskview.MAX_QUERY_CHARS


# --- the routes --------------------------------------------------------------


def test_the_tasks_routes_and_page_require_auth():
    for path in ("/api/tasks", "/api/tasks/{task_id}", "/tasks", "/tasks/{task_id}"):
        route = next(
            r for r in main.app.routes if isinstance(r, APIRoute) and r.path == path
        )
        assert current_identity in [d.call for d in route.dependant.dependencies]


def test_the_list_route_reads_every_task_and_reports_the_import(monkeypatch):
    seen = {}

    async def list_beads(**kwargs):
        seen.update(kwargs)
        return LEDGER

    monkeypatch.setattr(kb, "list_beads", list_beads)
    result = asyncio.run(main.tasks_list(quiet="0", status="all"))

    assert seen == {"include_closed": True}
    assert result["shown"] == len(LEDGER)
    assert "import" in result["ledger"]


def test_an_unreachable_ledger_is_an_error_not_an_empty_list(monkeypatch):
    async def list_beads(**_kwargs):
        return None

    monkeypatch.setattr(kb, "list_beads", list_beads)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.tasks_list())

    assert caught.value.status_code == 503


def _detail(monkeypatch, *, get_task, summaries=None):
    monkeypatch.setattr(kb, "get_task", get_task)

    async def task_summaries(task_ids):
        return {i: v for i, v in (summaries or {}).items() if i in task_ids}

    monkeypatch.setattr(kb, "task_summaries", task_summaries)


def test_the_detail_route_links_both_directions_by_title(monkeypatch):
    async def get_task(task_id):
        row = task(task_id, blockers=1, description="in full")
        row["notes"] = [{"body": "first", "author": "brian", "at": "t1"}]
        row["blocked_by"] = [
            {"id": "kb-a", "status": "open"},
            {"id": "img-x", "status": None},
        ]
        row["blocks"] = ["kb-b"]
        return row

    _detail(
        monkeypatch,
        get_task=get_task,
        summaries={
            "kb-a": {"title": "A", "status": "open"},
            "kb-b": {"title": "B", "status": "closed"},
        },
    )
    result = asyncio.run(main.task_detail("kb-d"))["task"]

    assert result["description"] == "in full"
    assert result["notes"][0]["body"] == "first"
    assert result["open_blockers"] == 1
    assert result["blocked_by"] == [
        {"id": "kb-a", "title": "A", "status": "open"},
        # An edge to an id the table does not hold is shown, untitled.
        {"id": "img-x", "title": None, "status": None},
    ]
    assert result["blocks"] == [{"id": "kb-b", "title": "B", "status": "closed"}]


def test_an_unknown_or_absurd_task_id_is_not_found(monkeypatch):
    async def get_task(_task_id):
        return None

    _detail(monkeypatch, get_task=get_task)
    for task_id in ("kb-nope", "x" * 500):
        with pytest.raises(HTTPException) as caught:
            asyncio.run(main.task_detail(task_id))
        assert caught.value.status_code == 404


def test_a_ledger_fault_on_one_task_is_an_error_not_a_missing_task(monkeypatch):
    async def get_task(_task_id):
        raise ConnectionError

    _detail(monkeypatch, get_task=get_task)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.task_detail("kb-a"))

    assert caught.value.status_code == 503


# --- the page it replaced ----------------------------------------------------

OLD_BACKLOG = (
    "# Backlog\n\nGenerated from the task ledger after each turn. Do not edit by "
    "hand -\nit is overwritten.\n\n## Open\n\n- **P1** `kb-a` soup\n"
)
# The header every version before the tasks table wrote; a revert to a
# savepoint from then restores it.
BEAD_GRAPH_BACKLOG = (
    "# Backlog\n\nGenerated from the bead graph after each turn. Do not edit by "
    "hand -\nit is overwritten. Use `bd` to change anything here.\n\n## Open\n"
)


@pytest.mark.parametrize("page", [OLD_BACKLOG, BEAD_GRAPH_BACKLOG])
def test_the_old_backlog_projection_is_removed(monkeypatch, tmp_path, page):
    monkeypatch.setattr(kb, "workspace_root", lambda: tmp_path)
    (tmp_path / "backlog.md").write_text(page, encoding="utf-8")

    assert kb.retire_backlog_page() is True
    assert not (tmp_path / "backlog.md").exists()
    # Idempotent: startup and every revert call it.
    assert kb.retire_backlog_page() is False


def test_a_page_the_household_named_backlog_is_left_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(kb, "workspace_root", lambda: tmp_path)
    (tmp_path / "backlog.md").write_text("# Backlog\n\nBooks to read.\n", "utf-8")

    assert kb.retire_backlog_page() is False
    assert (tmp_path / "backlog.md").exists()


def test_the_old_page_is_hand_editable_like_any_other_now():
    """It was refused while the app rewrote it after every turn."""
    assert kb.edit_refusal("backlog.md") is None
