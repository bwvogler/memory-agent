"""Closing prod's tasks from the image that resolved them.

This is the return path for an idea the agent had about the product it runs on:
it files the task on prod, the work happens in the repo, and the image carries
the news back. Nothing else closes those tasks, so a silent failure here means
prod's ledger slowly fills with work that is actually done - the exact rot the
ledger exists to prevent.

Every test below is about *not* doing something: not raising, not closing
twice, not overruling a human, not recording absence before the volume import
has settled. See docs/decisions/0010 and 0024.

The SQL is container-tier (tests/test_container.py); here the four seams the
reconcile reads and writes through are a dict.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import kb


class FakeLedger:
    """Task statuses, the applied set, and every write, in order."""

    def __init__(self) -> None:
        self.status: dict[str, str] = {}
        self.applied: set[str] = set()
        self.writes: list[tuple[str, ...]] = []
        self.refuse_close = False

    async def applied_ids(self) -> set[str]:
        return set(self.applied)

    async def task_status(self, task_id: str) -> str | None:
        return self.status.get(task_id)

    async def update_task(self, task_id: str, **fields) -> bool | None:
        if self.refuse_close:
            return None
        self.writes.append(("close", task_id, fields.get("reason") or ""))
        self.status[task_id] = fields["status"]
        return True

    async def note(self, _by: str, task_id: str, text: str) -> bool:
        self.writes.append(("note", task_id, text))
        return True

    async def record(self, task_id: str) -> None:
        self.applied.add(task_id)


@pytest.fixture
def ledger(monkeypatch):
    fake = FakeLedger()
    monkeypatch.setattr(kb, "_shipped_applied_ids", fake.applied_ids)
    monkeypatch.setattr(kb, "_task_status", fake.task_status)
    monkeypatch.setattr(kb, "update_task", fake.update_task)
    monkeypatch.setattr(kb, "note_bead", fake.note)
    monkeypatch.setattr(kb, "_record_shipped", fake.record)
    monkeypatch.setitem(kb._ledger_state, "import", "done")
    return fake


def _manifest(tmp_path, monkeypatch, *lines: str):
    path = tmp_path / "shipped-beads.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(kb, "SHIPPED_MANIFEST", path)
    return path


def _entry(task_id: str, **extra) -> str:
    return json.dumps({"id": task_id, "summary": "did the thing", **extra})


def _reconcile() -> list[str]:
    return asyncio.run(kb.reconcile_shipped())


def test_closes_each_task_and_notes_the_commit(tmp_path, monkeypatch, ledger):
    ledger.status["kb-1m7"] = "deferred"
    _manifest(tmp_path, monkeypatch, _entry("kb-1m7", commit="abc1234"))

    assert _reconcile() == ["kb-1m7"]

    assert ("close", "kb-1m7", "shipped in local") in ledger.writes
    # The reason says an image shipped it; the note carries what can be audited.
    note = next(w for w in ledger.writes if w[0] == "note")
    assert "abc1234" in note[2]


def test_a_task_is_closed_once_and_never_again(tmp_path, monkeypatch, ledger):
    ledger.status["kb-1m7"] = "open"
    _manifest(tmp_path, monkeypatch, _entry("kb-1m7"))

    assert _reconcile() == ["kb-1m7"]
    ledger.writes.clear()

    # Redeploying the same image must be a no-op, not a second note.
    assert _reconcile() == []
    assert ledger.writes == []


def test_a_reopened_task_stays_open(tmp_path, monkeypatch, ledger):
    """The one case the applied record exists for.

    Reopening is how a human says "that did not actually ship". A reconciler
    keyed on current status would close it again on the next boot and overrule
    the person it was supposed to be informing.
    """
    ledger.status["kb-1m7"] = "open"
    _manifest(tmp_path, monkeypatch, _entry("kb-1m7"))
    _reconcile()
    ledger.status["kb-1m7"] = "open"  # a person reopens it
    ledger.writes.clear()

    _reconcile()

    assert not [w for w in ledger.writes if w[0] == "close"]


def test_a_malformed_line_is_skipped_not_fatal(tmp_path, monkeypatch, ledger):
    ledger.status["kb-good"] = "open"
    _manifest(
        tmp_path,
        monkeypatch,
        "{not json at all",
        json.dumps({"summary": "no id here"}),
        json.dumps(["a list, not an object"]),
        _entry("kb-good"),
    )

    # The hand-appended file will eventually contain a bad line; the cost of
    # that is one skipped task, never a failed boot.
    assert _reconcile() == ["kb-good"]


def test_the_files_own_comment_is_not_a_warning(tmp_path, monkeypatch, ledger):
    _manifest(tmp_path, monkeypatch, json.dumps({"_comment": "how this file works"}))

    assert _reconcile() == []
    assert ledger.writes == []


def test_a_missing_manifest_is_survivable(tmp_path, monkeypatch, ledger):
    monkeypatch.setattr(kb, "SHIPPED_MANIFEST", tmp_path / "nope.jsonl")

    assert _reconcile() == []


def test_an_id_this_household_never_had_is_recorded_not_retried(
    tmp_path, monkeypatch, ledger
):
    """Every household deploys the same manifest, so most ids are absent."""
    _manifest(tmp_path, monkeypatch, _entry("kb-1m7"))

    assert _reconcile() == []
    assert "kb-1m7" in ledger.applied
    assert ledger.writes == []


def test_an_already_closed_task_is_recorded_without_a_second_note(
    tmp_path, monkeypatch, ledger
):
    ledger.status["kb-1m7"] = "closed"
    _manifest(tmp_path, monkeypatch, _entry("kb-1m7"))

    assert _reconcile() == []
    assert "kb-1m7" in ledger.applied
    assert ledger.writes == []


def test_a_close_that_failed_is_retried_next_boot(tmp_path, monkeypatch, ledger):
    ledger.status["kb-1m7"] = "open"
    ledger.refuse_close = True
    _manifest(tmp_path, monkeypatch, _entry("kb-1m7"))

    assert _reconcile() == []
    assert "kb-1m7" not in ledger.applied

    ledger.refuse_close = False
    assert _reconcile() == ["kb-1m7"]


def test_a_blocked_task_is_closed_regardless_of_manifest_order(
    tmp_path, monkeypatch, ledger
):
    """bd refused to close a blocked bead, which needed several passes. A table
    does not: kb-068 listed before its blocker kb-b82 closes on the first run."""
    ledger.status.update({"kb-068": "open", "kb-b82": "open"})
    _manifest(tmp_path, monkeypatch, _entry("kb-068"), _entry("kb-b82"))

    assert _reconcile() == ["kb-068", "kb-b82"]


@pytest.mark.parametrize("state", ["unknown", "blocked", "failed"])
def test_nothing_is_reconciled_until_the_volume_import_settles(
    tmp_path, monkeypatch, ledger, state
):
    """Until every volume ledger is in the table, "absent" may mean "not copied
    yet" - and recording that as applied would never close it."""
    monkeypatch.setitem(kb._ledger_state, "import", state)
    _manifest(tmp_path, monkeypatch, _entry("kb-1m7"))

    assert _reconcile() == []
    assert ledger.applied == set()


def test_the_shipped_manifest_ships():
    """The manifest is read from inside the image, so the path must be real.

    A wrong path here fails the way everything in this system fails: silently,
    by closing nothing, on a deployment nobody is watching.
    """
    assert kb.SHIPPED_MANIFEST.is_file()
    assert kb._read_manifest() is not None
