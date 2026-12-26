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


def test_the_log_names_the_change_its_undo_takes(workspace):
    turn, _path, records = _changed(workspace)
    asyncio.run(evolve.log_changes(turn.evolved, "reflect-r1", "manual", records))
    text = (workspace / evolve.EVOLUTION_LOG).read_text(encoding="utf-8")
    assert f"change `{records[0]['id']}`" in text
    assert "/api/skills/changes/" in text

    evolve.log_undo(records[0], "Brian")
    text = (workspace / evolve.EVOLUTION_LOG).read_text(encoding="utf-8")
    assert text.index("## undone: lint") < text.index("## reflect-r1")
    assert "Brian undid change" in text
    assert text.endswith("\n")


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


def test_the_route_undoes_rejects_logs_and_tells_the_conversation(route):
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

    log = (route.root / evolve.EVOLUTION_LOG).read_text(encoding="utf-8")
    assert "## undone: lint" in log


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


def test_a_reflection_announces_one_card_per_changed_skill(workspace, monkeypatch):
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
    monkeypatch.setattr(agent.kb, "ensure_beads", no)
    monkeypatch.setattr(agent.kb, "export_backlog", nothing)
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
    log = (workspace / evolve.EVOLUTION_LOG).read_text(encoding="utf-8")
    assert card["change_id"] in log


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
    monkeypatch.setattr(agent.kb, "ensure_beads", no)
    monkeypatch.setattr(agent.kb, "export_backlog", nothing)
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


def test_a_reflection_that_fails_after_a_write_still_records_it(workspace, monkeypatch):
    path = workspace / "skills" / "lint" / "SKILL.md"

    async def write_then_die(turn):
        await _guarded_write(turn, path, REWRITTEN)
        msg = "the model call fell over"
        raise RuntimeError(msg)
        yield  # pragma: no cover

    turn, announced = _reflection(workspace, monkeypatch, write_then_die)

    assert turn.state is TurnState.ERROR
    assert path.read_text(encoding="utf-8") == REWRITTEN
    kinds = [kind for _c, kind, _p in announced]
    assert kinds == ["reflection", "skill_change"]
    card = announced[1][2]
    assert card["summary"] == "lint: rewrote its instructions"
    assert evolve.undo_change(card["change_id"])[0] == evolve.UNDO_DONE
    assert path.read_text(encoding="utf-8") == SKILL
    log = (workspace / evolve.EVOLUTION_LOG).read_text(encoding="utf-8")
    assert "failed afterwards" in log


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
