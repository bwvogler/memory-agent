"""Flagging a turn, and telling the conversation what happened after it.

A reply that is wrong but writes nothing filed no signal at all - Revert had
nothing to roll back - and a signal that WAS filed, and the reflection it
started, both happened after `turn_done` had streamed, so the chat never said.
These pin the three halves: the flag files evidence and hands its note to the
reflection, the conversation is told each step, and what the reflection did
survives in a form a later visit can replay.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app import agent, evolve, main, signals
from app.auth import Identity
from app.turns import Event, Registry, Turn, TurnState

# --- the link rule the agent is given ------------------------------------------


def test_the_link_rule_no_longer_contradicts_itself():
    """'The exact path from your tool call' is absolute; 'no leading slash'
    then forced a guess, and `memory/wiki/..` resolved to memory/memory/.."""
    prompt = agent._system_prompt_append()
    root = str(agent.kb.workspace_root())
    assert "exact path you used in your tool call" not in prompt
    assert f"RELATIVE to `{root}`" in prompt
    assert "[soup](wiki/recipes/soup.md)" in prompt


# --- the flag's evidence -------------------------------------------------------


def _turn(**kwargs) -> Turn:
    turn = Turn(id="t1", user_email="brian@e.com")
    turn.actor_email = "brian@e.com"
    turn.prompt = "Is there a file for summer school breaks?"
    turn.state = TurnState.DONE
    for key, value in kwargs.items():
        setattr(turn, key, value)
    return turn


class _Store:
    def __init__(self):
        self.marked: list[tuple[str, str]] = []

    async def mark_turn_outcome(self, turn_id, outcome) -> None:
        self.marked.append((turn_id, outcome))

    async def record_turn_outcome(self, *args, **kwargs) -> None:
        pass

    async def skill_signal_summary(self) -> list[dict]:
        return []

    async def turn_totals(self) -> dict:
        return {}

    async def no_skill_totals(self) -> dict:
        return {}


@pytest.fixture
def beads(monkeypatch):
    filed: list[dict] = []

    async def fake_create_bead(user_slug, title, **kwargs):
        filed.append({"title": title, **kwargs})
        return f"kb-{len(filed)}"

    async def must_not_dedupe(*_a, **_k):
        msg = "a flag is never deduped"
        raise AssertionError(msg)

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", must_not_dedupe)
    store = _Store()
    signals.attach_store(store)
    yield filed, store
    signals.attach_store(None)


def test_a_flag_files_deferred_evidence_carrying_the_note_and_the_reply(beads):
    filed, store = beads
    turn = _turn()
    bead = asyncio.run(
        signals.on_flag(
            turn, "brian", "should have been a link", "It's at wiki/x.md", "Brian"
        )
    )
    assert bead == "kb-1"
    (only,) = filed
    assert only["status"] == "deferred"
    assert signals.FLAG_LABEL in only["labels"]
    assert signals.SIGNAL_LABEL in only["labels"]
    assert "Flagged by Brian: should have been a link" in only["description"]
    assert "It's at wiki/x.md" in only["description"]
    assert turn.prompt in only["description"]
    assert store.marked == [("t1", signals.OUTCOME_FLAGGED)]


def test_two_flags_are_two_beads(beads):
    filed, _ = beads
    turn = _turn()
    asyncio.run(signals.on_flag(turn, "brian", "one", "", "Brian"))
    asyncio.run(signals.on_flag(turn, "brian", "two", "", "Brian"))
    assert len(filed) == 2


def test_a_flag_does_not_overwrite_a_revert(beads):
    """A revert is the stronger label: it carries what was rolled back."""
    _, store = beads
    turn = _turn(human_label=signals.OUTCOME_REVERTED)
    asyncio.run(signals.on_flag(turn, "brian", "also wrong", "", "Brian"))
    assert store.marked == []


# --- the note reaches the reflection -------------------------------------------


def test_the_reflection_prompt_leads_with_what_started_it():
    detail = "Flagged by Brian: the link {did not} work"
    prompt = evolve.reflection_prompt("Turns recorded: 3", detail)
    assert "--- This reflection was started by ---" in prompt
    # Appended, never .format()ted - a note with braces must survive intact.
    assert detail in prompt
    assert prompt.index("Turns recorded: 3") < prompt.index(detail)


def test_without_a_trigger_the_prompt_is_unchanged():
    assert evolve.reflection_prompt("x") == evolve.reflection_prompt("x", "")
    assert "started by" not in evolve.reflection_prompt("x")


# --- the conversation is told -------------------------------------------------


@pytest.fixture
def announced(monkeypatch):
    said: list[tuple[str, str, dict]] = []

    async def fake_announce(conversation_id, kind, **payload):
        said.append((conversation_id, kind, payload))

    monkeypatch.setattr(agent, "announce", fake_announce)
    return said


def test_a_busy_instance_says_the_reflection_was_skipped(monkeypatch, announced):
    reg = Registry()
    reg.begin(user_email="someone@e.com")  # holds the instance
    monkeypatch.setattr(agent, "registry", reg)
    started = asyncio.run(
        agent.maybe_reflect("brian", trigger="signal kb-1", origin=("c1", "t1"))
    )
    assert started is None
    ((conv, kind, payload),) = announced
    assert (conv, kind, payload["state"], payload["turn_id"]) == (
        "c1",
        "reflection",
        "skipped",
        "t1",
    )


def test_a_started_reflection_is_announced_and_never_joins_the_conversation(
    monkeypatch, announced
):
    """conversation_id would make post_message inject the next message into
    the reflection, as the conversation's running turn."""
    reg = Registry()
    monkeypatch.setattr(agent, "registry", reg)
    ran: list[tuple] = []

    async def fake_run(turn, user_slug, trigger, trigger_detail=""):
        ran.append((turn, trigger_detail))

    monkeypatch.setattr(agent, "run_reflection", fake_run)

    async def go():
        rid = await agent.maybe_reflect(
            "brian",
            trigger="signal kb-1",
            origin=("c1", "t1"),
            trigger_detail="Flagged by Brian: x",
        )
        await asyncio.sleep(0)
        return rid

    rid = asyncio.run(go())
    reflection = reg.get(rid) if rid else None
    assert reflection is not None
    assert reflection.conversation_id is None
    assert reflection.origin == ("c1", "t1")
    assert ran == [(reflection, "Flagged by Brian: x")]
    ((_, kind, payload),) = announced
    assert (kind, payload["state"], payload["reflection_id"]) == (
        "reflection",
        "started",
        rid,
    )


def test_a_manual_reflection_announces_nothing(monkeypatch, announced):
    reg = Registry()
    reg.begin(user_email="someone@e.com")
    monkeypatch.setattr(agent, "registry", reg)
    asyncio.run(agent.maybe_reflect("brian", trigger="manual"))
    assert announced == []


def test_a_finished_reflection_reports_its_result_to_the_turn(monkeypatch, announced):
    async def no_signals(_turn, _slug):
        return []

    async def boom(*_a, **_k):
        msg = "no git"
        raise FileNotFoundError(msg)

    monkeypatch.setattr(agent.signals, "record_turn", no_signals)
    monkeypatch.setattr(agent.kb, "create_savepoint", boom)
    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)
    turn.origin = ("c1", "t1")
    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "test"), timeout=5))
    ((conv, kind, payload),) = announced
    assert (conv, kind, payload["turn_id"], payload["state"]) == (
        "c1",
        "reflection",
        "t1",
        "failed",
    )
    assert "no git" in payload["error"]
    assert set(payload["trace"]) == {"steps", "text", "truncated"}


# --- the trace that outlives the reflection -------------------------------------


def _events(*pairs) -> list[Event]:
    return [Event(seq=i + 1, kind=k, data=d) for i, (k, d) in enumerate(pairs)]


def _tool(kind, **payload):
    return (kind, json.dumps(payload))


def test_the_trace_pairs_each_call_with_its_result():
    turn = Turn(id="r1", user_email="reflection@a")
    turn.events = _events(
        ("text_delta", "Reading the "),
        ("text_delta", "evidence."),
        _tool("tool_use", id="a", name="Bash", detail=""),
        _tool("tool_use", id="a", name="Bash", detail="bd list --label signal"),
        _tool("tool_result", id="a", name="Bash", ok=True, detail="[...]"),
        _tool("tool_use", id="b", name="Write", detail="skills/ingest/SKILL.md"),
        _tool("tool_result", id="b", name="Write", ok=False, detail="refused"),
        ("text", "Reading the evidence."),  # the fallback repeating the deltas
    )
    trace = agent.reflection_trace(turn)
    assert trace["text"] == "Reading the evidence."
    assert trace["steps"] == [
        {"name": "Bash", "detail": "bd list --label signal", "ok": True},
        {
            "name": "Write",
            "detail": "skills/ingest/SKILL.md",
            "ok": False,
            "error": "refused",
        },
    ]
    assert trace["truncated"] is False


def test_an_overlong_trace_drops_the_oldest_steps_and_says_so():
    turn = Turn(id="r1", user_email="reflection@a")
    turn.events = _events(
        *(
            _tool("tool_use", id=f"t{i}", name="Read", detail=f"{i}-" + "x" * 200)
            for i in range(100)
        )
    )
    trace = agent.reflection_trace(turn)
    assert trace["truncated"] is True
    assert len(json.dumps(trace)) < agent.TRACE_MAX_CHARS + 500
    assert trace["steps"][-1]["detail"].startswith("99-")


# --- the route -----------------------------------------------------------------


class _Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


ME = Identity(email="brian@e.com", subject="s")


@pytest.fixture
def route(monkeypatch, beads, announced):
    reg = Registry()
    monkeypatch.setattr(main, "registry", reg)
    reflected: list[tuple] = []

    async def fake_reflect_on(turn, user_slug, filed, trigger_detail=""):
        reflected.append((turn.id, filed, trigger_detail))

    monkeypatch.setattr(main.agent, "reflect_on", fake_reflect_on)
    return reg, reflected


def _flag(turn_id, body):
    async def go():
        result = await main.flag_turn(turn_id, _Request(body), ME)  # ty: ignore[invalid-argument-type]
        await asyncio.sleep(0)  # let the detached reflection start
        return result

    return asyncio.run(go())


def test_flagging_an_unknown_turn_is_404(route):
    with pytest.raises(main.HTTPException) as err:
        _flag("nope", {"note": "x"})
    assert err.value.status_code == 404


def test_flagging_a_running_turn_is_409(route):
    reg, _ = route
    turn = reg.begin(user_email="brian@e.com")
    with pytest.raises(main.HTTPException) as err:
        _flag(turn.id, {})
    assert err.value.status_code == 409


def test_a_flag_files_a_bead_and_hands_its_note_to_a_reflection(route, announced):
    reg, reflected = route
    turn = reg.begin(user_email="brian@e.com")
    turn.prompt = "where is it?"
    turn.finish(TurnState.DONE)
    turn.events = _events(("text_delta", "It's at "), ("text_delta", "wiki/x.md"))

    result = _flag(turn.id, {"note": "that link opened nothing"})

    assert result == {"signal_bead": "kb-1"}
    ((tid, filed, detail),) = reflected
    assert (tid, filed) == (turn.id, ["kb-1"])
    assert "that link opened nothing" in detail
    assert "It's at wiki/x.md" in detail
    # Not a conversation turn, so there is nobody to tell.
    assert announced == []


def test_a_flag_on_a_conversation_turn_is_shown_to_the_household(route, announced):
    reg, _ = route
    turn = reg.begin(user_email="brian@e.com", conversation_id="c1")
    turn.finish(TurnState.DONE)

    _flag(turn.id, {"note": "wrong card"})

    ((conv, kind, payload),) = announced
    assert (conv, kind) == ("c1", "flag")
    assert payload == {
        "turn_id": turn.id,
        "by": main.display_name_for("brian@e.com"),
        "note": "wrong card",
        "bead": "kb-1",
    }


def test_an_overlong_note_is_refused_before_anything_is_filed(route, beads):
    reg, reflected = route
    filed, _ = beads
    turn = reg.begin(user_email="brian@e.com")
    turn.finish(TurnState.DONE)
    with pytest.raises(main.HTTPException) as err:
        _flag(turn.id, {"note": "x" * (signals.MAX_NOTE_CHARS + 1)})
    assert err.value.status_code == 413
    assert filed == []
    assert reflected == []
