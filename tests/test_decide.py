"""app/decide.py - the second place text can leave this process.

Three claims in docs/decisions/0022 are pinned here because each fails
silently if it regresses:

- no key means no request, asserted by a transport that raises if touched -
  the same standard tests/test_embed.py holds Voyage to;
- every way a call can go wrong returns None, since None is the value every
  caller reads as "do what you did before";
- a purpose that is asked is not thereby allowed to act.

Nothing here talks to TypeSafe. The request and response shapes come from the
published OpenAPI document; tests/test_live_decide.py is the one that checks
them against the real service, and only when a key is present.
"""

from __future__ import annotations

import asyncio
import json
import types
from typing import Any

import httpx
import pytest

from app import decide
from app.config import JEV_PURPOSES, Config

QUESTION = {"q": decide.noul("The sky is blue.")}


def _config(*, key="k", purposes=JEV_PURPOSES, enforce=()) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        typesafe_api_key=key,
        jev_model="jev-1.14.0",
        jev_purposes=list(purposes),
        jev_enforce=list(enforce),
    )


def _client(monkeypatch, handler):
    """Route decide.py's AsyncClient through httpx's own MockTransport."""
    real = httpx.AsyncClient
    monkeypatch.setattr(
        decide.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


def _never_called(_request):
    raise AssertionError("no TYPESAFE_API_KEY should mean no HTTP request at all")


def _answering(answers, *, tokens=42, model="jev-1.14.0"):
    return lambda _request: httpx.Response(
        200,
        json={"model": model, "answers": answers, "usage": {"input_tokens": tokens}},
    )


def _ask(questions=None, purpose="reflect", timeout=1.0):
    return asyncio.run(
        decide.ask("state", questions or QUESTION, purpose=purpose, timeout=timeout)
    )


@pytest.fixture(autouse=True)
def _fresh_status(monkeypatch):
    monkeypatch.setattr(decide, "_last_call", {"ok": None, "at": None, "error": None})


# --- no key, no request -----------------------------------------------------


def test_no_key_means_no_http_request_at_all(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(key=""))
    _client(monkeypatch, _never_called)

    assert decide.enabled() is False
    assert _ask() is None
    assert decide.status()["state"] == "off"


def test_a_purpose_left_out_of_jev_purposes_is_never_sent(monkeypatch):
    """The per-purpose switch is a data-flow control, so it gets the same proof."""
    monkeypatch.setattr(decide, "config", _config(purposes=["search"]))
    _client(monkeypatch, _never_called)

    assert _ask(purpose="reflect") is None
    assert _ask(purpose="deferral") is None


def test_an_empty_question_set_is_not_sent(monkeypatch):
    monkeypatch.setattr(decide, "config", _config())
    _client(monkeypatch, _never_called)

    assert asyncio.run(decide.ask("state", {}, purpose="reflect", timeout=1)) is None


# --- asked is not acted -----------------------------------------------------


def test_mode_separates_asking_from_acting(monkeypatch):
    monkeypatch.setattr(
        decide, "config", _config(purposes=["reflect", "search"], enforce=["search"])
    )

    assert decide.mode("reflect") == "shadow"
    assert decide.mode("search") == "enforce"
    assert decide.mode("deferral") == "off"


def test_enforcing_a_purpose_that_is_not_asked_enforces_nothing(monkeypatch):
    monkeypatch.setattr(
        decide, "config", _config(purposes=["search"], enforce=["reflect"])
    )

    assert decide.mode("reflect") == "off"


def test_nothing_is_enforced_by_default(monkeypatch):
    monkeypatch.setattr(decide, "config", _config())

    assert {decide.mode(p) for p in JEV_PURPOSES} == {"shadow"}
    assert decide.status()["enforcing"] == []


# --- the request and the response -------------------------------------------


def test_the_request_is_the_documented_shape(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(key="secret"))
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "jev-1.14.0",
                "answers": {"q": {"type": "noul", "noul": 0.98}},
                "usage": {"input_tokens": 17, "output_tokens": 1},
            },
        )

    _client(monkeypatch, handler)
    answers = _ask(
        {"q": decide.noul("The sky is blue.", true="It is.", false="It is not.")}
    )

    assert seen["url"] == decide.ENDPOINT
    assert seen["auth"] == "Bearer secret"
    assert seen["body"] == {
        "model": "jev-1.14.0",
        "state": "state",
        "questions": {
            "q": {
                "type": "noul",
                "instructions": "The sky is blue.",
                "criteria": {"true": "It is.", "false": "It is not."},
            }
        },
    }
    assert answers is not None
    assert answers.noul("q") == 0.98
    assert answers.input_tokens == 17
    assert answers.model == "jev-1.14.0"


def test_a_question_without_criteria_sends_none():
    assert decide.noul("x") == {"type": "noul", "instructions": "x"}


@pytest.mark.parametrize("value", [None, "0.9", True, 1.5, -0.1, {"p": 0.5}], ids=repr)
def test_a_value_that_is_not_a_probability_reads_as_no_answer(monkeypatch, value):
    """`True` is the one to watch: bool is an int, and 1 is a valid probability."""
    monkeypatch.setattr(decide, "config", _config())
    _client(monkeypatch, _answering({"q": {"type": "noul", "noul": value}}))

    answers = _ask()

    assert answers is not None
    assert answers.noul("q") is None


def test_a_question_that_was_not_asked_has_no_answer(monkeypatch):
    monkeypatch.setattr(decide, "config", _config())
    _client(monkeypatch, _answering({"q": {"noul": 0.5}, "extra": {"noul": 0.9}}))

    answers = _ask()

    assert answers is not None
    assert answers.noul("extra") is None


# --- every failure is None --------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 413, 422, 429, 500, 529])
def test_an_error_status_is_none_and_is_reported(monkeypatch, status):
    monkeypatch.setattr(decide, "config", _config())
    calls = []

    def handler(_request):
        calls.append(1)
        return httpx.Response(status, json={"error": "nope"})

    _client(monkeypatch, handler)

    assert _ask() is None
    # Never retried: a caller inside a hook is holding a turn open.
    assert len(calls) == 1
    health = decide.status()
    assert health["state"] == "unavailable"
    assert str(status) in health["last_call"]["error"]


@pytest.mark.parametrize(
    "body",
    [
        "not json at all",
        json.dumps([1, 2]),
        json.dumps({"answers": "nope"}),
        json.dumps({"answers": {"q": 0.9}}),
        json.dumps({"model": "jev-1.14.0"}),
    ],
)
def test_a_malformed_body_is_none(monkeypatch, body):
    monkeypatch.setattr(decide, "config", _config())
    _client(monkeypatch, lambda _request: httpx.Response(200, text=body))

    assert _ask() is None


def test_a_partial_answer_is_a_failure_not_a_partial_success(monkeypatch):
    """Callers combine answers; combining the ones that arrived is undesigned."""
    monkeypatch.setattr(decide, "config", _config())
    _client(monkeypatch, _answering({"a": {"noul": 0.9}}))

    asked = {"a": decide.noul("a"), "b": decide.noul("b")}
    assert _ask(asked) is None


def test_a_network_error_is_none(monkeypatch):
    monkeypatch.setattr(decide, "config", _config())

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _client(monkeypatch, handler)

    assert _ask() is None
    assert "ConnectError" in decide.status()["last_call"]["error"]


def test_the_timeout_bounds_the_whole_call(monkeypatch):
    monkeypatch.setattr(decide, "config", _config())

    async def handler(_request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    _client(monkeypatch, handler)

    answer, took = asyncio.run(
        _timed(decide.ask("s", QUESTION, purpose="reflect", timeout=0.05))
    )

    assert answer is None
    assert took < 2


async def _timed(coro):
    loop = asyncio.get_running_loop()
    started = loop.time()
    return await coro, loop.time() - started


# --- the decision log -------------------------------------------------------


class _Store:
    def __init__(self, skips=0):
        self.decisions = []
        self.outcomes = {}
        self.skips = skips

    async def record_decision(self, decision_id, purpose, *args, **kwargs):
        self.decisions.append((decision_id, purpose, args, kwargs))

    async def set_decision_outcome(self, decision_id, outcome):
        self.outcomes[decision_id] = outcome

    async def reflect_skips_since_reflection(self):
        return self.skips


class _BrokenStore:
    async def record_decision(self, *args, **kwargs):
        raise RuntimeError("session store is down")

    async def set_decision_outcome(self, *args, **kwargs):
        raise RuntimeError("session store is down")

    async def reflect_skips_since_reflection(self):
        raise RuntimeError("session store is down")


ANSWERS = decide.Answers(model="jev-1.14.0", input_tokens=9, answers={})


def _record(**kwargs):
    return asyncio.run(
        decide.record(
            "reflect",
            answers=ANSWERS,
            baseline="reflect",
            verdict="skip",
            acted=False,
            detail={"p": 0.1},
            **kwargs,
        )
    )


@pytest.fixture
def store():
    fake = _Store()
    decide.attach_store(fake)
    yield fake
    decide.attach_store(None)


def test_a_decision_is_logged_and_can_be_settled(store):
    decision = _record(turn_id="t1")
    asyncio.run(decide.settle(decision, {"result": "unchanged"}))

    assert decision
    ((logged_id, purpose, args, kwargs),) = store.decisions
    assert (logged_id, purpose) == (decision, "reflect")
    assert args == ("t1", "jev-1.14.0", 9, "reflect", "skip")
    assert kwargs == {"acted": False, "detail": {"p": 0.1}}
    assert store.outcomes == {decision: {"result": "unchanged"}}


def test_with_no_store_there_is_nothing_to_log_and_nothing_breaks():
    decide.attach_store(None)

    assert _record() is None
    asyncio.run(decide.settle("abc", {"result": "x"}))
    assert asyncio.run(decide.reflect_skips()) is None


def test_settling_a_decision_that_was_never_logged_does_nothing(store):
    asyncio.run(decide.settle(None, {"result": "x"}))

    assert store.outcomes == {}


def test_a_broken_store_never_raises_into_the_caller():
    decide.attach_store(_BrokenStore())
    try:
        assert _record() is None
        asyncio.run(decide.settle("abc", {"result": "x"}))
        # None, not 0: the backstop must not be kept on a number nobody read.
        assert asyncio.run(decide.reflect_skips()) is None
    finally:
        decide.attach_store(None)


# --- /healthz ---------------------------------------------------------------


def test_status_tells_ready_from_never_asked(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _client(monkeypatch, _answering({"q": {"noul": 0.5}}))

    before = decide.status()
    _ask()
    after = decide.status()

    assert before["state"] == after["state"] == "ready"
    assert before["last_call"] is None
    assert after["last_call"]["ok"] is True
    assert after["asking"] == list(JEV_PURPOSES)
    assert after["enforcing"] == ["search"]


def test_status_never_reports_the_key(monkeypatch):
    monkeypatch.setattr(decide, "config", _config(key="sk-very-secret"))

    assert "sk-very-secret" not in json.dumps(decide.status())


# --- config -----------------------------------------------------------------


def _problems(**overrides) -> list[str]:
    base: dict[str, Any] = {"anthropic_api_key": "k", "kb_database_url": "postgres://x"}
    return [p for p in Config(**{**base, **overrides}).validate() if "JEV" in p]


def test_the_shipped_configuration_reports_nothing():
    assert _problems(typesafe_api_key="", jev_enforce=[]) == []


def test_a_misspelt_purpose_is_reported_because_it_would_be_silent():
    (problem,) = _problems(typesafe_api_key="k", jev_purposes=["serach"])

    assert "serach" in problem


def test_enforcing_what_is_not_asked_is_reported():
    (problem,) = _problems(
        typesafe_api_key="k", jev_purposes=["search"], jev_enforce=["reflect"]
    )

    assert "reflect" in problem


def test_enforcing_without_a_key_is_reported():
    (problem,) = _problems(typesafe_api_key="", jev_enforce=["search"])

    assert "TYPESAFE_API_KEY" in problem
