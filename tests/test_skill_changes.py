"""One self-edit, shown and undone on its own.

The only undo a reflection's skill edit used to have was Revert on the
reflection turn, and a savepoint is the whole workspace: undoing one edit took
every later turn with it. A change record is the narrower undo - the files one
reflection touched, as they were before - and these pin the parts of it that
would fail quietly: it must describe what LANDED rather than what the guard
approved, it must compare by the file as it reads back rather than the text
that was sent, and it must be all of a change or none of it.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import types

import pytest

from app import agent, auth, evolve, kb, main, signals
from app.turns import Registry, TurnState

SKILL = """\
---
name: lint
description: >
  Check the wiki for defects.
---

# Linting the wiki

Read every page and look for contradictions.
"""

IMPROVED = SKILL.replace("Check the wiki", "Check the whole wiki")
BRIAN = auth.Identity(email="brian@e.com", subject="s")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A temp mount and a temp volume, never /mnt/kb or /work."""
    work = tmp_path / "work"
    work.mkdir()
    fake = types.SimpleNamespace(
        work_dir=str(work), kb_mount=str(tmp_path / "mnt"), max_edit_bytes=10_000
    )
    monkeypatch.setattr(kb, "config", fake)
    monkeypatch.setattr(evolve, "config", fake)
    root = tmp_path / "mnt" / "memory"
    (root / "skills" / "lint").mkdir(parents=True)
    (root / "skills" / "lint" / "SKILL.md").write_text(SKILL, encoding="utf-8")
    return root


class _Turn:
    id = "r1"

    def __init__(self):
        self.evolved = []
        self.guard_denials = []
        self.guide_gap_filed = False


def _approve(turn, path, content) -> dict:
    guard = evolve.write_guard_for(turn)
    return asyncio.run(
        guard(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(path), "content": content},
            },
            None,
            None,
        )
    )


def _changed(workspace, stored=IMPROVED, origins=None):
    """A reflection whose approved write landed as `stored`."""
    path = workspace / "skills" / "lint" / "SKILL.md"
    turn = _Turn()
    assert _approve(turn, path, IMPROVED) == {}
    path.write_text(stored, encoding="utf-8")
    records = evolve.finalise_changes(turn, "signal kb-1", "brian", origins)
    return turn, path, records


# --- the record ------------------------------------------------------------


def test_a_change_that_landed_is_recorded_with_its_diff(workspace):
    _turn, _path, (record,) = _changed(workspace, origins=[("c1", "t1")])
    assert record["skill"] == "lint"
    assert record["summary"] == "lint: rewrote description"
    assert record["reflection_id"] == "r1"
    assert record["origins"] == [["c1", "t1"]]
    (shown,) = record["shown"]
    assert shown["path"] == "skills/lint/SKILL.md"
    assert shown["created"] is False
    assert (shown["added"], shown["removed"]) == (1, 1)
    assert "+  Check the whole wiki for defects." in shown["diff"]
    # What the conversation is told is enough to draw the card, and no more.
    told = evolve.announcement(record)
    assert told["change_id"] == record["id"]
    assert told["undoable"] is True
    assert "before" not in json.dumps(told)


def test_an_approved_write_that_never_landed_is_not_a_change(workspace):
    """The guard approves before the write happens. A file that is exactly as
    it started was never written, and saying it changed would put a card in
    the chat for nothing and tell the gate the reflection bought something."""
    turn = _Turn()
    path = workspace / "skills" / "lint" / "SKILL.md"
    assert _approve(turn, path, IMPROVED) == {}
    assert len(turn.evolved) == 1

    assert evolve.finalise_changes(turn, "manual", "brian") == []
    assert turn.evolved == []


def test_two_writes_to_one_file_undo_to_where_it_started(workspace):
    turn = _Turn()
    path = workspace / "skills" / "lint" / "SKILL.md"
    assert _approve(turn, path, IMPROVED) == {}
    path.write_text(IMPROVED, encoding="utf-8")
    again = IMPROVED + "\n## Learned\n\n- 2026-08-13: a thing.\n"
    assert _approve(turn, path, again) == {}
    path.write_text(again, encoding="utf-8")

    (record,) = evolve.finalise_changes(turn, "manual", "brian")
    assert record["summary"] == (
        "lint: rewrote description and appended 1 line(s) under ## Learned"
    )
    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_DONE
    assert path.read_text(encoding="utf-8") == SKILL


def test_a_reflection_that_touched_nothing_records_nothing(workspace):
    assert evolve.finalise_changes(_Turn(), "manual", "brian") == []


# --- the undo --------------------------------------------------------------


def test_undo_puts_the_skill_back_and_says_so_once(workspace):
    _turn, path, (record,) = _changed(workspace)
    status, undone = evolve.undo_change(record["id"], "Brian")
    assert status == evolve.UNDO_DONE
    assert path.read_text(encoding="utf-8") == SKILL
    assert undone is not None
    assert undone["undone_by"] == "Brian"
    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_ALREADY


def test_undo_compares_what_the_store_holds_not_what_was_sent(workspace):
    """The store re-serialises markdown and sorts frontmatter keys, so the
    file a moment later is rarely the text the reflection sent. A record keyed
    on the sent text would call every real undo a conflict."""
    stored = IMPROVED.replace(
        "name: lint\ndescription: >\n  Check the whole wiki for defects.\n",
        "description: Check the whole wiki for defects.\nname: lint\n",
    )
    assert stored != IMPROVED
    _turn, path, (record,) = _changed(workspace, stored=stored)
    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_DONE
    assert path.read_text(encoding="utf-8") == SKILL


def test_undo_refuses_once_the_skill_has_changed_again(workspace):
    _turn, path, (record,) = _changed(workspace)
    later = IMPROVED + "\nA person added this.\n"
    path.write_text(later, encoding="utf-8")
    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_CONFLICT
    assert path.read_text(encoding="utf-8") == later


def test_a_tampered_record_cannot_write_outside_the_skills(workspace):
    """An undo is a write. The record lives on the volume, not in the wiki,
    but its paths are checked anyway."""
    _turn, _path, (record,) = _changed(workspace)
    guide = workspace / "AGENT_GUIDE.md"
    guide.write_text("the human's own document\n", encoding="utf-8")
    stored = evolve.load_change(record["id"])
    assert stored is not None
    stored["files"] = [
        {
            "path": str(guide),
            "before": "overwritten\n",
            "after_sha": kb.body_sha(guide.read_text(encoding="utf-8")),
        }
    ]
    evolve.save_change(stored)
    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_CONFLICT
    assert guide.read_text(encoding="utf-8") == "the human's own document\n"


@pytest.mark.parametrize("change_id", ["", "nope", "../../etc/passwd", "A" * 32])
def test_a_change_id_from_a_url_cannot_name_another_file(workspace, change_id):
    assert evolve.undo_change(change_id) == (evolve.UNDO_NOT_FOUND, None)


def test_records_live_on_the_volume_and_are_pruned(workspace, monkeypatch):
    monkeypatch.setattr(evolve, "MAX_CHANGE_RECORDS", 2)
    for n in range(3):
        evolve.save_change({"id": f"{n:032x}", "skill": "lint", "files": []})
    kept = sorted(p.name for p in evolve._changes_dir().glob("*.json"))
    assert len(kept) == 2
    assert not list(workspace.rglob(".skill-changes"))


# --- the log ---------------------------------------------------------------


def test_the_log_names_the_change_its_undo_takes(workspace, skill_log):
    turn, _path, records = _changed(workspace)
    asyncio.run(evolve.log_changes(turn.evolved, "reflect-r1", "manual", records))
    (row,) = skill_log.rows
    assert row["change_id"] == records[0]["id"]
    assert (row["kind"], row["savepoint"]) == ("change", "reflect-r1")

    asyncio.run(evolve.log_undo(records[0], "Brian"))
    listed = asyncio.run(evolve.kb.list_skill_log())
    assert listed is not None
    undo, change = listed["rows"]
    assert (undo["kind"], undo["by"], undo["skill"]) == ("undo", "Brian", "lint")
    assert undo["change_id"] == change["change_id"] == records[0]["id"]
    # Nothing is written into the wiki for either.
    assert not (workspace / evolve.EVOLUTION_LOG).exists()


# --- the route -------------------------------------------------------------


@pytest.fixture
def route(workspace, monkeypatch):
    state = types.SimpleNamespace(announced=[], beads=[], root=workspace)

    async def announce(conversation_id, kind, **payload):
        state.announced.append((conversation_id, kind, payload))

    async def create_bead(user_slug, title, **kwargs):
        state.beads.append((user_slug, title, kwargs))
        return "kb-rej"

    monkeypatch.setattr(main.agent, "announce", announce)
    monkeypatch.setattr(signals.kb, "create_bead", create_bead)
    monkeypatch.setattr(main, "spawn", lambda coro, **_kw: coro.close())
    return state


def _undo(change_id):
    return asyncio.run(main.skill_change_undo(change_id, BRIAN))


def test_the_route_undoes_rejects_logs_and_tells_the_conversation(route, skill_log):
    _turn, path, (record,) = _changed(route.root, origins=[("c1", "t1")])

    assert _undo(record["id"]) == {"undone": record["id"], "signal_bead": "kb-rej"}
    assert path.read_text(encoding="utf-8") == SKILL

    # An undo is a rejection: without the bead the next reflection reads the
    # same evidence and makes the same change again.
    ((slug, title, kwargs),) = route.beads
    assert slug == BRIAN.slug
    assert title.startswith("REJECTED self-edit: lint: rewrote description")
    assert "signal" in kwargs["labels"]
    assert kwargs["status"] == "deferred"
    assert record["id"] in kwargs["description"]

    ((conv, kind, payload),) = route.announced
    assert (conv, kind) == ("c1", "skill_change_undone")
    assert payload["turn_id"] == "t1"
    assert payload["change_id"] == record["id"]

    (undo,) = [r for r in skill_log.rows if r["kind"] == "undo"]
    assert (undo["skill"], undo["change_id"]) == ("lint", record["id"])
    assert undo["by"]


def test_a_second_click_files_no_second_rejection(route):
    _turn, _path, (record,) = _changed(route.root)
    _undo(record["id"])
    assert _undo(record["id"]) == {"undone": record["id"], "signal_bead": None}
    assert len(route.beads) == 1


def test_an_unknown_change_is_a_404(route):
    with pytest.raises(main.HTTPException) as caught:
        _undo("0" * 32)
    assert caught.value.status_code == 404


def test_a_skill_changed_since_is_a_409_and_files_nothing(route):
    _turn, path, (record,) = _changed(route.root)
    path.write_text(IMPROVED + "\nlater\n", encoding="utf-8")
    with pytest.raises(main.HTTPException) as caught:
        _undo(record["id"])
    assert caught.value.status_code == 409
    assert route.beads == []
    assert route.announced == []


# --- through a reflection ----------------------------------------------------


def test_a_reflection_announces_one_card_per_changed_skill(
    workspace, monkeypatch, skill_log
):
    """Through run_reflection: the status line first, then the card, and the
    log written from what landed."""
    announced: list[tuple[str, str, dict]] = []
    path = workspace / "skills" / "lint" / "SKILL.md"

    async def announce(conversation_id, kind, **payload):
        announced.append((conversation_id, kind, payload))

    async def ok(*_a, **_k):
        return True

    async def no(*_a, **_k):
        return False

    async def nothing(*_a, **_k):
        return ""

    async def zero(*_a, **_k):
        return 0

    async def no_beads(*_a, **_k):
        return []

    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)
    turn.origin = ("c1", "t1")

    async def one_write(**_kwargs):
        guard = evolve.write_guard_for(turn, "a")
        allowed = await guard(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(path), "content": IMPROVED},
            },
            None,
            None,
        )
        assert allowed == {}
        path.write_text(IMPROVED, encoding="utf-8")
        return
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(agent, "query", one_write)
    monkeypatch.setattr(agent, "announce", announce)
    monkeypatch.setattr(agent, "_reflection_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "spawn", lambda coro, **_kw: coro.close())
    monkeypatch.setattr(agent, "_settle_reflection", nothing)
    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.signals, "evidence_summary", nothing)
    monkeypatch.setattr(agent.signals, "no_skill_failures", zero)
    monkeypatch.setattr(agent.signals, "record_turn", no_beads)
    monkeypatch.setattr(agent.evolve, "request_consolidation", nothing)

    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "test"), timeout=5))

    assert turn.state is TurnState.DONE
    assert [kind for _c, kind, _p in announced] == ["reflection", "skill_change"]
    done, card = announced[0][2], announced[1][2]
    assert done["summary"] == ["lint: rewrote description"]
    assert card["turn_id"] == "t1"
    assert card["skill"] == "lint"
    assert card["files"][0]["path"] == "skills/lint/SKILL.md"
    assert evolve.load_change(card["change_id"]) is not None
    (row,) = skill_log.rows
    assert row["change_id"] == card["change_id"]
    assert row["savepoint"] == f"reflect-{turn.id}"


# --- a reflection that did not finish ---------------------------------------
#
# The wide remit makes these matter. A reflection that could only reword a
# description left little behind when it died; one that can rewrite a skill's
# instructions must either record what it left or put it back.


def _reflection(workspace, monkeypatch, query):
    """Drive run_reflection with `query` standing in for the model."""
    announced: list[tuple[str, str, dict]] = []

    async def announce(conversation_id, kind, **payload):
        announced.append((conversation_id, kind, payload))

    async def ok(*_a, **_k):
        return True

    async def no(*_a, **_k):
        return False

    async def nothing(*_a, **_k):
        return ""

    async def zero(*_a, **_k):
        return 0

    async def no_beads(*_a, **_k):
        return []

    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)
    turn.origin = ("c1", "t1")

    monkeypatch.setattr(agent, "query", lambda **_k: query(turn))
    monkeypatch.setattr(agent, "announce", announce)
    monkeypatch.setattr(agent, "_reflection_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "spawn", lambda coro, **_kw: coro.close())
    monkeypatch.setattr(agent, "_settle_reflection", nothing)
    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.signals, "evidence_summary", nothing)
    monkeypatch.setattr(agent.signals, "no_skill_failures", zero)
    monkeypatch.setattr(agent.signals, "record_turn", no_beads)
    monkeypatch.setattr(agent.evolve, "request_consolidation", nothing)
    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "test"), timeout=5))
    return turn, announced


REWRITTEN = SKILL.replace(
    "Read every page and look for contradictions.",
    "Read the pages changed this week, then their neighbours.",
)


async def _guarded_write(turn, path, content, landed=None):
    guard = evolve.write_guard_for(turn, "a")
    allowed = await guard(
        {
            "tool_name": "Write",
            "tool_input": {"file_path": str(path), "content": content},
        },
        None,
        None,
    )
    assert allowed == {}, allowed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if landed is None else landed, encoding="utf-8")


def test_a_reflection_that_fails_after_a_write_still_records_it(
    workspace, monkeypatch, skill_log
):
    path = workspace / "skills" / "lint" / "SKILL.md"

    async def write_then_die(turn):
        await _guarded_write(turn, path, REWRITTEN)
        msg = "the model call fell over"
        raise RuntimeError(msg)
        yield  # pragma: no cover

    marked = []

    async def mark(conversation_id):
        marked.append(conversation_id)

    monkeypatch.setattr(agent.schedule, "mark_skill_change", mark)
    turn, announced = _reflection(workspace, monkeypatch, write_then_die)

    assert turn.state is TurnState.ERROR
    assert marked == [announced[1][0]]
    assert path.read_text(encoding="utf-8") == REWRITTEN
    kinds = [kind for _c, kind, _p in announced]
    assert kinds == ["reflection", "skill_change"]
    card = announced[1][2]
    assert card["summary"] == "lint: rewrote its instructions"
    assert evolve.undo_change(card["change_id"])[0] == evolve.UNDO_DONE
    assert path.read_text(encoding="utf-8") == SKILL
    (row,) = skill_log.rows
    assert "failed afterwards" in row["trigger"]


def test_a_reflection_that_dies_mid_write_puts_the_skill_back(workspace, monkeypatch):
    """Under the wide bound a skill cut off halfway is still a valid skill, so
    nothing but the text that was sent can tell it is torn."""
    path = workspace / "skills" / "lint" / "SKILL.md"

    async def torn_write(turn):
        await _guarded_write(turn, path, REWRITTEN, landed=REWRITTEN[:120])
        msg = "cut off"
        raise RuntimeError(msg)
        yield  # pragma: no cover

    turn, announced = _reflection(workspace, monkeypatch, torn_write)

    assert path.read_text(encoding="utf-8") == SKILL
    assert turn.evolved == []
    assert [kind for _c, kind, _p in announced] == ["reflection"]
    assert not list(evolve._changes_dir().glob("*.json"))


def test_a_torn_new_skill_is_removed_not_left_half_written(workspace, monkeypatch):
    """`git reset --hard` would leave it: a file created after the savepoint
    is untracked. It would then be listed in every later turn's prompt."""
    path = workspace / "skills" / "new" / "SKILL.md"
    created = REWRITTEN.replace("name: lint", "name: new")

    async def torn_create(turn):
        await _guarded_write(turn, path, created, landed=created[:100])
        msg = "cut off"
        raise RuntimeError(msg)
        yield  # pragma: no cover

    _reflection(workspace, monkeypatch, torn_create)

    assert not path.exists()


def test_a_created_skill_is_one_change_and_undo_removes_it(workspace, monkeypatch):
    path = workspace / "skills" / "new" / "SKILL.md"
    ref = workspace / "skills" / "new" / "references" / "detail.md"
    created = REWRITTEN.replace("name: lint", "name: new")

    async def create(turn):
        await _guarded_write(turn, path, created)
        await _guarded_write(turn, ref, "# Detail\n\nThe long part.\n")
        return
        yield  # pragma: no cover

    turn, announced = _reflection(workspace, monkeypatch, create)

    assert turn.state is TurnState.DONE
    (card,) = [p for _c, kind, p in announced if kind == "skill_change"]
    assert card["summary"] == "new: created the skill and added references/detail.md"
    assert [f["created"] for f in card["files"]] == [True, True]
    assert evolve.undo_change(card["change_id"])[0] == evolve.UNDO_DONE
    assert not path.exists()
    assert not ref.exists()


# --- retiring a skill nothing reads ---------------------------------------------
#
# The one change that removes guidance, so the one with a floor the model
# cannot argue past: not shipped, not just edited, unread and unchanged for
# RETIRE_UNUSED_DAYS, and only when a ledger can say so.


def _aged(path, days=60):
    then = time.time() - days * 86400
    os.utime(path, (then, then))


def _custom_skill(workspace, name="mine", days=60):
    path = workspace / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(SKILL.replace("name: lint", f"name: {name}"), encoding="utf-8")
    ref = path.parent / "references" / "detail.md"
    ref.parent.mkdir()
    ref.write_text("# Detail\n", encoding="utf-8")
    _aged(path, days)
    return path, ref


def _retire_write(turn, path, used, content="retired: nothing has read it in months"):
    async def last_used():
        return used

    guard = evolve.write_guard_for(turn, "a", last_used)
    out = asyncio.run(
        guard(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(path), "content": content},
            },
            None,
            None,
        )
    )
    return out["hookSpecificOutput"]["permissionDecisionReason"]


def test_an_unused_skill_is_retired_to_the_archive_and_undo_brings_it_back(workspace):
    path, ref = _custom_skill(workspace)
    original = path.read_text(encoding="utf-8")
    turn = _Turn()

    said = _retire_write(turn, path, used={})
    # Answered with a refusal on purpose: the marker never lands, so a
    # reflection that died here would leave the skill exactly as it was.
    assert said.startswith("Recorded, and deliberately not written")
    assert path.read_text(encoding="utf-8") == original

    (record,) = evolve.finalise_changes(turn, "manual", "brian", [("c1", "t1")])
    assert record["summary"] == "mine: retired (nothing has read it in months)"
    assert [c.summary() for c in turn.evolved] == ["mine: retired"]
    assert not path.parent.exists()
    archive = workspace / evolve.RETIRED_DIR / "mine"
    assert (archive / "SKILL.md").read_text(encoding="utf-8") == original
    assert (archive / "references" / "detail.md").exists()

    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_DONE
    assert path.read_text(encoding="utf-8") == original
    assert ref.read_text(encoding="utf-8") == "# Detail\n"
    assert not archive.exists()


@pytest.mark.parametrize(
    ("days", "read_days_ago", "ledger", "expected"),
    [
        # Written last week: it has had no chance to be used.
        (7, None, True, "too soon to call it unused"),
        # Read yesterday: a skill that is used and fails is one to rewrite.
        (60, 1, True, "one to rewrite, not retire"),
        # No ledger: "cannot count" is not "never used".
        (60, None, False, "the ledger cannot say"),
    ],
)
def test_a_skill_is_retired_only_on_evidence_that_it_is_unused(
    workspace, days, read_days_ago, ledger, expected
):
    path, _ref = _custom_skill(workspace, days=days)
    used = None
    if ledger:
        used = {"mine": time.time() - read_days_ago * 86400} if read_days_ago else {}
    turn = _Turn()
    assert expected in _retire_write(turn, path, used)
    assert evolve.finalise_changes(turn, "manual", "brian") == []
    assert path.exists()


def test_a_skill_the_app_ships_is_never_retired(workspace):
    """The seeder would only put a bootstrap skill back, and an image skill
    is not in the knowledge base to move."""
    path = workspace / "skills" / "lint" / "SKILL.md"
    _aged(path)
    assert "ships with the app" in _retire_write(_Turn(), path, used={})


def test_a_reflection_improves_a_skill_or_retires_it_not_both(workspace):
    path, _ref = _custom_skill(workspace)
    turn = _Turn()
    improved = path.read_text(encoding="utf-8").replace("Check the", "Check all the")
    assert _approve(turn, path, improved) == {}
    path.write_text(improved, encoding="utf-8")
    _aged(path)
    assert "not both" in _retire_write(turn, path, used={})

    # And the other way round: once retired, nothing more is written.
    other, _ = _custom_skill(workspace, name="other")
    turn = _Turn()
    assert _retire_write(turn, other, used={}).startswith("Recorded")
    out = _approve(turn, other, improved.replace("name: mine", "name: other"))
    assert "already retired" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "content",
    ["retired:", "retired: a\nb", "Retired because unused", "retired: " + "x" * 400],
)
def test_only_the_exact_marker_is_a_retirement(content):
    assert evolve.is_retirement(content) is None


def test_undoing_a_retirement_refuses_once_the_name_is_taken_again(workspace):
    path, _ref = _custom_skill(workspace)
    turn = _Turn()
    _retire_write(turn, path, used={})
    (record,) = evolve.finalise_changes(turn, "manual", "brian")
    path.parent.mkdir(parents=True)
    path.write_text("somebody's new skill\n", encoding="utf-8")

    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_CONFLICT
    assert path.read_text(encoding="utf-8") == "somebody's new skill\n"


def test_an_edited_archive_copy_survives_the_undo(workspace):
    """The record puts the skill back from its own copy of the text; a person
    who has since edited the archived file keeps their edit."""
    path, _ref = _custom_skill(workspace)
    turn = _Turn()
    _retire_write(turn, path, used={})
    (record,) = evolve.finalise_changes(turn, "manual", "brian")
    copy = workspace / evolve.RETIRED_DIR / "mine" / "SKILL.md"
    copy.write_text("notes a person added\n", encoding="utf-8")

    assert evolve.undo_change(record["id"])[0] == evolve.UNDO_DONE
    assert path.exists()
    assert copy.read_text(encoding="utf-8") == "notes a person added\n"


# --- what a person can see --------------------------------------------------------


def test_recent_changes_lists_what_happened_without_the_file_text(workspace):
    _turn, _path, (record,) = _changed(workspace)
    evolve.undo_change(record["id"], "Brian")
    (listed,) = _recent()
    assert listed["id"] == record["id"]
    assert listed["summary"] == "lint: rewrote description"
    assert listed["undoable"] is False
    assert listed["undone_by"] == "Brian"
    assert "files" not in listed


def test_the_skills_overview_says_unknown_rather_than_zero(route, monkeypatch):
    """`usage: null` for a skill no recorded turn has read. Zeros would say
    the ledger looked and found nothing when there may be no ledger at all."""
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(main.agent.kb, "is_mounted", lambda: True)
    out = asyncio.run(main.skills_overview())
    assert out["ledger"] == "unconfigured"
    by_name = {s["name"]: s for s in out["skills"]}
    assert by_name["lint"]["tier"] == "seeded"
    assert by_name["lint"]["usage"] is None
    assert by_name["kb-curator"]["tier"] == "image"
    assert out["changes"] == []
    assert (out["log"], out["log_total"]) == ([], 0)
    assert "log_error" not in out


# --- the Skills view's history: what the table says, what the volume allows ------


def _logged(workspace, savepoint="reflect-r1"):
    turn, path, records = _changed(workspace)
    asyncio.run(evolve.log_changes(turn.evolved, savepoint, "signal kb-1", records))
    return path, records[0]


def _history(**kwargs):
    found = asyncio.run(evolve.skill_history(**kwargs))
    assert found is not None
    return found


def _recent():
    found = asyncio.run(evolve.recent_changes())
    assert found is not None
    return found


def test_a_logged_change_with_its_record_can_be_undone(workspace):
    _path, record = _logged(workspace)
    history = _history()
    (row,) = history["rows"]
    assert history["total"] == 1
    assert (row["kind"], row["state"], row["undoable"]) == ("change", "live", True)
    assert row["change_id"] == record["id"]
    assert "unlogged" not in row
    assert "files" not in row


def test_undoable_follows_the_volume_record_not_the_row(workspace):
    """Records keep the newest 200. A change older than that is still history;
    it has lost its button, because there is nothing left to restore from."""
    _path, record = _logged(workspace)
    (evolve._changes_dir() / f"{record['id']}.json").unlink()
    (row,) = _history()["rows"]
    assert row["state"] == "live"
    assert row["undoable"] is False


def test_an_undone_change_says_who_and_offers_no_second_undo(workspace):
    _path, record = _logged(workspace)
    _status, undone = evolve.undo_change(record["id"], "Brian")
    assert undone is not None
    asyncio.run(evolve.log_undo(undone, "Brian"))
    undo, change = _history()["rows"]
    assert (undo["kind"], undo["state"], undo["undoable"]) == ("undo", "undo", False)
    assert (change["state"], change["undone_by"]) == ("undone", "Brian")
    assert change["undoable"] is False


def test_an_undo_is_still_known_once_its_record_has_aged_out(workspace):
    _path, record = _logged(workspace)
    _status, undone = evolve.undo_change(record["id"], "Brian")
    assert undone is not None
    asyncio.run(evolve.log_undo(undone, "Brian"))
    (evolve._changes_dir() / f"{record['id']}.json").unlink()
    _undo, change = _history()["rows"]
    assert (change["state"], change["undone_by"]) == ("undone", "Brian")
    assert change["undoable"] is False


def test_a_change_a_revert_rolled_back_offers_no_undo(workspace, skill_log):
    """Its files already hold what they held before, so the undo could only
    answer 409 - and a button that cannot work is a lie about the skill."""
    _path, record = _logged(workspace, savepoint="reflect-r1")
    assert asyncio.run(kb.mark_skill_log_rolled_back(["reflect-r1"])) == 1
    (row,) = _history()["rows"]
    assert evolve.load_change(record["id"]) is not None  # the record is there
    assert row["state"] == "rolled_back"
    assert row["undoable"] is False
    (listed,) = _recent()
    assert listed["undoable"] is False


def test_a_change_whose_log_write_failed_is_still_listed(workspace, skill_log):
    """The failure this log exists to prevent is an edit nobody noticed, so a
    record on the volume with no row is shown, marked as recovered."""
    skill_log.fail = True
    _path, record = _logged(workspace)
    skill_log.fail = False
    history = _history()
    (row,) = history["rows"]
    assert history["total"] == 1
    assert row["unlogged"] is True
    assert (row["change_id"], row["undoable"]) == (record["id"], True)
    assert _history(skill="ingest")["rows"] == []
    assert len(_history(skill="lint")["rows"]) == 1


def test_records_are_not_mistaken_for_unlogged_when_the_page_is_cut(workspace):
    """With more rows than the page holds, a record older than the page has a
    row that was simply not fetched."""
    _path, _record = _logged(workspace)
    change = evolve.Change("ingest", "/kb/skills/ingest/SKILL.md", True, 0)
    asyncio.run(evolve.log_changes([change], "reflect-r2", "manual"))
    history = _history(limit=1)
    assert history["total"] == 2
    assert [r["skill"] for r in history["rows"]] == ["ingest"]


def test_the_skills_overview_carries_the_log_and_one_skills_rows(route, monkeypatch):
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(main.agent.kb, "is_mounted", lambda: True)
    _path, record = _logged(route.root)
    change = evolve.Change("ingest", "/kb/skills/ingest/SKILL.md", True, 0)
    asyncio.run(evolve.log_changes([change], "reflect-r2", "manual"))

    out = asyncio.run(main.skills_overview())
    assert [r["skill"] for r in out["log"]] == ["ingest", "lint"]
    assert out["log_total"] == 2
    assert [c["id"] for c in out["changes"]] == [None, record["id"]]
    assert [c["undoable"] for c in out["changes"]] == [False, True]

    one = asyncio.run(main.skills_overview(skill="lint"))
    assert [r["skill"] for r in one["log"]] == ["lint"]
    assert one["skill"] == "lint"
    # The skill list is the same either way: the view needs the one skill's row.
    assert {s["name"] for s in one["skills"]} == {s["name"] for s in out["skills"]}


def test_an_unreachable_log_is_an_error_never_an_empty_history(
    route, monkeypatch, skill_log
):
    """ "The agent has changed nothing" and "could not look" must not draw the
    same screen."""
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(main.agent.kb, "is_mounted", lambda: True)
    _logged(route.root)
    skill_log.fail = True
    out = asyncio.run(main.skills_overview())
    assert out["log"] is None
    assert out["changes"] is None
    assert out["log_error"]
    assert out["skills"]  # the skills themselves are read from disk, and shown


def test_a_retired_skill_is_listed_as_retired(route, monkeypatch):
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(main.agent.kb, "is_mounted", lambda: True)
    gone = route.root / "retired-skills" / "old-habit"
    gone.mkdir(parents=True)
    (gone / "SKILL.md").write_text(
        SKILL.replace("name: lint", "name: old-habit"), encoding="utf-8"
    )
    out = asyncio.run(main.skills_overview())
    by_name = {s["name"]: s for s in out["skills"]}
    assert by_name["old-habit"]["tier"] == "retired"
    assert by_name["old-habit"]["description"] == "Check the wiki for defects."
    assert by_name["old-habit"]["usage"] is None


def test_the_evidence_names_the_skills_nothing_reads(monkeypatch):
    """A skill no turn has read joins no row in the ledger, so without the
    list from disk it is invisible to exactly the reflection that should be
    asking whether to fix its description or retire it."""

    class Store:
        async def turn_totals(self):
            return {"turns": 4}

        async def skill_signal_summary(self):
            return [
                {
                    "skill": "ingest",
                    "turns": 4,
                    "reverted": 0,
                    "errored": 0,
                    "flagged": 0,
                    "last_used": time.time() - 3 * 86400 - 60,
                }
            ]

        async def no_skill_totals(self):
            return {}

    monkeypatch.setattr(signals, "_store", Store())
    ages = {"ingest": time.time(), "trip-planning": time.time() - 45 * 86400 - 60}
    text = asyncio.run(signals.evidence_summary(ages))

    assert "ingest: used on 4 turn(s)" in text
    assert "last used 3 day(s) ago" in text
    assert "no recorded turn has read:" in text
    assert "trip-planning: last changed 45 day(s) ago" in text
    assert text.count("ingest") == 1

    used = asyncio.run(signals.skill_last_used())
    assert used is not None
    assert set(used) == {"ingest"}
    monkeypatch.setattr(signals, "_store", None)
    assert asyncio.run(signals.skill_last_used()) is None


def test_kb_skill_ages_lists_only_real_skills(workspace):
    (workspace / "skills" / "kb-curator").mkdir()
    (workspace / "skills" / "kb-curator" / "LEARNED.md").write_text("x\n")
    assert set(evolve.kb_skill_ages()) == {"lint"}
