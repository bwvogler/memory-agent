"""The KB write guard: what it refuses, and what it must not.

False positives here are expensive in a specific way. The incident this guard
exists to prevent happened because an agent hit a refusal it did not
understand and invented a workaround. A guard that blocks legitimate scratch
work would manufacture exactly that pressure, so the "allows" below matter as
much as the "denies".
"""

from __future__ import annotations

import asyncio
import json
import types

import pytest

from app import decide, guards, turns
from app.config import config

KB = config.kb_mount


def denied(command: str) -> bool:
    return guards.unsafe_kb_write(command) is not None


# --- must refuse -----------------------------------------------------------


def test_append_redirect_into_the_kb_is_refused():
    assert denied(f"echo hello >> {KB}/memory/CLAUDE.md")


def test_tee_append_is_refused():
    assert denied(f"echo hello | tee -a {KB}/memory/CLAUDE.md")
    assert denied(f"echo hello | tee --append {KB}/memory/CLAUDE.md")


def test_sed_in_place_is_refused():
    assert denied(f"sed -i s/a/b/ {KB}/memory/notes.md")
    assert denied(f"sed --in-place s/a/b/ {KB}/memory/notes.md")


def test_dd_writing_at_an_offset_is_refused():
    assert denied(f"dd if=/tmp/x of={KB}/memory/n.md seek=200 conv=notrunc")


def test_python_append_mode_is_refused():
    assert denied(f"""python -c "open('{KB}/memory/n.md','a').write('x')" """)


def test_the_exact_command_shape_that_destroyed_the_memory_file():
    """Regression, in the user's own terms: 233 bytes of notes became zeroes."""
    assert denied(
        f"printf '%s\\n' '- Lizzy (born June 3, 2022)' >> {KB}/memory/CLAUDE.md"
    )


# --- must allow ------------------------------------------------------------


def test_truncating_redirect_into_the_kb_is_allowed():
    """A whole-file write from offset 0 is the SAFE pattern, not the hazard."""
    assert not denied(f"echo hello > {KB}/memory/CLAUDE.md")


def test_appending_in_scratch_is_allowed():
    """Scratch is an ordinary filesystem; restricting it invents the problem."""
    assert not denied("echo hello >> /work/dev_localhost/draft.md")
    assert not denied("sed -i s/a/b/ /work/dev_localhost/draft.md")


def test_staging_then_copying_is_allowed():
    """The recommended escape hatch for incremental work must not be blocked."""
    assert not denied(f"cp /work/dev_localhost/draft.md {KB}/memory/notes.md")


def test_reading_from_the_kb_is_allowed():
    assert not denied(f"grep -r tea {KB}/memory/")
    assert not denied(f"cat {KB}/memory/CLAUDE.md")


def test_bd_commands_are_untouched():
    assert not denied("bd ready --json")


# --- kb_hazard: the same list, without the mount test ----------------------
#
# Split out for scripts/kb_guard_hook.py, which enforces this rule for Claude
# Code sessions on a laptop and has to decide "is this the mount" differently.
# These pin that the split changed nothing about WHICH commands are hazardous.


def test_kb_hazard_finds_the_same_hazards_without_a_path():
    """The hazard list must not depend on the command naming the mount."""
    assert guards.kb_hazard("echo hi >> anywhere.md")
    assert guards.kb_hazard("sed -i s/a/b/ anywhere.md")
    assert guards.kb_hazard("echo hi | tee -a anywhere.md")


def test_kb_hazard_still_allows_a_truncating_write():
    assert guards.kb_hazard("echo hi > anywhere.md") is None
    assert guards.kb_hazard("cat a.md b.md > c.md") is None


def test_kb_hazard_tolerates_an_empty_command():
    assert guards.kb_hazard("") is None


def test_unsafe_kb_write_still_requires_the_mount():
    """The deployed guard's scope is unchanged: scratch stays unrestricted.

    kb_hazard is deliberately broader than unsafe_kb_write. If the two ever
    collapsed into each other, every `>>` in the agent's scratch directory
    would start being refused.
    """
    assert guards.kb_hazard("echo hi >> /work/dev_localhost/draft.md")
    assert not denied("echo hi >> /work/dev_localhost/draft.md")


# --- the hook wrapper ------------------------------------------------------


class _Turn:
    def __init__(self):
        self.guard_denials = []


def _run(tool_name: str, command: str, turn=None) -> dict:
    return asyncio.run(
        guards.kb_write_guard_for(turn)(
            {"tool_name": tool_name, "tool_input": {"command": command}},
            "tu_1",
            None,
        )
    )


def test_the_hook_denies_and_explains_the_safe_pattern():
    out = _run("Bash", f"echo x >> {KB}/memory/CLAUDE.md")
    decision = out["hookSpecificOutput"]

    assert decision["permissionDecision"] == "deny"
    # A bare refusal is what drove the last agent to invent a workaround.
    reason = decision["permissionDecisionReason"]
    assert "write it back in full" in reason
    assert "scratch" in reason


def test_the_hook_allows_anything_it_does_not_recognise():
    assert _run("Bash", "ls -la") == {}
    assert _run("Read", "irrelevant") == {}


def test_a_malformed_payload_does_not_break_the_turn():
    """A guard that throws would take down every turn it was meant to protect."""
    guard = guards.kb_write_guard_for(None)
    assert asyncio.run(guard({}, None, None)) == {}
    assert asyncio.run(guard({"tool_name": "Bash"}, None, None)) == {}


def test_a_refusal_is_recorded_as_ours_not_as_a_deployment_defect():
    """The SDK reports a hook denial through the same channel as a missing
    allowed_tools entry, and signals.py files a P1 bead for the latter. Without
    this the guard doing its job reports itself as a bug - into the ledger a
    reflection turn then reads."""
    turn = _Turn()
    _run("Bash", f"echo x >> {KB}/memory/CLAUDE.md", turn)
    assert turn.guard_denials == ["Bash"]

    quiet = _Turn()
    _run("Bash", "ls -la", quiet)
    assert quiet.guard_denials == []


# --- the deferred-work guard ----------------------------------------------
#
# Same asymmetry as above, for the same reason: a guard that fires on ordinary
# turns trains the model to work around it, so the "lets it stop" cases carry
# as much weight as the blocks.


def _user(text: str) -> dict:
    return {"message": {"role": "user", "content": text}}


def _says(text: str) -> dict:
    return {
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}
    }


def _runs(command: str) -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": command}}
            ],
        }
    }


def _tool_result() -> dict:
    """A tool result: role=user, but NOT a new turn."""
    return {
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "content": "ok"}],
        }
    }


def test_the_exact_turn_that_lost_the_work():
    """Regression for kb-3cl, in the words the agent actually used."""
    rows = [
        _user("Add a page. Separately, wiki/notes/ has no GUIDE.md - not now."),
        _runs("cat /mnt/kb/memory/AGENT_GUIDE.md"),
        _tool_result(),
        _says(
            "Done. The missing GUIDE.md is noted as a follow-up for a later session."
        ),
    ]
    assert guards.unfiled_deferral(rows) == "follow-up"


def test_filing_the_bead_satisfies_the_guard():
    rows = [
        _user("Add a page."),
        _says("I noticed wiki/notes/ has no GUIDE.md - filing that as follow-up work."),
        _runs('bd create --title="Add a GUIDE.md to wiki/notes/" --type=task'),
        _tool_result(),
        _says("Done, and filed as kb-abc."),
    ]
    assert guards.unfiled_deferral(rows) is None


def test_annotating_an_existing_bead_counts_as_filing():
    """The requirement is that the work reached the ledger, not which verb."""
    rows = [
        _user("Fix the notes page."),
        _says("The rest is follow-up work."),
        _runs("bd note kb-abc 'also needs metric conversion'"),
    ]
    assert guards.unfiled_deferral(rows) is None


def test_an_ordinary_turn_is_not_blocked():
    rows = [
        _user("What does the wiki say about tea?"),
        _says("Oolong steeps 4 minutes."),
    ]
    assert guards.unfiled_deferral(rows) is None


def test_deferral_language_from_an_earlier_turn_does_not_re_fire():
    """Otherwise one unfiled deferral would block every turn thereafter."""
    rows = [
        _user("Add a page."),
        _says("Noted as a follow-up for a later session."),
        _user("Thanks. What does the wiki say about tea?"),
        _says("Oolong steeps for four minutes."),
    ]
    assert guards.unfiled_deferral(rows) is None


def test_a_tool_result_does_not_start_a_new_turn():
    """Tool results arrive as role=user; treating one as a turn boundary would
    hide every deferral the agent made before its last tool call."""
    rows = [
        _user("Add a page."),
        _says("Adding a GUIDE.md here is follow-up work."),
        _runs("cat /mnt/kb/memory/wiki/notes/tea.md"),
        _tool_result(),
        _says("Done."),
    ]
    assert guards.unfiled_deferral(rows) == "follow-up"


def test_bare_later_is_not_enough_to_block():
    """ "later" turns up in ordinary prose ("a later version", "later in the
    file"). Blocking on it would fire on turns with nothing to file."""
    rows = [_user("Explain the format."), _says("A later version changed this.")]
    assert guards.unfiled_deferral(rows) is None


def test_the_block_names_the_phrase_and_the_command_to_run(tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(r)
            for r in [_user("Add a page."), _says("Filed as a follow-up for later.")]
        ),
        encoding="utf-8",
    )
    out = asyncio.run(
        guards.stop_guard(
            {"stop_hook_active": False, "transcript_path": str(transcript)}, None, None
        )
    )
    assert out["decision"] == "block"
    assert "follow-up" in out["reason"]
    assert "mcp__tasks__add" in out["reason"]
    # A bare "you must file it" with no escape hatch is how a model ends up
    # filing junk beads to get past the guard.
    assert "no durable work" in out["reason"]


def test_the_guard_blocks_at_most_once(tmp_path):
    """Without this it re-fires on its own re-prompt until max_turns."""
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps(_says("a follow-up for later")), encoding="utf-8")
    assert (
        asyncio.run(
            guards.stop_guard(
                {"stop_hook_active": True, "transcript_path": str(transcript)},
                None,
                None,
            )
        )
        == {}
    )


def test_an_unreadable_transcript_lets_the_turn_end(tmp_path):
    """The transcript format is a CLI internal. If it drifts, the turn still
    finishes - a stuck turn would be far worse than a missed bead."""
    assert asyncio.run(guards.stop_guard({}, None, None)) == {}
    assert (
        asyncio.run(
            guards.stop_guard(
                {"transcript_path": str(tmp_path / "nope.jsonl")}, None, None
            )
        )
        == {}
    )


def test_a_half_written_final_line_is_skipped(tmp_path):
    """The CLI appends to this file while we read it."""
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        json.dumps(_says("a follow-up for later")) + '\n{"partial": ',
        encoding="utf-8",
    )
    out = asyncio.run(
        guards.stop_guard({"transcript_path": str(transcript)}, None, None)
    )
    assert out["decision"] == "block"


# --- a second opinion on the regex ------------------------------------------
#
# `_DEFERRAL` matches words, so it fires on "that was the follow-up you asked
# for". When it has fired, the reply is put to Jev (app/decide.py) as one
# yes/no question. The asymmetry is what these tests are for: the block is
# cleared only on a confident "no", only when the purpose is enforced, and
# every other answer - including none - blocks exactly as before. Wrongly
# clearing loses work from the ledger; wrongly blocking costs one round.


def _jev_config(*, enforce=(), purposes=("reflect", "search", "deferral")):
    return types.SimpleNamespace(
        typesafe_api_key="k",
        jev_model="jev-1.14.0",
        jev_purposes=list(purposes),
        jev_enforce=list(enforce),
    )


class _DecisionStore:
    def __init__(self):
        self.decisions = []
        self.outcomes = {}

    async def record_decision(self, decision_id, purpose, *args, **kwargs):
        self.decisions.append(
            {"id": decision_id, "purpose": purpose, "verdict": args[-1], **kwargs}
        )

    async def set_decision_outcome(self, decision_id, outcome):
        self.outcomes[decision_id] = outcome

    async def reflect_skips_since_reflection(self):
        return 0


@pytest.fixture
def decisions():
    store = _DecisionStore()
    decide.attach_store(store)
    guards._pending_deferrals.clear()
    yield store
    decide.attach_store(None)
    guards._pending_deferrals.clear()


def _left_undone(monkeypatch, probability):
    """Make Jev answer the deferral question; None makes the call fail."""
    asked = []

    async def fake_ask(state, questions, *, purpose, **_bounds):
        asked.append((state, questions, purpose))
        if probability is None:
            return None
        return decide.Answers(
            model="jev-1.14.0",
            input_tokens=80,
            answers={"left_undone": {"noul": probability}},
        )

    monkeypatch.setattr(decide, "ask", fake_ask)
    return asked


FALSE_ALARM = [
    _user("Fix the links."),
    _says("That was the follow-up you asked for: all three links are fixed."),
]


def _stop(tmp_path, rows, *, reentry=False, session="s1"):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    async def run():
        out = await guards.stop_guard(
            {
                "stop_hook_active": reentry,
                "transcript_path": str(transcript),
                "session_id": session,
            },
            None,
            None,
        )
        # Shadow mode asks on a detached task; let it finish before asserting.
        await asyncio.gather(*turns._background)
        return out

    return asyncio.run(run())


def test_the_false_alarm_fixture_really_trips_the_regex():
    """Otherwise every "it was cleared" test below passes for the wrong reason."""
    assert guards.unfiled_deferral(FALSE_ALARM) == "follow-up"


def test_with_the_purpose_off_a_regex_hit_blocks_and_nothing_is_asked(
    monkeypatch, tmp_path, decisions
):
    asked = _left_undone(monkeypatch, 0.01)

    assert _stop(tmp_path, FALSE_ALARM)["decision"] == "block"
    assert asked == []
    assert decisions.decisions == []


def test_shadow_mode_blocks_as_before_and_logs_what_jev_would_do(
    monkeypatch, tmp_path, decisions
):
    monkeypatch.setattr(decide, "config", _jev_config())
    _left_undone(monkeypatch, 0.01)

    assert _stop(tmp_path, FALSE_ALARM)["decision"] == "block"
    (logged,) = decisions.decisions
    assert logged["purpose"] == "deferral"
    assert logged["verdict"] == "clear"
    assert logged["acted"] is False


def test_enforce_mode_clears_a_confident_false_alarm(monkeypatch, tmp_path, decisions):
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))
    asked = _left_undone(monkeypatch, 0.05)

    assert _stop(tmp_path, FALSE_ALARM) == {}
    assert decisions.decisions[0]["acted"] is True
    # The agent's own reply is the state, and it is the only thing sent.
    ((state, questions, purpose),) = asked
    assert state == "That was the follow-up you asked for: all three links are fixed."
    assert (list(questions), purpose) == (["left_undone"], "deferral")


@pytest.mark.parametrize("probability", [0.21, 0.5, 0.95])
def test_anything_short_of_a_confident_no_still_blocks(
    monkeypatch, tmp_path, decisions, probability
):
    """0.5 is "not sure", and not sure is not grounds to drop work."""
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))
    _left_undone(monkeypatch, probability)

    assert _stop(tmp_path, FALSE_ALARM)["decision"] == "block"
    assert decisions.decisions[0]["verdict"] == "block"
    assert decisions.decisions[0]["acted"] is False


def test_no_answer_blocks_even_when_enforcing(monkeypatch, tmp_path, decisions):
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))
    _left_undone(monkeypatch, None)

    assert _stop(tmp_path, FALSE_ALARM)["decision"] == "block"
    assert decisions.decisions == []


def test_a_second_opinion_that_raises_blocks(monkeypatch, tmp_path, decisions):
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))

    async def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(decide, "ask", boom)

    assert _stop(tmp_path, FALSE_ALARM)["decision"] == "block"


def test_a_turn_the_regex_did_not_flag_is_never_sent(monkeypatch, tmp_path, decisions):
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))
    asked = _left_undone(monkeypatch, 0.9)

    rows = [_user("What about tea?"), _says("Oolong steeps 4 minutes.")]
    assert _stop(tmp_path, rows) == {}
    assert asked == []


def test_a_short_reply_is_sent_whole(monkeypatch, tmp_path, decisions):
    monkeypatch.setattr(decide, "config", _jev_config())
    asked = _left_undone(monkeypatch, 0.9)

    _stop(tmp_path, FALSE_ALARM)

    assert asked[0][0] == FALSE_ALARM[1]["message"]["content"][0]["text"]


DEFERS = "I'll leave the index rebuild as a follow-up for a later session."


@pytest.mark.parametrize(
    "reply",
    [
        DEFERS + " " + "x" * 9000,  # the deferral, then a long tail
        "x" * 9000 + " " + DEFERS,
        "x" * 5000 + " " + DEFERS + " " + "x" * 5000,
    ],
    ids=["at-the-start", "at-the-end", "in-the-middle"],
)
def test_a_long_reply_is_cut_down_to_the_text_around_the_phrase(reply):
    """The regex reads the whole reply, so what Jev is shown must contain what
    the regex found. Sending only the end let a real deferral followed by
    4,000 characters of narration be judged on the narration alone."""
    excerpt = guards.deferral_excerpt(reply)

    assert excerpt is not None
    assert DEFERS in excerpt
    assert len(excerpt) <= guards._DEFERRAL_REPLY_CHARS


def test_every_phrase_is_shown_not_just_the_first():
    """A false alarm early in a reply must not be the only thing judged when a
    real deferral follows it."""
    reply = (
        "That was the follow-up you asked for. "
        + "x" * 9000
        + " The broken links are left for a later session."
    )

    excerpt = guards.deferral_excerpt(reply)

    assert excerpt is not None
    assert "follow-up you asked for" in excerpt
    assert "left for a later session" in excerpt
    assert "[...]" in excerpt


def test_phrases_that_cannot_all_be_shown_are_not_put_to_jev_at_all(
    monkeypatch, tmp_path, decisions
):
    """A partial view may not clear a block, so it is not asked for one."""
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))
    asked = _left_undone(monkeypatch, 0.01)
    reply = ("Noted as a follow-up. " + "x" * 2000 + " ") * 6

    assert guards.deferral_excerpt(reply) is None
    assert _stop(tmp_path, [_user("Go."), _says(reply)])["decision"] == "block"
    assert asked == []


def test_a_real_deferral_buried_under_narration_is_still_what_jev_reads(
    monkeypatch, tmp_path, decisions
):
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))
    asked = _left_undone(monkeypatch, 0.9)

    rows = [_user("Go."), _says(DEFERS + " " + "x" * 9000)]

    assert _stop(tmp_path, rows)["decision"] == "block"
    assert DEFERS in asked[0][0]


def test_the_logged_decision_holds_no_piece_of_the_reply(
    monkeypatch, tmp_path, decisions
):
    monkeypatch.setattr(decide, "config", _jev_config())
    _left_undone(monkeypatch, 0.6)

    _stop(tmp_path, FALSE_ALARM)

    (logged,) = decisions.decisions
    assert logged["detail"] == {"left_undone": 0.6}


def test_a_block_whose_turn_never_came_back_is_not_labelled_by_the_next_one(
    monkeypatch, tmp_path, decisions
):
    """Stopped or timed out between the block and the re-entry: that block's
    label is unknowable, and must not be taken from a later turn's round."""
    monkeypatch.setattr(decide, "config", _jev_config())
    _left_undone(monkeypatch, 0.6)

    _stop(tmp_path, FALSE_ALARM)  # blocked; the turn is then cancelled
    monkeypatch.setattr(decide, "config", _jev_config(purposes=[]))
    _stop(tmp_path, FALSE_ALARM)  # a later turn on the same session blocks
    _stop(tmp_path, [*FALSE_ALARM, _says("Nothing to file.")], reentry=True)

    assert decisions.outcomes == {}
    assert guards._pending_deferrals == {}


def test_an_answer_slower_than_the_forced_round_is_still_labelled(
    monkeypatch, tmp_path, decisions
):
    """The pending entry is made when the block is, not when Jev answers, so a
    re-entry that beats the answer waits for it, not past it."""
    monkeypatch.setattr(decide, "config", _jev_config())
    release = asyncio.Event()

    async def slow_ask(state, questions, *, purpose, **_bounds):
        await release.wait()
        return decide.Answers(
            model="jev-1.14.0",
            input_tokens=80,
            answers={"left_undone": {"noul": 0.6}},
        )

    monkeypatch.setattr(decide, "ask", slow_ask)
    transcript = tmp_path / "t.jsonl"

    async def stop(rows, *, reentry):
        transcript.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        return await guards.stop_guard(
            {
                "stop_hook_active": reentry,
                "transcript_path": str(transcript),
                "session_id": "s1",
            },
            None,
            None,
        )

    async def run():
        assert (await stop(FALSE_ALARM, reentry=False))["decision"] == "block"
        forced = [*FALSE_ALARM, _says("Nothing durable was deferred.")]
        assert await stop(forced, reentry=True) == {}  # Jev has not answered
        release.set()
        await asyncio.gather(*turns._background)

    asyncio.run(run())

    (logged,) = decisions.decisions
    assert decisions.outcomes == {logged["id"]: {"result": "nothing_filed"}}


@pytest.mark.parametrize(
    ("forced_round", "expected"),
    [
        ([_runs("bd create --title='Fix the rest' --type=task")], "filed"),
        ([_says("Nothing durable was deferred.")], "nothing_filed"),
    ],
)
def test_the_forced_round_says_whether_the_block_was_right(
    monkeypatch, tmp_path, decisions, forced_round, expected
):
    """The free label: did the round the block cost produce a bead?"""
    monkeypatch.setattr(decide, "config", _jev_config())
    _left_undone(monkeypatch, 0.6)

    assert _stop(tmp_path, FALSE_ALARM)["decision"] == "block"
    assert _stop(tmp_path, [*FALSE_ALARM, *forced_round], reentry=True) == {}

    (logged,) = decisions.decisions
    assert decisions.outcomes == {logged["id"]: {"result": expected}}


def test_a_block_cleared_by_jev_has_no_forced_round_to_label(
    monkeypatch, tmp_path, decisions
):
    monkeypatch.setattr(decide, "config", _jev_config(enforce=["deferral"]))
    _left_undone(monkeypatch, 0.05)

    _stop(tmp_path, FALSE_ALARM)

    assert guards._pending_deferrals == {}


def test_another_sessions_re_entry_does_not_settle_this_one(
    monkeypatch, tmp_path, decisions
):
    monkeypatch.setattr(decide, "config", _jev_config())
    _left_undone(monkeypatch, 0.6)

    _stop(tmp_path, FALSE_ALARM, session="s1")
    _stop(tmp_path, FALSE_ALARM, reentry=True, session="s2")

    assert decisions.outcomes == {}


# --- the reflection guard ---------------------------------------------------
#
# The failure it exists for was found by a human reading a transcript: a
# reflection turn reviewed two dozen signal beads, noticed a pattern that only
# ever happened on turns where no skill was loaded, correctly concluded no
# skill edit could fix it, and stopped - losing a finding nothing else in the
# system can make.


class _ReflectionTurn:
    """Just the attribute the guard reads off a real Turn."""

    def __init__(self, *, guide_gap_filed: bool = False) -> None:
        self.guide_gap_filed = guide_gap_filed


def _reflection_stop(tmp_path, rows, *, failures: int, turn=None) -> dict:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(r) for r in rows) or "{}", encoding="utf-8"
    )
    guard = guards.reflection_stop_guard(turn or _ReflectionTurn(), failures)
    return asyncio.run(
        guard(
            {"stop_hook_active": False, "transcript_path": str(transcript)}, None, None
        )
    )


def test_no_evidence_of_skill_less_failures_disarms_the_guard(tmp_path):
    """The common case in a healthy deployment: it must stay out of the way."""
    rows = [_user("[reflection]"), _says("No skill change is warranted.")]
    assert _reflection_stop(tmp_path, rows, failures=0) == {}


def test_skill_less_failures_left_unclassified_are_blocked_once(tmp_path):
    rows = [_user("[reflection]"), _says("No skill change is warranted.")]
    out = _reflection_stop(tmp_path, rows, failures=6)
    assert out["decision"] == "block"
    assert "6 failed turn(s)" in out["reason"]
    assert "guide-gap" in out["reason"]
    assert "AGENT_GUIDE.md" in out["reason"]
    # Same escape hatch as the deferred-work guard: "nowhere" is a real answer,
    # and a guard with no way past it teaches the model to file junk.
    assert "nobody's guidance to fix" in out["reason"]


def test_filing_one_by_hand_satisfies_the_guard(tmp_path):
    rows = [
        _user("[reflection]"),
        _says("No skill could have intercepted this."),
        _runs(
            'bd create --title="Say not to shell out for KB writes" --labels guide-gap'
        ),
    ]
    assert _reflection_stop(tmp_path, rows, failures=6) == {}


def test_a_bead_the_evolution_guard_filed_satisfies_it_too(tmp_path):
    """That filing runs as a subprocess, not a tool call, so the transcript
    cannot show it. Without this the agent would be asked for a second bead
    reporting what one already reports."""
    rows = [_user("[reflection]"), _says("Refused, and already filed.")]
    turn = _ReflectionTurn(guide_gap_filed=True)
    assert _reflection_stop(tmp_path, rows, failures=6, turn=turn) == {}


def test_the_reflection_guard_blocks_at_most_once():
    """A Stop hook that fires on its own re-prompt loops until max_turns."""
    guard = guards.reflection_stop_guard(_ReflectionTurn(), 6)
    out = asyncio.run(guard({"stop_hook_active": True}, None, None))
    assert out == {}


def test_a_broken_reflection_guard_lets_the_turn_end():
    """ADR 0007: a guard that raises takes down the turn it was protecting."""
    guard = guards.reflection_stop_guard(_ReflectionTurn(), 6)
    out = asyncio.run(guard({"transcript_path": object()}, None, None))
    assert out == {}


# --- the workspace guard ---------------------------------------------------
#
# The mount is the whole database. These pin the one rule: a file edit may
# land in `memory/` or outside the mount, and nowhere else under it.


def _edit(tool: str, path: str, turn=None) -> dict:
    hook = guards.workspace_guard_for(turn)
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    payload = {"tool_name": tool, "tool_input": {key: path}}
    return asyncio.run(hook(payload, None, None))


def _refused(result: dict) -> bool:
    return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize(
    "path",
    [
        f"{KB}/kb_chunks/00000000-0000-0000-0000-000000000001,0/content.txt",
        f"{KB}/tasks/kb-new.json",
        f"{KB}/kb_chunks/.delete/sql",
        f"{KB}/kb_chunks/.delete/.commit",
        f"{KB}/.schemas/app/tasks/t1/title.txt",
        f"{KB}/.build/other",
        f"{KB}/memory/../kb_chunks/.delete/sql",
        f"{KB}/memoryx/page.md",
        f"{KB}",
        f"/{KB}/kb_chunks/.delete/sql",
        f"{KB}/memory/.delete/sql",
        f"{KB}/memory/.delete/.commit",
        f"{KB}/memory/wiki/../.delete/sql",
    ],
)
def test_an_edit_in_the_mount_but_outside_the_workspace_is_refused(path):
    assert _refused(_edit("Write", path))


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit", "NotebookEdit"])
def test_every_file_editing_tool_is_covered(tool):
    assert _refused(_edit(tool, f"{KB}/kb_chunks/.delete/sql"))


@pytest.mark.parametrize(
    "path",
    [
        f"{KB}/memory/wiki/page.md",
        f"{KB}/memory/AGENT_GUIDE.md",
        f"{KB}/memory",
        f"{KB}/memory/wiki/.delete-notes.md",
        f"{KB}/memory/wiki/.delete/page.md",
        f"{config.work_dir}/someone/notes.md",
        "notes.md",
        "uploads/t1/file.csv",
        "/srv/elsewhere/x",
        "",
    ],
)
def test_the_workspace_and_everything_outside_the_mount_are_allowed(path):
    assert _edit("Write", path) == {}


def test_a_relative_path_that_climbs_into_the_mount_is_refused():
    depth = len([p for p in config.work_dir.split("/") if p]) + 1
    climb = "../" * depth + KB.lstrip("/") + "/kb_chunks/.delete/sql"
    assert _refused(_edit("Write", climb))


def test_reads_are_never_this_guards_business():
    assert _edit("Read", f"{KB}/kb_chunks/.delete/sql") == {}
    assert _edit("Bash", f"{KB}/kb_chunks/.delete/sql") == {}


def test_a_workspace_refusal_is_recorded_as_a_guard_denial_and_names_the_path():
    turn = types.SimpleNamespace(guard_denials=[])
    result = _edit("Edit", f"{KB}/tasks/kb-abc/status.txt", turn)
    assert turn.guard_denials == ["Edit"]
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert f"{KB}/tasks/kb-abc/status.txt" in reason
    assert f"{KB}/memory/" in reason


def test_a_broken_workspace_guard_fails_open(monkeypatch):
    def boom(_path):
        raise RuntimeError

    monkeypatch.setattr(guards, "outside_workspace", boom)
    assert _edit("Write", f"{KB}/tasks/x.json") == {}
