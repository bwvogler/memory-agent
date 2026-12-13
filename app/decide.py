"""Typed decisions from TypeSafe's Jev model - one door, and it fails open.

Jev does not write text. It is sent a `state` and a set of typed questions
and returns, for each, a probability. This module asks it yes/no questions
("Noul" in TypeSafe's vocabulary) on behalf of three callers, each of which
already makes the same call today with a blunter rule:

    reflect   app/agent.py   is this failure worth a reflection turn?
    search    app/search.py  which of these passages answer the query?
    deferral  app/guards.py  did the reply really leave work undone?

Three rules hold for every one of them, and they are the reason this is a
module rather than three `httpx.post` calls.

1. **No key, no request.** Same shape as app/embed.py, on purpose: `mode()` is
   checked before an `httpx.AsyncClient` is ever constructed, so an unset
   `TYPESAFE_API_KEY` means nothing is sent, not that a send fails.
   tests/test_decide.py pins it with a transport that raises if touched. This
   is the second place text leaves this process; docs/decisions/0022 lists
   what each purpose sends.

2. **`None` means "do what you did before".** `ask` never raises and never
   retries. A timeout, a 429, a malformed body and an unset key all return
   `None`, and every caller is written so that `None` is exactly yesterday's
   behaviour. Losing Jev therefore loses the saving and nothing else, which
   matters for an early-access model whose deprecation notice is weeks.

3. **Asked is not acted.** A purpose in `JEV_PURPOSES` is asked and logged; it
   changes what the app does only if it is also in `JEV_ENFORCE`, which is
   empty by default. Every decision is recorded in `jev_decisions` beside the
   `baseline` - what today's rule did - and, where the app later learns it,
   the `outcome`. That table is how a threshold gets chosen from this
   deployment's own traffic instead of from a vendor's benchmark.

Plain `httpx`, not `typesafe-sdk`: the SDK would add `httpx2` and pydantic to
an image whose dependency policy is "nothing a rebuild can change under us",
for one POST. The request and response shapes below were checked against the
published OpenAPI document (api.typesafe.ai/openapi.json), not against a live
call - there is no key in CI, by rule 1.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import httpx

from .config import config

log = logging.getLogger(__name__)

ENDPOINT = "https://api.typesafe.ai/v1/systemone"

# USD per million input tokens, as published in December 2026; output tokens
# are not billed. Used only to turn a token count into an estimate for
# GET /api/decisions - nothing branches on it, so a stale number misleads a
# reader and breaks nothing.
PRICE_PER_MTOK = 0.042

Mode = Literal["off", "shadow", "enforce"]


class DecisionStore(Protocol):
    """What this module needs from the durable store.

    A Protocol for the reason signals.TurnOutcomeStore is one: main imports
    the callers of this module, so importing PostgresSessionStore here would
    be a cycle, and a structural type lets a test attach a store that raises.
    """

    async def record_decision(
        self,
        decision_id: str,
        purpose: str,
        turn_id: str | None,
        model: str,
        input_tokens: int,
        baseline: str,
        verdict: str,
        *,
        acted: bool,
        detail: dict[str, Any],
    ) -> None: ...

    async def set_decision_outcome(
        self, decision_id: str, outcome: dict[str, Any]
    ) -> None: ...

    async def reflect_skips_since_reflection(self) -> int: ...


_store: DecisionStore | None = None

# What /healthz reports. Cache-only: status() never touches the network, for
# the reason mcp_catalog.status() does not - that endpoint is unauthenticated
# and drives the host's suspend decision.
_last_call: dict[str, Any] = {"ok": None, "at": None, "error": None}


def attach_store(store: DecisionStore | None) -> None:
    """Give this module the durable store, without importing main."""
    global _store  # noqa: PLW0603 - set once at startup, like signals.attach_store
    _store = store


def enabled() -> bool:
    """Whether anything may be sent to TypeSafe at all."""
    return bool(config.typesafe_api_key)


def mode(purpose: str) -> Mode:
    """What this deployment allows for one purpose.

    `off` - never asked; `shadow` - asked and logged, changes nothing;
    `enforce` - the caller may act on the answer.
    """
    if not enabled() or purpose not in config.jev_purposes:
        return "off"
    return "enforce" if purpose in config.jev_enforce else "shadow"


def noul(
    instructions: str, *, true: str | None = None, false: str | None = None
) -> dict[str, Any]:
    """A yes/no question. The answer is the probability that it is true.

    `true`/`false` spell out the boundary. Jev reads a question literally, so
    the criteria are where "what counts" belongs rather than in a longer
    sentence - see TypeSafe's own note on literal reading.
    """
    question: dict[str, Any] = {"type": "noul", "instructions": instructions}
    if true is not None or false is not None:
        question["criteria"] = {"true": true, "false": false}
    return question


@dataclass(frozen=True)
class Answers:
    """One response, already validated: every question asked has an answer."""

    model: str
    input_tokens: int
    answers: dict[str, dict[str, Any]]

    def noul(self, name: str) -> float | None:
        """The probability for a yes/no question, or None if it is not one."""
        value = self.answers.get(name, {}).get("noul")
        # bool is an int subclass; `True` is not a probability.
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value) if 0.0 <= value <= 1.0 else None


def _failed(purpose: str, why: str) -> None:
    _last_call.update(ok=False, at=_now(), error=why)
    log.warning("jev %s: %s; falling back to the existing rule", purpose, why)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _parse(body: object, asked: set[str]) -> Answers | None:
    """Accept a response only if it answers everything that was asked.

    A partial response is a failure, not a partial success: every caller
    combines several answers, and combining the ones that happened to arrive
    is a decision nobody designed.
    """
    if not isinstance(body, dict):
        return None
    answers = body.get("answers")
    if not isinstance(answers, dict) or not asked <= set(answers):
        return None
    if not all(isinstance(answers[name], dict) for name in asked):
        return None
    usage = body.get("usage")
    tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
    return Answers(
        model=str(body.get("model") or config.jev_model),
        input_tokens=tokens if isinstance(tokens, int) else 0,
        answers={name: answers[name] for name in asked},
    )


async def ask(
    state: str | dict[str, Any],
    questions: dict[str, dict[str, Any]],
    *,
    purpose: str,
    timeout: float,  # noqa: ASYNC109 - a bound the CALLER owns; see below
) -> Answers | None:
    """Ask Jev `questions` about `state`. `None` means: use the existing rule.

    `timeout` is a wall-clock bound on the whole call, enforced here with
    `asyncio.timeout` rather than left to httpx, whose own timeout applies to
    each phase separately and so can run to several times its value. A caller
    inside a hook is holding a turn open while this runs.

    Never raises, never retries - see rule 2 in the module docstring.
    """
    if mode(purpose) == "off" or not questions:
        return None
    payload = {"model": config.jev_model, "state": state, "questions": questions}
    headers = {"Authorization": f"Bearer {config.typesafe_api_key}"}
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(timeout=timeout) as http,
        ):
            resp = await http.post(ENDPOINT, json=payload, headers=headers)
    except TimeoutError:
        _failed(purpose, f"no answer within {timeout:.1f}s")
        return None
    except httpx.HTTPError as exc:
        _failed(purpose, f"request failed ({type(exc).__name__})")
        return None
    if resp.status_code != httpx.codes.OK:
        _failed(purpose, f"HTTP {resp.status_code}")
        return None
    try:
        parsed = _parse(resp.json(), set(questions))
    except ValueError:
        parsed = None
    if parsed is None:
        _failed(purpose, "response did not answer every question asked")
        return None
    _last_call.update(ok=True, at=_now(), error=None)
    return parsed


async def record(
    purpose: str,
    *,
    answers: Answers,
    baseline: str,
    verdict: str,
    acted: bool,
    detail: dict[str, Any],
    turn_id: str | None = None,
) -> str | None:
    """Log one decision. Returns its id, or None if there is nowhere to log.

    `baseline` is what the existing rule did, `verdict` what Jev's answer
    says to do, and `acted` whether that changed anything. `detail` holds
    probabilities and references - ids, paths, ranks - never a copy of the
    text that was sent: the wiki and the conversation log already hold it.

    Never raises: a decision that cannot be logged is still a decision.
    """
    if _store is None:
        return None
    decision_id = uuid.uuid4().hex
    try:
        await _store.record_decision(
            decision_id,
            purpose,
            turn_id,
            answers.model,
            answers.input_tokens,
            baseline,
            verdict,
            acted=acted,
            detail=detail,
        )
    except Exception:
        log.exception("could not log a jev %s decision", purpose)
        return None
    return decision_id


async def settle(decision_id: str | None, outcome: dict[str, Any]) -> None:
    """Attach what actually happened to a logged decision. Never raises.

    `outcome["result"]` is the one key GET /api/decisions groups by, so every
    purpose puts its label there.
    """
    if _store is None or not decision_id:
        return
    try:
        await _store.set_decision_outcome(decision_id, outcome)
    except Exception:
        log.exception("could not record the outcome of jev decision %s", decision_id)


async def reflect_skips() -> int | None:
    """Reflections skipped on Jev's say-so since one last ran. None if unknown."""
    if _store is None:
        return None
    try:
        return await _store.reflect_skips_since_reflection()
    except Exception:
        log.exception("could not count skipped reflections")
        return None


def status() -> dict[str, Any]:
    """Readiness for /healthz. Synchronous and cache-only.

    `state` is `off` (no key, or nothing in JEV_PURPOSES), `unavailable` (the
    most recent call failed) or `ready`. Not folded into the top-level `ok`,
    like `search` and `mcp_catalog`: an unset key is a supported deployment
    and no restart fixes a vendor outage - but "off", "asking and ignored"
    and "acting" must be told apart from outside, which is what `asking` and
    `enforcing` are for. `last_call` is None until something has been asked,
    so "ready, and it answered" and "ready, and nobody has asked yet" are
    not the same string.
    """
    asking = [p for p in config.jev_purposes if mode(p) != "off"]
    if not asking:
        state = "off"
    elif _last_call["ok"] is False:
        state = "unavailable"
    else:
        state = "ready"
    return {
        "state": state,
        "model": config.jev_model if asking else None,
        "asking": asking,
        "enforcing": [p for p in asking if mode(p) == "enforce"],
        "last_call": dict(_last_call) if _last_call["at"] else None,
    }
