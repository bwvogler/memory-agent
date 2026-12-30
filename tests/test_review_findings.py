"""What the first review of the wider remit found, pinned.

Each test here is one defect a reviewer reproduced or read out of the code in
PR #60. They are together because they share a shape: the new behaviour was
right on the path that was tested and wrong one step to the side of it - a
pause, a failure, a reflection nobody started from a chat.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import os
import time
import types

import pytest

from app import agent, auth, evolve, kb, main, signals
from app.session_store import PostgresSessionStore
from app.turns import Registry

SKILL = """\
---
name: lint
description: >
  Check the wiki for defects.
---

# Linting the wiki

Read every page and look for contradictions.
"""

BRIAN = auth.Identity(email="brian@e.com", subject="s")

REWRITTEN = SKILL.replace(
    "Read every page and look for contradictions.",
    "Read the pages changed this week, then their neighbours.",
)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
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

    def __init__(self, **extra):
        self.evolved, self.guard_denials, self.guide_gap_filed = [], [], False
        self.skill_before, self.skill_proposed = {}, {}
        self.evolving_skill, self.retire = None, None
        for key, value in extra.items():
            setattr(self, key, value)


def _write(turn, path, content, last_used=None):
    out = asyncio.run(
        evolve.write_guard_for(turn, "a", last_used)(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(path), "content": content},
            },
            None,
            None,
        )
    )
    if out == {}:
        return ""
    return out["hookSpecificOutput"]["permissionDecisionReason"]


# --- a change nobody would be shown keeps the old bound ---------------------------


def test_a_reflection_with_no_conversation_keeps_the_narrow_remit(workspace):
    """`/mcp` reflect, POST /api/reflect and a signal from an /mcp turn have no
    conversation, so no card and no Undo button: the wide remit's whole
    justification is missing, and so is the wide remit."""
    path = workspace / "skills" / "lint" / "SKILL.md"
    unseen = _Turn(wide_remit=False)

    assert "no conversation to show" in _write(unseen, path, REWRITTEN)
    new = workspace / "skills" / "trips" / "SKILL.md"
    created = SKILL.replace("name: lint", "name: trips")
    assert "no conversation to show" in _write(unseen, new, created)
    ref = workspace / "skills" / "lint" / "references" / "detail.md"
    assert "no conversation to show" in _write(unseen, ref, "# Detail\n")

    # What it could always do, it still can.
    described = SKILL.replace("Check the wiki", "Check the whole wiki")
    assert _write(unseen, path, described) == ""
    # And the same writes are allowed once there is somewhere to show them.
    assert _write(_Turn(wide_remit=True), path, REWRITTEN) == ""


def test_a_reflection_with_no_conversation_cannot_retire(workspace):
    path = workspace / "skills" / "mine" / "SKILL.md"
    path.parent.mkdir()
    path.write_text(SKILL.replace("name: lint", "name: mine"), encoding="utf-8")
    then = time.time() - 60 * 86400
    os.utime(path, (then, then))

    async def unread():
        return {}

    said = _write(_Turn(wide_remit=False), path, "retired: unused", unread)
    assert "no conversation to show" in said
    assert _write(_Turn(wide_remit=True), path, "retired: unused", unread).startswith(
        "Recorded"
    )


def test_a_real_turn_is_narrow_until_a_conversation_is_known():
    """The default has to be the safe one: a Turn nobody marked is not shown."""
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    assert evolve.wide_remit(turn) is False


def test_a_change_no_chat_showed_is_still_undoable_from_the_log(workspace, skill_log):
    """A reflection nothing started from a conversation draws no card, so the
    log row is the only place its change, and the id its undo takes, appear."""
    turn = _Turn()
    path = workspace / "skills" / "lint" / "SKILL.md"
    assert _write(turn, path, REWRITTEN) == ""
    path.write_text(REWRITTEN, encoding="utf-8")
    records = evolve.finalise_changes(turn, "mcp", "a", [])
    asyncio.run(evolve.log_changes(turn.evolved, "reflect-r1", "mcp", records))
    history = asyncio.run(evolve.skill_history())
    assert history is not None
    (row,) = history["rows"]
    assert row["change_id"] == records[0]["id"]
    assert row["undoable"] is True
    assert not (workspace / "evolution.md").exists()


# --- a skill named like a directory the bound special-cases -----------------------


def test_a_skill_cannot_be_named_references(workspace):
    """Its SKILL.md would be judged as a reference file, which is checked for
    almost nothing: a third frontmatter key, a wrong name, any length."""
    assert (
        evolve.mutable_skill_path(str(workspace / "skills" / "references" / "SKILL.md"))
        is None
    )
    loose = "---\nname: other\nallowed-tools: Bash\n---\n\n" + "x" * 20_000 + "\n"
    said = _write(_Turn(), workspace / "skills" / "references" / "SKILL.md", loose)
    assert "may only write" in said


# --- the pending reflection, across a pause ---------------------------------------


def test_a_review_folded_with_a_flag_is_still_not_a_review_after_a_pause():
    """A started reflection carries its triggers as one joined string, and a
    pause handed that string back whole: 'review t1, flag kb-9' starts with
    'review ', so the flag's reflection resumed on the review prompt."""
    agent.defer_reflection("a", "review t1")
    agent.defer_reflection("a", "flag kb-9", "the answer was wrong")
    record = agent.load_pending_reflection()
    assert record is not None
    joined = agent.TRIGGER_SEP.join(record["triggers"])

    # What _pause_reflection and _put_back do with the trigger they were run on.
    agent._save_pending(None)
    agent.defer_reflection("a", joined, session_id="s1", paused=True)

    record = agent.load_pending_reflection()
    assert record is not None
    assert record["triggers"] == ["review t1", "flag kb-9"]
    assert agent._all_reviews(record["triggers"]) is False


def test_one_skill_per_reflection_survives_a_pause(monkeypatch):
    """The resumed half is a new Turn. Without the skill carried across, it
    was free to change a second one."""
    agent.defer_reflection(
        "a", "signal kb-1", session_id="s1", paused=True, skill="lint"
    )
    record = agent.load_pending_reflection()
    assert record is not None
    assert record["skill"] == "lint"

    seen = {}

    async def fake_maybe_reflect(_slug, **kwargs):
        seen.update(kwargs)
        return "r2"

    monkeypatch.setattr(agent, "maybe_reflect", fake_maybe_reflect)
    assert asyncio.run(agent.start_pending_reflection()) == "r2"
    assert seen["evolving_skill"] == "lint"


def test_a_resumed_reflection_is_refused_a_second_skill(workspace):
    resumed = _Turn(evolving_skill="lint")
    other = workspace / "skills" / "trips" / "SKILL.md"
    said = _write(resumed, other, SKILL.replace("name: lint", "name: trips"))
    assert "One skill per reflection" in said


# --- a failed reflection's accounting cannot be cancelled -------------------------


def test_a_failed_reflection_is_not_pausable_while_it_accounts_for_its_write(
    workspace, monkeypatch
):
    """A message arriving mid-salvage cancelled the task, the cancel passed
    `except Exception`, and the rewritten skill stayed with no record."""
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    turn.reflection = True
    turn.pausable = True
    turn.skill_before = {"x": "y"}
    pausable_during = []

    async def verify(_turn):
        pausable_during.append(turn.pausable)
        return [], True

    monkeypatch.setattr(agent, "_verify_reflection_edits", verify)
    asyncio.run(agent._salvage_reflection_edits(turn, "a", "test", logged=False))
    assert pausable_during == [False]


# --- an undo a later revert would silently reverse --------------------------------


def test_the_revert_preview_names_skill_undos_it_would_bring_back(workspace):
    turn = _Turn()
    path = workspace / "skills" / "lint" / "SKILL.md"
    assert _write(turn, path, REWRITTEN) == ""
    path.write_text(REWRITTEN, encoding="utf-8")
    (record,) = evolve.finalise_changes(turn, "signal", "a", [("c1", "t1")])
    turn_started = time.time() + 1  # a chat turn starts after the change...
    assert evolve.undone_since(turn_started) == []  # ...nothing undone yet

    stored = evolve.load_change(record["id"])
    assert stored is not None
    stored["undone_at"] = turn_started + 5  # ...and the undo comes after that
    stored["undone_by"] = "Brian"
    assert evolve.save_change(stored)

    (entry,) = evolve.undone_since(turn_started)
    assert entry == {
        "skill": "lint",
        "summary": "lint: rewrote its instructions",
        "by": "Brian",
    }
    # A turn that started after the undo does not undo the undo.
    assert evolve.undone_since(turn_started + 10) == []
    # Nor does one that started before the change itself: reverting that
    # removes the change too, and its savepoint is already in the list shown.
    assert evolve.undone_since(stored["saved_at"] - 10) == []


def test_the_revert_preview_route_carries_them(workspace, monkeypatch):
    turn = types.SimpleNamespace(started_at=0.0)

    async def load(_turn_id):
        return turn

    monkeypatch.setattr(main, "_load_turn", load)
    monkeypatch.setattr(main.kb, "edits_since", lambda _at: [])
    monkeypatch.setattr(main.evolve, "undone_since", lambda _at: [{"skill": "lint"}])
    out = asyncio.run(main.revert_preview("t1", BRIAN))
    # Tables are off here, so there is nothing a revert would leave standing.
    assert out == {
        "edits": [],
        "skill_undos": [{"skill": "lint"}],
        "table_changes": [],
    }


def test_the_revert_preview_names_table_changes_it_will_not_undo(monkeypatch):
    """A revert is `git reset` on the wiki; household tables are outside it.
    The dialog has to say which changes stay, and say when it cannot tell."""
    turn = types.SimpleNamespace(started_at=0.0)

    async def load(_turn_id):
        return turn

    async def since(_moment):
        return [{"id": 7, "kind": "run", "summary": "Split name in two", "sql": "x"}]

    async def unreadable(_moment):
        raise OSError("gone")

    monkeypatch.setattr(main, "_load_turn", load)
    monkeypatch.setattr(main.kb, "edits_since", lambda _at: [])
    monkeypatch.setattr(main.evolve, "undone_since", lambda _at: [])
    monkeypatch.setattr(main.tablestore, "ready", lambda: True)
    monkeypatch.setattr(main.kb, "table_changes_since", since)
    out = asyncio.run(main.revert_preview("t1", BRIAN))
    assert out["table_changes"] == [
        {"id": 7, "kind": "run", "summary": "Split name in two"}
    ]

    monkeypatch.setattr(main.kb, "table_changes_since", unreadable)
    out = asyncio.run(main.revert_preview("t1", BRIAN))
    assert out["table_changes"] is None


# --- reads that must retry, and a reflection that must see the skills -------------


@pytest.mark.parametrize(
    "name",
    ["reviews_since", "reflect_skips_since_reflection", "skill_signal_summary"],
)
def test_ledger_reads_retry_exactly_once(name):
    """A decorator belongs to the def under it. One method inserted between a
    decorator and its def left the first wrapped twice and the second not at
    all, and nothing in the fast tier noticed either."""
    method = getattr(PostgresSessionStore, name)
    depth = 0
    while hasattr(method, "__wrapped__"):
        method = method.__wrapped__
        depth += 1
    assert depth == 1, f"{name} is wrapped {depth} time(s)"


def test_use_is_counted_from_ordinary_turns_only():
    """The fast tier cannot run the query; it can pin that the filter is there
    and that it is on `last_used` alone. The container tier asserts what it
    does."""
    source = inspect.getsource(PostgresSessionStore.skill_signal_summary)
    assert "NOT IN ('reflection', 'review')" in source
    assert "FILTER (" in source
    assert "WHERE  coalesce" not in source


def test_a_reflection_is_told_which_skills_exist(monkeypatch, tmp_path):
    """Both prompts tell it to check the existing skills before adding one.
    `_read_skills` had one caller, and it was not the reflection's prompt."""
    monkeypatch.setattr(agent, "_read_skills", lambda: "--- Your skills ---\n- lint")
    monkeypatch.setattr(agent.kb, "scratch_dir_for", lambda _slug: tmp_path)
    monkeypatch.setattr(
        agent,
        "config",
        dataclasses.replace(agent.config, work_dir=str(tmp_path)),
    )
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    options = agent._reflection_options("a", turn)
    prompt = options.system_prompt
    assert isinstance(prompt, dict)
    assert "--- Your skills ---" in str(prompt.get("append"))


# --- the second review: the wiring, not only the parts ----------------------------
#
# The tests above set a Turn's state by hand, so the three lines that connect
# a real reflection to the narrow remit and to the carried skill could each be
# removed with the fast tier still green. These drive the real functions.


def _quiet(monkeypatch):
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

    async def silent(*_a, **_k):
        return None

    monkeypatch.setattr(agent, "announce", silent)
    monkeypatch.setattr(agent, "_reflection_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "_settle_reflection", nothing)
    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.signals, "evidence_summary", nothing)
    monkeypatch.setattr(agent.signals, "no_skill_failures", zero)
    monkeypatch.setattr(agent.signals, "record_turn", no_beads)
    monkeypatch.setattr(agent.evolve, "request_consolidation", nothing)


def _run_reflection(workspace, monkeypatch, origin):
    """One real run_reflection whose 'model' tries to rewrite lint's body."""
    path = workspace / "skills" / "lint" / "SKILL.md"
    seen: dict = {}

    async def query(prompt, **_k):
        seen["prompt"] = prompt
        seen["refusal"] = await asyncio.to_thread(_write, turn, path, REWRITTEN)
        return
        yield  # pragma: no cover

    _quiet(monkeypatch)
    monkeypatch.setattr(agent, "spawn", lambda coro, **_kw: coro.close())
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    turn.origin = origin
    monkeypatch.setattr(agent, "query", query)
    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "test"), timeout=5))
    return turn, seen


def test_a_real_reflection_nobody_started_from_a_chat_runs_narrow(
    workspace, monkeypatch
):
    turn, seen = _run_reflection(workspace, monkeypatch, origin=None)

    assert turn.wide_remit is False
    assert "no conversation to show" in seen["prompt"]
    refusal = seen["refusal"]
    assert "no conversation to show" in refusal
    # The refusal names the heading, not the pattern that matches it...
    assert "`## Learned`" in refusal
    assert "re.compile" not in refusal
    assert "re.compile" not in seen["prompt"]
    # ...and does not offer the write it just refused as the alternative.
    assert "whole SKILL.md" not in refusal
    assert "rewrite the `description:`" in refusal


def test_a_real_reflection_a_conversation_started_runs_wide(workspace, monkeypatch):
    turn, seen = _run_reflection(workspace, monkeypatch, origin=("c1", "t1"))
    assert turn.wide_remit is True
    assert seen["refusal"] == ""
    assert "no conversation to show" not in seen["prompt"]


@pytest.mark.parametrize("wide", [True, False])
def test_an_edit_is_rechecked_under_the_remit_it_was_made_under(workspace, wide):
    """`_verify_reflection_edits` re-runs the bound on what landed. Checked
    wide, a narrow reflection's body rewrite would pass as intact."""
    path = workspace / "skills" / "lint" / "SKILL.md"
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    turn.wide_remit = wide
    turn.skill_before = {str(path): SKILL}
    turn.evolved = [evolve.describe_edit(SKILL, REWRITTEN, path)]
    path.write_text(REWRITTEN, encoding="utf-8")

    _kept, intact = asyncio.run(agent._verify_reflection_edits(turn))
    assert intact is wide


@pytest.fixture
def reg(monkeypatch):
    fresh = Registry()
    monkeypatch.setattr(agent, "registry", fresh)
    return fresh


def test_a_resumed_reflection_starts_already_holding_its_skill(reg, monkeypatch):
    """Through the real maybe_reflect: the keyword has to reach the Turn."""
    monkeypatch.setattr(agent, "spawn", lambda coro, **_kw: coro.close())
    _quiet(monkeypatch)

    rid = asyncio.run(
        agent.maybe_reflect("a", "signal kb-1", resume="s1", evolving_skill="lint")
    )
    assert rid is not None
    turn = reg.get(rid)
    assert turn is not None
    assert turn.evolving_skill == "lint"


def _paused(monkeypatch, *, session_id, resume=None, resumed_kept=None):
    async def intact(_turn):
        return [], True

    monkeypatch.setattr(agent, "_verify_reflection_edits", intact)
    turn = Registry().begin(user_email="reflection@a", interactive=False)
    turn.reflection = True
    turn.evolving_skill = "lint"
    turn.session_id = session_id
    asyncio.run(
        agent._pause_reflection(
            turn,
            "a",
            "signal kb-1",
            "",
            logged=False,
            resume=resume,
            resumed_kept=resumed_kept,
        )
    )
    record = agent.load_pending_reflection()
    assert record is not None
    return record


def test_a_real_pause_saves_the_skill_it_changed(monkeypatch):
    record = _paused(monkeypatch, session_id="s1")
    assert record["skill"] == "lint"
    assert record["session_id"] == "s1"


def test_a_second_pause_during_setup_keeps_what_the_first_carried(monkeypatch):
    """A resumed Turn has no session id until its first SDK message. Paused
    again before that, it saved no session - and dropped the summaries and
    the one skill carried over with it."""
    record = _paused(
        monkeypatch, session_id=None, resume="s1", resumed_kept=["lint: rewrote"]
    )
    assert record["session_id"] == "s1"
    assert record["kept"] == ["lint: rewrote"]
    assert record["skill"] == "lint"


def test_a_reflection_that_never_had_a_session_carries_no_skill(monkeypatch):
    """Nothing to resume means it starts from scratch, having changed nothing."""
    record = _paused(monkeypatch, session_id=None)
    assert record["session_id"] is None
    assert record["skill"] is None


def test_a_flag_folded_into_a_paused_reflection_is_not_held_to_its_skill():
    """The flag is about some other skill. Held to the first one, its note
    reached a prompt that could only file a bead about it."""
    agent.defer_reflection(
        "a", "signal kb-1", session_id="s1", paused=True, skill="lint"
    )
    agent.defer_reflection("a", "flag kb-9", "the trips answer was wrong")
    record = agent.load_pending_reflection()
    assert record is not None
    assert record["skill"] is None
    assert record["session_id"] == "s1"  # still resumed: only the limit lifts


def test_a_flag_already_waiting_is_not_held_to_it_either():
    """The other order: the flag arrives while the reflection runs, and the
    pause folds the reflection into the flag's record."""
    agent.defer_reflection("a", "flag kb-9", "the trips answer was wrong")
    agent.defer_reflection(
        "a", "signal kb-1", session_id="s1", paused=True, skill="lint"
    )
    record = agent.load_pending_reflection()
    assert record is not None
    assert record["skill"] is None


def test_the_same_trigger_deferred_again_does_not_lift_the_limit():
    agent.defer_reflection(
        "a", "signal kb-1", session_id="s1", paused=True, skill="lint"
    )
    agent.defer_reflection("a", "signal kb-1")
    record = agent.load_pending_reflection()
    assert record is not None
    assert record["skill"] == "lint"


# --- what the evidence says about a skill only a reflection opens -----------------


def test_a_skill_only_a_reflection_has_opened_is_still_listed_as_unread(monkeypatch):
    """Its row keeps its counts - the denominator `turn_totals` shares - but
    `last_used` is empty, and that is what "read" means for the unread list."""

    class Store:
        async def turn_totals(self):
            return {"turns": 2}

        async def skill_signal_summary(self):
            return [
                {
                    "skill": "trips",
                    "turns": 2,
                    "reverted": 0,
                    "errored": 0,
                    "flagged": 0,
                    "last_used": None,
                }
            ]

        async def no_skill_totals(self):
            return {}

    monkeypatch.setattr(signals, "_store", Store())
    text = asyncio.run(signals.evidence_summary({"trips": time.time() - 40 * 86400}))
    assert "trips: used on 2 turn(s)" in text
    assert "no recorded turn has read:" in text
    assert "trips: last changed 40 day(s) ago" in text
    assert asyncio.run(signals.skill_last_used()) == {"trips": 0.0}


def test_the_reflect_skill_is_never_offered_as_unread(workspace):
    """Only a reflection reads it, by design."""
    (workspace / "skills" / "reflect").mkdir()
    (workspace / "skills" / "reflect" / "SKILL.md").write_text(SKILL, encoding="utf-8")
    assert set(evolve.kb_skill_ages()) == {"lint"}


# --- the third review: the two calls that hand the carry over ---------------------
#
# The tests above call `_pause_reflection` with `resume` already filled in, so
# the line in `run_reflection` that passes it could be removed with every one
# of them passing. These go in through `maybe_reflect`, as a resume does.


def _resumed_then_paused(reg, monkeypatch, *, during_setup: bool):
    """A reflection resumed with a session, summaries and a skill, then paused
    before its first SDK message. Returns the pending record it leaves."""
    _quiet(monkeypatch)
    in_setup = asyncio.Event()

    async def slow_savepoint(*_a, **_k):
        in_setup.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(agent.kb, "create_savepoint", slow_savepoint)

    async def go():
        rid = await agent.maybe_reflect(
            "a",
            "signal kb-1",
            resume="s1",
            kept=["lint: rewrote"],
            evolving_skill="lint",
        )
        turn = reg.get(rid)
        assert turn is not None
        if during_setup:
            await asyncio.wait_for(in_setup.wait(), timeout=2)
            assert turn.task is not None
        else:
            # maybe_reflect awaited nothing after spawn(), so its task has
            # not taken a step: this pause is the `_put_back` path.
            assert turn.task is None
        assert agent.preempt_reflection(turn) is True
        for _ in range(200):
            if turn.finished:
                break
            await asyncio.sleep(0.01)
        return turn

    turn = asyncio.run(go())
    assert turn.finished
    assert turn.terminal_reason == agent.signals.OUTCOME_PREEMPTED
    record = agent.load_pending_reflection()
    assert record is not None
    return record


@pytest.mark.parametrize("during_setup", [True, False])
def test_a_resumed_reflection_paused_before_its_first_message_keeps_its_carry(
    reg, monkeypatch, during_setup
):
    record = _resumed_then_paused(reg, monkeypatch, during_setup=during_setup)
    assert record["session_id"] == "s1"
    assert record["kept"] == ["lint: rewrote"]
    assert record["skill"] == "lint"
