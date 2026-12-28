"""The ledger, not the environment, decides a new task's id prefix.

A prefix is fixed by the ids already filed, so `BEADS_PREFIX` can only ever
decide a household's first one. If it changes afterwards - a registry edit, or
a hand `fly deploy` that drops `--env` and falls back to `kb` - a new task must
still match everything already filed, or ids drift and collide across
households (docs/decisions/0023). Since ADR 0024 the ids are rows in a table,
read at startup after the volume import; the query is faked here and run for
real in the container tier.
"""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from app import kb


@pytest.fixture
def table(monkeypatch):
    """A configured prefix of `ab`, and a fake prefix query.

    Set `rows` to the prefixes the table holds, or to None to make the query
    fail the way an unreachable database does.
    """
    monkeypatch.setattr(kb, "config", dataclasses.replace(kb.config, beads_prefix="ab"))
    monkeypatch.setattr(kb, "_ledger_prefixes", None)
    state: dict[str, list[str] | None] = {"rows": []}

    async def fake_read(method, sql, *args):
        assert "split_part" in sql
        if state["rows"] is None:
            raise OSError("connection refused")
        return [{"prefix": p} for p in state["rows"]]

    monkeypatch.setattr(kb, "_read", fake_read)
    return state


def _refresh():
    return asyncio.run(kb.refresh_ledger_prefixes())


def test_before_startup_has_read_the_ledger_nothing_is_claimed(table):
    assert kb.ledger_prefixes() is None
    assert kb.effective_beads_prefix() == "ab"


def test_an_empty_ledger_takes_the_configured_prefix(table):
    assert _refresh() == []
    assert kb.effective_beads_prefix() == "ab"


def test_a_new_task_follows_the_ledger_not_a_changed_environment(table):
    table["rows"] = ["kb"]

    assert _refresh() == ["kb"]
    assert kb.effective_beads_prefix() == "kb"


def test_an_unreadable_ledger_makes_the_answer_unknown(table):
    table["rows"] = None

    assert _refresh() is None
    assert kb.ledger_prefixes() is None


def test_prefixes_that_already_disagree_are_reported_and_not_picked_between(table):
    table["rows"] = ["ab", "kb"]

    assert _refresh() == ["ab", "kb"]
    assert kb.effective_beads_prefix() == "ab"


def test_a_filed_task_uses_the_effective_prefix(table, monkeypatch):
    table["rows"] = ["kb"]
    _refresh()
    from tests.test_tasks import fake_conn  # noqa: PLC0415 - shared fake

    conn = fake_conn(monkeypatch)
    task_id = asyncio.run(kb.create_bead("someone", "t"))

    assert task_id is not None
    assert task_id.startswith("kb-")
    assert conn.calls[0][1][0].startswith("kb-")
