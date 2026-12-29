"""Every turn starts at a set effort, and Jev may raise a conversation once.

The level is explicit (AGENT_EFFORT, medium) rather than the CLI's per-model
default, which was measured to differ by model. The `effort` decision purpose
asks one question about the request and can only raise: a wrong raise costs
money, a wrong drop costs a skipped check in a turn that still ends `ok`. A
raise sticks to the conversation, since a level that moved every turn could
re-bill the cached history every turn.

No test here reaches TypeSafe or the CLI. Whether Jev's answers are any good
is what `jev_decisions` is for; nothing in this file measures it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import types

import pytest

from app import agent, decide
from app.config import JEV_PURPOSES, Config
from app.conversations import Conversation
from app.turns import Turn, TurnState


def _config(*, enforce=(), effort="medium", purposes=JEV_PURPOSES):
    return types.SimpleNamespace(
        typesafe_api_key="k",
        jev_model="jev-1.14.0",
        jev_purposes=list(purposes),
        jev_enforce=list(enforce),
        agent_effort=effort,
    )


class _Store:
    def __init__(self):
        self.decisions = []
        self.outcomes = {}

    async def record_decision(self, decision_id, purpose, *args, **kwargs):
        baseline, verdict = args[-2], args[-1]
        self.decisions.append(
            {"id": decision_id, "baseline": baseline, "verdict": verdict, **kwargs}
        )

    async def set_decision_outcome(self, decision_id, outcome):
        self.outcomes[decision_id] = outcome


@pytest.fixture
def jev(monkeypatch):
    """Wire a fake Jev: `jev.answer` is the probability, None for no answer."""
    state = types.SimpleNamespace(
        answer=0.9, asked=[], store=_Store(), conv=Conversation(id="c1")
    )

    async def fake_ask(sent, questions, *, purpose, **_bounds):
        state.asked.append((sent, set(questions), purpose))
        if state.answer is None:
            return None
        return decide.Answers(
            model="jev-1.14.0",
            input_tokens=120,
            answers={"needs_depth": {"noul": state.answer}},
        )

    def use(**kwargs):
        cfg = _config(**kwargs)
        monkeypatch.setattr(agent, "config", cfg)
        monkeypatch.setattr(decide, "config", cfg)

    monkeypatch.setattr(decide, "ask", fake_ask)
    monkeypatch.setattr(
        agent.conversations, "get", lambda _id: state.conv, raising=True
    )
    decide.attach_store(state.store)
    state.use = use
    use()
    yield state
    decide.attach_store(None)


def _turn(conversation: str | None = "c1") -> Turn:
    return Turn(id="t1", user_email="dev@localhost", conversation_id=conversation)


async def _decide(turn, asked="merge the three boiler pages into one"):
    level = await agent._effort_for(turn, asked)
    await agent._settle_effort(turn)
    return level


# --- the defaults -------------------------------------------------------------


def test_the_default_is_medium_and_validates():
    cfg = Config()

    assert cfg.agent_effort == "medium"
    assert not [p for p in cfg.validate() if "AGENT_EFFORT" in p]


def test_a_level_the_cli_would_refuse_is_reported_at_startup():
    cfg = dataclasses.replace(Config(), agent_effort="extreme")

    assert any("AGENT_EFFORT" in p for p in cfg.validate())


def test_an_empty_level_leaves_the_choice_to_the_cli(jev):
    jev.use(effort="")

    assert agent._effort_level(None) is None
    assert asyncio.run(_decide(_turn())) is None
    assert jev.asked == []


def test_a_chosen_level_wins_over_the_configured_one(jev):
    assert agent._effort_level(None) == "medium"
    assert agent._effort_level("high") == "high"


# --- asked is not acted -------------------------------------------------------


def test_in_shadow_the_turn_runs_at_the_configured_level_and_the_answer_is_logged(
    jev,
):
    turn = _turn()
    turn.state, turn.effort, turn.tool_calls = TurnState.DONE, "medium", 11

    level = asyncio.run(_decide(turn))

    assert level is None  # _options falls back to AGENT_EFFORT
    (decision,) = jev.store.decisions
    assert (decision["baseline"], decision["verdict"]) == ("medium", "high")
    assert decision["acted"] is False
    assert jev.store.outcomes[decision["id"]]["result"] == "long"
    assert jev.store.outcomes[decision["id"]]["ran_at"] == "medium"


def test_only_the_start_of_the_request_is_sent_and_none_of_it_is_logged(jev):
    request = "reorganise " + "the garden notes " * 80

    asyncio.run(_decide(_turn(), request))

    ((sent, questions, purpose),) = jev.asked
    assert purpose == "effort"
    assert questions == {"needs_depth"}
    assert len(sent) < 700
    (decision,) = jev.store.decisions
    assert decision["detail"] == {"needs_depth": 0.9}


def test_with_the_purpose_off_nothing_is_asked(jev):
    jev.use(purposes=("reflect", "search", "deferral"))

    assert asyncio.run(_decide(_turn())) is None
    assert jev.asked == []


def test_a_decision_on_a_plan_or_a_card_is_not_asked_about(jev):
    """Its message is one line; the work is in a note Jev is never sent."""
    jev.use(enforce=("effort",))
    turn = _turn()
    turn.decides = True

    assert asyncio.run(_decide(turn, "Approved the plan “Merge the pages”.")) is None
    assert jev.asked == []


def test_a_turn_outside_a_conversation_is_not_asked_about(jev):
    """An `/mcp` prompt is the caller's material, not a typed request."""
    jev.use(enforce=("effort",))
    turn = _turn(None)

    assert asyncio.run(_decide(turn, "Ingest the following material: ...")) is None
    assert jev.asked == []


def test_an_empty_request_is_not_asked_about(jev):
    assert asyncio.run(_decide(_turn(), "  ")) is None
    assert jev.asked == []


# --- enforcing ----------------------------------------------------------------


def test_enforcing_raises_the_turn_and_the_conversation_stays_raised(jev):
    jev.use(enforce=("effort",))
    jev.conv = Conversation(id="c1")

    assert asyncio.run(_decide(_turn())) == "high"
    assert jev.conv.effort == "high"
    assert jev.store.decisions[0]["acted"] is True

    # The next turn is not asked: one raise is one cache miss at most, and a
    # level that could move back would be one per turn.
    jev.answer = 0.0
    assert asyncio.run(_decide(_turn(), "thanks")) == "high"
    assert len(jev.asked) == 1


def test_an_answer_of_stay_changes_nothing_and_is_asked_again_next_turn(jev):
    jev.use(enforce=("effort",))
    jev.conv = Conversation(id="c1")
    jev.answer = 0.2

    assert asyncio.run(_decide(_turn(), "what day is bin day?")) is None
    assert jev.conv.effort is None
    assert jev.store.decisions[0]["acted"] is False

    assert asyncio.run(_decide(_turn())) is None
    assert len(jev.asked) == 2


def test_not_sure_does_not_raise(jev):
    jev.use(enforce=("effort",))
    jev.answer = 0.69

    assert asyncio.run(_decide(_turn())) is None


def test_no_answer_runs_at_the_configured_level(jev):
    jev.use(enforce=("effort",))
    jev.answer = None

    assert asyncio.run(_decide(_turn())) is None
    assert jev.store.decisions == []


def test_jev_is_never_asked_to_lower_a_level(jev):
    jev.use(enforce=("effort",), effort="high")
    jev.answer = 0.0

    assert asyncio.run(_decide(_turn())) is None
    assert jev.asked == []


def test_a_broken_question_does_not_cost_the_turn(jev, monkeypatch):
    jev.use(enforce=("effort",))

    async def boom(*_a, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr(decide, "ask", boom)

    assert asyncio.run(_decide(_turn())) is None


# --- what the turn turned out to be -------------------------------------------


@pytest.mark.parametrize(
    ("state", "reason", "failed", "calls", "label"),
    [
        (TurnState.DONE, None, False, 2, "short"),
        (TurnState.DONE, None, False, 8, "long"),
        # What the CLI reports for a clean run: the ordinary ending.
        (TurnState.DONE, "completed", False, 2, "short"),
        (TurnState.DONE, "completed", False, 12, "long"),
        (TurnState.ERROR, None, False, 12, "did_not_finish"),
        (TurnState.DONE, "stopped", False, 12, "did_not_finish"),
        # An earlier run of the turn ran out of rounds; the last completed.
        (TurnState.DONE, "completed", True, 12, "did_not_finish"),
    ],
)
def test_the_outcome_label_comes_from_facts_the_turn_already_holds(
    state, reason, failed, calls, label
):
    turn = _turn()
    turn.state, turn.terminal_reason, turn.tool_calls = state, reason, calls
    turn.run_failed = failed

    assert agent.effort_outcome(turn) == label
