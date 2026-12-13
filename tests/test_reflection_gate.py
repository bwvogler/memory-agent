"""The gate between a filed signal and the reflection turn it used to start.

A reflection is a cold start of up to thirty rounds on the main model, and
any new signal bead started one. agent._reflection_gate asks Jev whether this
particular failure is the kind a written instruction could have prevented.

What is pinned here, in the order docs/decisions/0022 states it:

- off, unanswered or broken, the gate says "reflect" - today's behaviour;
- in shadow mode it also says "reflect", and logs what it would have done;
- only in enforce mode does a "skip" skip, and never more than
  REFLECT_BACKSTOP times in a row, so a wrong answer delays a reflection and
  cannot lose one;
- the reflection that does run reports back whether it changed anything.

The bead is filed before the gate runs, whatever it answers - that ordering
lives in agent._run_turn and is why nothing here mentions beads.
"""

from __future__ import annotations

import asyncio
import types

import pytest

from app import agent, decide
from app.config import JEV_PURPOSES
from app.turns import Turn, TurnState

FIXABLE = (0.9, 0.1)  # instruction_fixable, transient_infra
OUTAGE = (0.1, 0.9)


def _config(*, enforce=()) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        typesafe_api_key="k",
        jev_model="jev-1.14.0",
        jev_purposes=list(JEV_PURPOSES),
        jev_enforce=list(enforce),
    )


class _Store:
    def __init__(self, skips=0):
        self.skips = skips
        self.decisions = []
        self.outcomes = {}

    async def record_decision(self, decision_id, purpose, *args, **kwargs):
        self.decisions.append(
            {"id": decision_id, "purpose": purpose, "verdict": args[-1], **kwargs}
        )

    async def set_decision_outcome(self, decision_id, outcome):
        self.outcomes[decision_id] = outcome

    async def reflect_skips_since_reflection(self):
        if self.skips is None:
            raise RuntimeError("session store is down")
        return self.skips


def _attach(skips=0) -> _Store:
    store = _Store(skips)
    decide.attach_store(store)
    return store


@pytest.fixture(autouse=True)
def _detach():
    yield
    decide.attach_store(None)


def _jev(monkeypatch, answer):
    """Make decide.ask return `(fixable, transient)`, or None for no answer."""
    asked = []

    async def fake_ask(state, questions, *, purpose, **_bounds):
        asked.append((state, questions, purpose))
        if answer is None:
            return None
        fixable, transient = answer
        return decide.Answers(
            model="jev-1.14.0",
            input_tokens=300,
            answers={
                "instruction_fixable": {"noul": fixable},
                "transient_infra": {"noul": transient},
            },
        )

    monkeypatch.setattr(decide, "ask", fake_ask)
    return asked


def _turn() -> Turn:
    turn = Turn(id="t1", user_email="dev@localhost")
    turn.state = TurnState.ERROR
    turn.error = "connection reset by peer"
    turn.prompt = "add the ragu recipe"
    return turn


def _gate(turn=None):
    return asyncio.run(agent._reflection_gate(turn or _turn(), ["kb-1"]))


# --- the rule ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixable", "transient", "expected"),
    [
        (0.9, 0.1, True),
        (0.7, 0.29, True),  # both thresholds, inclusive and exclusive
        (0.69, 0.1, False),
        (0.9, 0.3, False),
        (0.1, 0.9, False),
        # Looks fixable AND looks like an outage: unsure is not grounds to spend.
        (0.9, 0.9, False),
        (0.5, 0.5, False),
    ],
)
def test_worth_reflecting(fixable, transient, expected):
    assert agent.worth_reflecting(fixable, transient) is expected


# --- off, unanswered, broken: today's behaviour -----------------------------


def test_with_the_purpose_off_every_signal_reflects_and_nothing_is_asked(
    monkeypatch,
):
    asked = _jev(monkeypatch, OUTAGE)
    store = _attach()

    assert _gate() == (True, None)
    assert asked == []
    assert store.decisions == []


def test_no_answer_reflects(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))
    _jev(monkeypatch, None)
    store = _attach()

    assert _gate() == (True, None)
    assert store.decisions == []


def test_an_unreadable_probability_reflects(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))
    _jev(monkeypatch, ("high", 0.1))
    _attach()

    assert _gate() == (True, None)


def test_a_gate_that_raises_reflects(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))

    async def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(decide, "ask", boom)

    assert _gate() == (True, None)


# --- shadow -----------------------------------------------------------------


def test_shadow_mode_reflects_anyway_and_logs_the_skip_it_would_have_made(
    monkeypatch,
):
    monkeypatch.setattr(decide, "config", _config())
    _jev(monkeypatch, OUTAGE)
    store = _attach()

    reflect, decision = _gate()

    assert reflect is True
    (logged,) = store.decisions
    assert decision == logged["id"]
    assert logged["verdict"] == "skip"
    assert logged["acted"] is False
    assert logged["detail"] == {
        "instruction_fixable": 0.1,
        "transient_infra": 0.9,
        "filed": ["kb-1"],
        "backstop": False,
    }


# --- enforce ----------------------------------------------------------------


def test_enforce_mode_skips_an_outage(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))
    _jev(monkeypatch, OUTAGE)
    store = _attach(skips=0)

    reflect, decision = _gate()

    assert reflect is False
    assert decision == store.decisions[0]["id"]
    assert store.decisions[0]["acted"] is True


def test_enforce_mode_still_reflects_on_a_fixable_failure(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))
    _jev(monkeypatch, FIXABLE)
    store = _attach()

    reflect, _ = _gate()

    assert reflect is True
    assert store.decisions[0]["verdict"] == "reflect"
    assert store.decisions[0]["acted"] is False


def test_the_backstop_reflects_after_enough_skips_in_a_row(monkeypatch):
    """A wrong skip may delay a reflection; it may not lose one."""
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))
    _jev(monkeypatch, OUTAGE)

    store = _attach(skips=agent.REFLECT_BACKSTOP - 2)
    assert _gate()[0] is False

    store = _attach(skips=agent.REFLECT_BACKSTOP - 1)
    reflect, _ = _gate()
    assert reflect is True
    # Logged as what it was: Jev said skip, and the backstop overrode it.
    assert store.decisions[0]["verdict"] == "skip"
    assert store.decisions[0]["acted"] is False
    assert store.decisions[0]["detail"]["backstop"] is True


def test_an_unreadable_skip_count_reflects(monkeypatch):
    """The backstop cannot be kept on a number nobody could read."""
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))
    _jev(monkeypatch, OUTAGE)
    _attach(skips=None)

    assert _gate()[0] is True


def test_with_no_store_a_skip_cannot_be_counted_so_it_reflects(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(enforce=["reflect"]))
    _jev(monkeypatch, OUTAGE)

    assert _gate() == (True, None)


# --- what is sent -----------------------------------------------------------


def test_the_turn_is_described_once_and_both_questions_ride_one_request(
    monkeypatch,
):
    monkeypatch.setattr(decide, "config", _config())
    asked = _jev(monkeypatch, FIXABLE)
    _attach()

    _gate()

    ((state, questions, purpose),) = asked
    assert purpose == "reflect"
    assert set(questions) == {"instruction_fixable", "transient_infra"}
    assert "connection reset by peer" in state
    assert "add the ragu recipe" in state


# --- the label --------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "evolved", "guide_gap", "expected"),
    [
        (TurnState.DONE, ["a change"], False, "changed"),
        (TurnState.DONE, [], True, "changed"),
        (TurnState.DONE, [], False, "unchanged"),
        (TurnState.ERROR, [], False, "failed"),
    ],
)
def test_a_reflection_reports_back_what_it_bought(state, evolved, guide_gap, expected):
    """`unchanged` is the label that says a skip would have been right."""
    store = _attach()
    turn = Turn(id="r1", user_email="reflection@dev")
    turn.reflection = True
    turn.gate_decision = "d1"
    turn.evolved = evolved
    turn.guide_gap_filed = guide_gap
    turn.finish(state, error=None if state is TurnState.DONE else "boom")

    asyncio.run(agent._settle_reflection(turn))

    assert store.outcomes == {"d1": {"result": expected}}


def test_a_reflection_no_decision_started_settles_nothing():
    store = _attach()
    turn = Turn(id="r2", user_email="reflection@dev")
    turn.finish(TurnState.DONE)

    asyncio.run(agent._settle_reflection(turn))

    assert store.outcomes == {}
