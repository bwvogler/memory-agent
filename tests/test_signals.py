"""Fast unit tests for signal detection.

Detection is the part of Stage 2 most likely to break silently: it reads tool
argument names out of SDK message shapes, and a rename upstream would empty the
ledger without erroring anywhere. These tests pin the shapes we rely on.
"""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
from claude_agent_sdk.types import ResultMessage

from app import signals
from app.turns import Turn, TurnState


def test_read_of_a_skill_file_is_attributed_to_the_skill():
    found = signals.skills_from_tool_use(
        "Read", {"file_path": "/app/skills/kb-curator/SKILL.md"}
    )
    assert found == {"kb-curator"}


def test_skill_tool_is_attributed_without_a_path():
    assert signals.skills_from_tool_use("Skill", {"skill": "lint"}) == {"lint"}


def test_kb_hosted_skills_are_attributed_too():
    """Bootstrap skills live in the KB, not the image, and still count."""
    found = signals.skills_from_tool_use(
        "Read", {"file_path": "/mnt/kb/memory/skills/ingest/SKILL.md"}
    )
    assert found == {"ingest"}


def test_ordinary_file_reads_are_not_skills():
    assert (
        signals.skills_from_tool_use(
            "Read", {"file_path": "/mnt/kb/memory/wiki/notes/tea.md"}
        )
        == set()
    )


def test_a_bare_skill_md_with_no_parent_directory_is_ignored():
    """Guards the parts[-2] index rather than letting it throw."""
    assert signals.skills_from_tool_use("Read", {"file_path": "SKILL.md"}) == set()


def test_non_string_arguments_do_not_break_detection():
    found = signals.skills_from_tool_use(
        "Edit",
        {"file_path": "/app/skills/lint/SKILL.md", "replace_all": True, "n": 3},
    )
    assert found == {"lint"}


def _turn(**kwargs) -> Turn:
    turn = Turn(id="t1", user_email="dev@localhost")
    for key, value in kwargs.items():
        setattr(turn, key, value)
    return turn


def test_outcome_is_ok_for_a_clean_turn():
    assert signals._outcome(_turn(state=TurnState.DONE)) == signals.OUTCOME_OK


def test_outcome_reports_max_turns_exhaustion():
    turn = _turn(state=TurnState.DONE, terminal_reason="max_turns")
    assert signals._outcome(turn) == signals.OUTCOME_MAX_TURNS


def test_an_errored_turn_outranks_its_terminal_reason():
    turn = _turn(state=TurnState.ERROR, terminal_reason="max_turns")
    assert signals._outcome(turn) == signals.OUTCOME_ERROR


def test_permission_denials_are_read_from_either_shape():
    """The denial payload is opaque and has changed shape before."""
    assert signals._denied_tool({"tool_name": "Bash"}) == "Bash"
    assert signals._denied_tool({"tool": "Bash"}) == "Bash"
    assert signals._denied_tool(object()) == "unknown"


def test_long_prompts_are_clipped_for_bead_bodies():
    clipped = signals._clip("x" * 900, signals.MAX_PROMPT_CHARS)
    assert len(clipped) == signals.MAX_PROMPT_CHARS
    assert clipped.endswith("...")


def test_skill_list_is_readable_when_nothing_was_recorded():
    assert signals._skill_list(_turn()) == "none recorded"
    assert signals._skill_list(_turn(skills={"b", "a"})) == "a, b"


# --- the ledger and the evidence fail independently -------------------------


class _BrokenStore:
    """A store that is down, not one method of which happens to fail.

    Every method on the TurnOutcomeStore protocol raises, so this stays a
    faithful stand-in as that protocol grows rather than quietly reverting to
    a working store for whatever was added.
    """

    async def record_turn_outcome(self, *args, **kwargs) -> None:
        raise RuntimeError("session store is down")

    async def session_baseline(self, *args, **kwargs) -> dict | None:
        raise RuntimeError("session store is down")

    async def mark_turn_outcome(self, *args, **kwargs) -> None:
        raise RuntimeError("session store is down")

    async def skill_signal_summary(self, *args, **kwargs) -> list[dict]:
        raise RuntimeError("session store is down")

    async def turn_totals(self, *args, **kwargs) -> dict:
        raise RuntimeError("session store is down")

    async def no_skill_totals(self, *args, **kwargs) -> dict:
        raise RuntimeError("session store is down")

    async def record_side_call(self, *args, **kwargs) -> None:
        raise RuntimeError("session store is down")


def test_a_broken_ledger_does_not_swallow_the_signal_beads(monkeypatch):
    """Regression, and the failure mode was the usual one here: silence.

    The store write and the bead filing shared one `try`, with the store first.
    A session store that was down therefore filed no beads at all and left one
    log line behind - so a turn that hit a permission denial, the signal most
    likely to be a real deployment defect, recorded nothing anywhere. It
    surfaced as two container tests failing together and reading like two
    unrelated flakes.
    """
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append(title)
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)
    signals.attach_store(_BrokenStore())
    try:
        turn = _turn(state=TurnState.DONE, permission_denials=["Bash"])
        filed = asyncio.run(signals.record_turn(turn, "dev_localhost"))
    finally:
        signals.attach_store(None)

    assert filed == ["kb-1"]
    assert "Bash" in created[0]


async def _empty_list(*args, **kwargs):
    return []


# --- a person saying no is not a deployment defect ---------------------------


def test_a_human_denial_does_not_file_a_p1_deployment_defect(monkeypatch):
    """The SDK reports a human Deny through the same channel as a missing
    allowlist entry. Before this distinction, clicking Deny filed a P1 bead
    telling a future reflection to go and 'check allowed_tools in _options' -
    against a person who had simply said no.
    """
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append((title, kwargs.get("priority")))
        return f"kb-{len(created)}"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    turn = _turn(
        state=TurnState.DONE,
        permission_denials=["Bash"],
        human_denials=["Bash"],
    )
    asyncio.run(signals.record_turn(turn, "dev_localhost"))

    assert len(created) == 1, created
    title, priority = created[0]
    assert "human refused" in title.lower()
    assert priority == 3, "evidence, not a P1 defect report"
    assert not any("allowed_tools" in t for t, _ in created)


def test_an_unexplained_denial_is_still_a_p1(monkeypatch):
    """The original signal must survive the new subtraction."""
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append((title, kwargs.get("priority")))
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    turn = _turn(state=TurnState.DONE, permission_denials=["WebFetch"])
    asyncio.run(signals.record_turn(turn, "dev_localhost"))

    assert created == [("Agent was denied permission to use: WebFetch", 1)]


def test_repeated_refusals_are_each_recorded(monkeypatch):
    """Not deduped, for the same reason reverts are not: the count is the data."""

    async def fake_create_bead(user_slug, title, **kwargs):
        return "kb-1"

    async def already_open(*args, **kwargs):
        return [{"title": "The human refused a tool: Bash", "status": "open"}]

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", already_open)

    turn = _turn(state=TurnState.DONE, human_denials=["Bash"])
    filed = asyncio.run(signals.record_turn(turn, "dev_localhost"))

    assert filed == ["kb-1"], "an open bead with the same title must not suppress this"


# --- img-b7u: a denied call's target is named, not guessed at later ---------


def test_a_denied_kb_write_names_its_path_in_the_bead(monkeypatch):
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append((title, kwargs.get("description", "")))
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    turn = _turn(
        state=TurnState.DONE,
        permission_denials=["Write"],
        human_denials=["Write"],
        denial_details={"Write": ["kb:people/x.md"]},
    )
    asyncio.run(signals.record_turn(turn, "dev_localhost"))

    assert len(created) == 1
    _, body = created[0]
    assert "Target: kb:people/x.md" in body


def test_a_denied_scratch_write_says_it_left_the_workspace(monkeypatch):
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append((title, kwargs.get("description", "")))
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    turn = _turn(
        state=TurnState.DONE,
        permission_denials=["Write"],
        human_denials=["Write"],
        denial_details={"Write": ["/work/dev/x.md (outside the KB workspace)"]},
    )
    asyncio.run(signals.record_turn(turn, "dev_localhost"))

    _, body = created[0]
    assert "Target: /work/dev/x.md (outside the KB workspace)" in body


def test_a_denial_with_no_recorded_target_still_says_so(monkeypatch):
    """Pre-img-b7u denials, or ones the CLI refused before our callback saw
    them, must not silently omit the line - that reads as "nothing to see"
    rather than "this predates the fix"."""
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append((title, kwargs.get("description", "")))
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    turn = _turn(state=TurnState.DONE, permission_denials=["WebFetch"])
    asyncio.run(signals.record_turn(turn, "dev_localhost"))

    _, body = created[0]
    assert "Target: not recorded" in body


# --- a tool call that failed without taking the whole turn down -------------


def test_a_tool_failure_files_a_weak_evidence_bead(monkeypatch):
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append((title, kwargs.get("priority")))
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    turn = _turn(
        state=TurnState.DONE,
        tool_failures=["download_attachment"],
        tool_failure_details={"download_attachment": ["quota exceeded"]},
    )
    asyncio.run(signals.record_turn(turn, "dev_localhost"))

    assert len(created) == 1, created
    title, priority = created[0]
    assert title == "Tool call failed: download_attachment: quota exceeded"
    assert priority == 3, "weak evidence, not a P1 defect report"


def test_a_turn_with_no_tool_failures_files_nothing_extra(monkeypatch):
    created = []

    async def fake_create_bead(user_slug, title, **kwargs):
        created.append(title)
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    turn = _turn(state=TurnState.DONE)
    filed = asyncio.run(signals.record_turn(turn, "dev_localhost"))

    assert filed == []
    assert created == []


def test_identical_tool_failures_dedupe_but_a_different_one_does_not(monkeypatch):
    """Fingerprinted on (tool, first line of error): a flaky integration
    failing the same way every turn must not flood the ledger, but a new
    failure mode for the same tool must not hide behind an old bead either."""
    open_titles = []

    async def fake_create_bead(user_slug, title, **kwargs):
        return "kb-1"

    async def list_open(*args, **kwargs):
        return [{"title": t, "status": "open"} for t in open_titles]

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", list_open)

    turn = _turn(
        state=TurnState.DONE,
        tool_failures=["download_attachment"],
        tool_failure_details={"download_attachment": ["quota exceeded"]},
    )
    filed = asyncio.run(signals.record_turn(turn, "dev_localhost"))
    assert filed == ["kb-1"]
    open_titles.append("Tool call failed: download_attachment: quota exceeded")

    # Same tool, same error again: deduped against the still-open bead.
    turn = _turn(
        state=TurnState.DONE,
        tool_failures=["download_attachment"],
        tool_failure_details={"download_attachment": ["quota exceeded"]},
    )
    filed = asyncio.run(signals.record_turn(turn, "dev_localhost"))
    assert filed == []

    # Same tool, a genuinely different error: must file, not hide behind it.
    turn = _turn(
        state=TurnState.DONE,
        tool_failures=["download_attachment"],
        tool_failure_details={"download_attachment": ["token expired"]},
    )
    filed = asyncio.run(signals.record_turn(turn, "dev_localhost"))
    assert filed == ["kb-1"]


# --- the bucket no skill can own --------------------------------------------


def _labels_of(monkeypatch, turn) -> tuple[str, ...]:
    """File one turn's signals and return the labels the bead carried."""
    seen: list[tuple[str, ...]] = []

    async def fake_create_bead(user_slug, title, **kwargs):
        seen.append(tuple(kwargs.get("labels") or ()))
        return "kb-1"

    monkeypatch.setattr(signals.kb, "create_bead", fake_create_bead)
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)
    asyncio.run(signals.record_turn(turn, "dev_localhost"))
    return seen[0]


def test_a_failure_with_no_skill_loaded_is_labelled_as_such(monkeypatch):
    """The label reflection needs to tell two conclusions apart.

    "No skill change is warranted" and "no skill CAN be at fault, because none
    was loaded" read identically in a bead body. Tagged at capture time, the
    second becomes a query rather than a re-derivation from 24 bead bodies -
    which is what a real reflection turn did, before concluding the pattern was
    unfixable and dropping it.
    """
    turn = _turn(state=TurnState.ERROR, error="boom")
    assert signals.NO_SKILL_LABEL in _labels_of(monkeypatch, turn)


def test_a_failure_with_a_skill_loaded_is_not(monkeypatch):
    turn = _turn(state=TurnState.ERROR, error="boom", skills={"kb-curator"})
    assert signals.NO_SKILL_LABEL not in _labels_of(monkeypatch, turn)


class _CountingStore(_BrokenStore):
    """Only the no-skill query answers; everything else is still down."""

    def __init__(self, row: dict) -> None:
        self._row = row

    async def no_skill_totals(self, *args, **kwargs) -> dict:
        return self._row


def test_no_skill_failures_counts_only_the_bad_outcomes():
    """A no-skill turn that went fine is not evidence of anything."""
    signals.attach_store(
        _CountingStore({"turns": 40, "reverted": 2, "errored": 3, "max_turns": 1})
    )
    try:
        assert asyncio.run(signals.no_skill_failures()) == 6
    finally:
        signals.attach_store(None)


def test_no_skill_failures_is_zero_when_the_ledger_is_unreachable():
    """A broken store must relax the reflection guard, never wedge it.

    The count gates a Stop hook. If an unreachable ledger answered anything but
    zero, every reflection turn would be blocked behind a bead it has no
    evidence to write.
    """
    signals.attach_store(_BrokenStore())
    try:
        assert asyncio.run(signals.no_skill_failures()) == 0
    finally:
        signals.attach_store(None)


# --- what a turn cost -------------------------------------------------------
#
# Nothing recorded a token until this existed: the CLI reported usage and cost
# on every result, and observe_message read three other fields. Every saving
# docs/decisions/0022 hopes for is measured against these columns.


def _result(**kwargs) -> ResultMessage:
    defaults: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 1000,
        "duration_api_ms": 900,
        "is_error": False,
        "num_turns": 4,
        "session_id": "s1",
    }
    return ResultMessage(**{**defaults, **kwargs})


def test_usage_and_cost_are_read_off_the_result():
    turn = _turn()
    signals.observe_message(
        turn,
        _result(
            total_cost_usd=0.0421,
            usage={
                "input_tokens": 12,
                "output_tokens": 340,
                "cache_read_input_tokens": 9000,
                "cache_creation_input_tokens": 1500,
            },
        ),
    )

    assert turn.usage == {
        "input_tokens": 12,
        "output_tokens": 340,
        "cache_read_tokens": 9000,
        "cache_write_tokens": 1500,
        "cache_write_1h_tokens": None,
        "cost_usd": 0.0421,
        "model_rounds": 4,
        "models": None,
        "session_id": "s1",
    }


# What the CLI (0.2.193) reported for two messages sent into one run, reduced
# to the fields read here. The two results do not count the same way: `usage`
# and `num_turns` restart for the second run, while `total_cost_usd` and
# `model_usage` carry on from the first.
_FIRST_RUN = {
    "num_turns": 1,
    "total_cost_usd": 0.0039116,
    "usage": {
        "input_tokens": 2,
        "output_tokens": 3,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 18910,
    },
    "model_usage": {
        "claude-haiku-5-5": {
            "inputTokens": 1211,
            "outputTokens": 17,
            "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 18910,
            "costUSD": 0.0039116,
            "contextWindow": 1000000,
        }
    },
}
_SECOND_RUN = {
    "num_turns": 1,
    "total_cost_usd": 0.00414059,
    "usage": {
        "input_tokens": 2,
        "output_tokens": 61,
        "cache_read_input_tokens": 18909,
        "cache_creation_input_tokens": 46,
    },
    "model_usage": {
        "claude-haiku-5-5": {
            "inputTokens": 1213,
            "outputTokens": 78,
            "cacheReadInputTokens": 18909,
            "cacheCreationInputTokens": 18956,
            "costUSD": 0.00414059,
            "contextWindow": 1000000,
        }
    },
}


def test_an_injected_message_adds_its_tokens_and_does_not_double_the_cost():
    """A message injected into a running turn gives the turn a second result.
    Keeping only the last one lost the first run's tokens; summing everything
    would have charged the first run's cost twice."""
    turn = _turn()
    signals.observe_message(turn, _result(**_FIRST_RUN))
    signals.observe_message(turn, _result(**_SECOND_RUN))

    assert turn.usage["input_tokens"] == 4
    assert turn.usage["output_tokens"] == 64
    assert turn.usage["cache_read_tokens"] == 18909
    assert turn.usage["cache_write_tokens"] == 18956
    assert turn.usage["model_rounds"] == 2
    assert turn.usage["cost_usd"] == 0.00414059  # the running total, once
    assert turn.usage["models"]["claude-haiku-5-5"]["cost_usd"] == 0.00414059


def test_a_second_result_with_no_cost_does_not_erase_the_first():
    turn = _turn()
    signals.observe_message(turn, _result(**_FIRST_RUN))
    signals.observe_message(turn, _result(usage=None, total_cost_usd=None))

    assert turn.usage["cost_usd"] == 0.0039116
    assert turn.usage["cache_write_tokens"] == 18910
    assert turn.usage["models"] is not None


def test_a_count_neither_result_reported_stays_none():
    total = signals.add_usage({}, signals.usage_of(_result(usage=None)))

    assert total["input_tokens"] is None
    assert total["model_rounds"] == 4


def test_the_per_model_split_keeps_counts_and_cost_only():
    usage = signals.usage_of(_result(**_FIRST_RUN))

    assert usage["models"] == {
        "claude-haiku-5-5": {
            "input_tokens": 1211,
            "output_tokens": 17,
            "cache_read_tokens": 0,
            "cache_write_tokens": 18910,
            "cost_usd": 0.0039116,
        }
    }


@pytest.mark.parametrize("odd", [None, {}, "claude", {"m": "not a dict"}])
def test_a_model_split_of_the_wrong_shape_is_no_split(odd):
    assert signals.usage_of(_result(model_usage=odd))["models"] is None


class _SideCallStore(_BrokenStore):
    def __init__(self):
        self.calls = []

    async def record_side_call(self, *args, **_kwargs) -> None:
        self.calls.append(args)


def test_a_side_call_is_recorded_in_tokens(monkeypatch):
    store = _SideCallStore()
    signals.attach_store(store)
    try:
        usage = types.SimpleNamespace(input_tokens=57, output_tokens=6)
        asyncio.run(signals.record_side_call("title", "some-model", usage))
    finally:
        signals.attach_store(None)

    assert store.calls == [("title", "some-model", 57, 6)]


def test_a_side_call_with_no_readable_usage_is_recorded_without_figures():
    store = _SideCallStore()
    signals.attach_store(store)
    try:
        asyncio.run(signals.record_side_call("title", "some-model", object()))
    finally:
        signals.attach_store(None)

    assert store.calls == [("title", "some-model", None, None)]


def test_a_broken_store_cannot_break_the_call_that_was_being_recorded():
    signals.attach_store(_BrokenStore())
    try:
        asyncio.run(signals.record_side_call("title", "some-model", object()))
    finally:
        signals.attach_store(None)


def test_with_no_store_a_side_call_is_simply_not_recorded():
    signals.attach_store(None)
    asyncio.run(signals.record_side_call("title", "some-model", object()))


def test_a_figure_the_cli_did_not_report_is_none_not_zero():
    """Zero would read as "this turn was free" in every sum and median."""
    usage = signals.usage_of(_result(usage=None, total_cost_usd=None))

    assert usage["cost_usd"] is None
    assert usage["input_tokens"] is None
    assert usage["model_rounds"] == 4


def test_a_usage_payload_of_the_wrong_shape_does_not_break_the_turn():
    odd = {"input_tokens": "12", "output_tokens": True}
    usage = signals.usage_of(_result(usage=odd))

    assert usage["input_tokens"] is None
    assert usage["output_tokens"] is None


def test_a_turn_with_no_result_has_no_figure():
    assert _turn().usage == {}


def test_the_kind_of_turn_is_how_it_started():
    assert _turn().kind == "mcp"
    assert _turn(conversation_id="c1").kind == "chat"
    assert _turn(reflection=True, conversation_id="c1").kind == "reflection"


class _RecordingStore(_BrokenStore):
    def __init__(self, baseline: dict | None = None):
        self.rows = []
        self.baseline = baseline
        self.asked = []

    async def record_turn_outcome(self, *args, **kwargs) -> None:
        self.rows.append((args, kwargs))

    async def session_baseline(self, session_id, turn_id) -> dict | None:
        self.asked.append((session_id, turn_id))
        return self.baseline


def test_the_ledger_row_carries_the_effort_the_cli_reported(monkeypatch):
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)
    store = _RecordingStore()
    signals.attach_store(store)
    try:
        turn = _turn(state=TurnState.DONE, conversation_id="c1", effort="medium")
        asyncio.run(signals.record_turn(turn, "dev_localhost"))
        silent = _turn(state=TurnState.DONE, conversation_id="c1")
        asyncio.run(signals.record_turn(silent, "dev_localhost"))
    finally:
        signals.attach_store(None)

    # Unreported stays None, so the ledger says "not reported", not a level.
    assert [kwargs["effort"] for _, kwargs in store.rows] == ["medium", None]


def test_the_ledger_row_carries_the_kind_and_the_cost(monkeypatch):
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)
    store = _RecordingStore()
    signals.attach_store(store)
    try:
        turn = _turn(
            state=TurnState.DONE,
            conversation_id="c1",
            usage={"cost_usd": 0.05, "input_tokens": 7},
        )
        asyncio.run(signals.record_turn(turn, "dev_localhost"))
    finally:
        signals.attach_store(None)

    ((_, kwargs),) = store.rows
    assert kwargs == {
        "kind": "chat",
        "usage": {
            "cost_usd": 0.05,
            "input_tokens": 7,
            "models": None,
            # No session id was reported, so nothing to measure from: the
            # total is the turn's own, and is kept as the total too.
            "session_cost_usd": 0.05,
            "session_models": None,
        },
        "effort": None,
    }
    assert store.asked == []


# The CLI's cost and per-model split are running totals for the SESSION, and
# a conversation's later turns resume it. Figures are the second and third of
# three turns measured on one resumed session (see app/costing.py).
_SESSION_AFTER_TWO = {
    "cost_usd": 0.0399783,
    "models": {
        "claude-haiku-4-5": {
            "input_tokens": 20,
            "output_tokens": 77,
            "cache_read_tokens": 18696,
            "cache_write_tokens": 18788,
            "cost_usd": 0.0398506,
        },
        "claude-haiku-5-5": {
            "input_tokens": 300,
            "output_tokens": 14,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.0001277,
        },
    },
}
_SESSION_AFTER_THREE = {
    "cost_usd": 0.0421761,
    "session_id": "sess-1",
    "output_tokens": 31,
    "models": {
        "claude-haiku-4-5": {
            "input_tokens": 30,
            "output_tokens": 108,
            "cache_read_tokens": 37484,
            "cache_write_tokens": 18865,
            "cost_usd": 0.0420484,
        },
        "claude-haiku-5-5": {
            "input_tokens": 300,
            "output_tokens": 14,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.0001277,
        },
    },
}


def _record(store, usage):
    signals.attach_store(store)
    try:
        turn = _turn(state=TurnState.DONE, conversation_id="c1", usage=dict(usage))
        asyncio.run(signals.record_turn(turn, "dev_localhost"))
    finally:
        signals.attach_store(None)
    return turn


def test_a_resumed_turn_is_charged_its_own_share_of_the_session(monkeypatch):
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)
    store = _RecordingStore(baseline=_SESSION_AFTER_TWO)

    turn = _record(store, _SESSION_AFTER_THREE)

    assert store.asked == [("sess-1", turn.id)]
    usage = store.rows[0][1]["usage"]
    assert usage["cost_usd"] == pytest.approx(0.0021978)
    # The model the session used earlier and this turn did not is gone.
    assert usage["models"] == {
        "claude-haiku-4-5": {
            "input_tokens": 10,
            "output_tokens": 31,
            "cache_read_tokens": 18788,
            "cache_write_tokens": 77,
            "cost_usd": pytest.approx(0.0021978),
        }
    }
    # The totals are kept as reported: the next turn is measured from them.
    assert usage["session_cost_usd"] == 0.0421761
    assert usage["session_models"] == _SESSION_AFTER_THREE["models"]
    # And the turn itself carries its own figures for whatever reads it next.
    assert turn.usage["cost_usd"] == usage["cost_usd"]


def test_a_sessions_first_turn_is_charged_the_whole_total(monkeypatch):
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)
    store = _RecordingStore(baseline=None)

    _record(store, _SESSION_AFTER_THREE)

    usage = store.rows[0][1]["usage"]
    assert usage["cost_usd"] == 0.0421761
    assert set(usage["models"]) == {"claude-haiku-4-5", "claude-haiku-5-5"}


def test_a_baseline_that_cannot_be_read_leaves_the_cost_unknown(monkeypatch):
    """Not the session's total: that would say this turn cost what the whole
    conversation has, which is the defect this exists to end."""
    monkeypatch.setattr(signals.kb, "list_beads", _empty_list)

    class _NoBaseline(_RecordingStore):
        async def session_baseline(self, *args, **kwargs):
            raise RuntimeError("session store is down")

    store = _NoBaseline()
    _record(store, _SESSION_AFTER_THREE)

    usage = store.rows[0][1]["usage"]
    assert usage["cost_usd"] is None and usage["models"] is None
    assert usage["session_cost_usd"] == 0.0421761
    assert usage["output_tokens"] == 31  # the turn's own counts are untouched


def test_the_share_is_taken_once():
    once = signals.per_turn(_SESSION_AFTER_THREE, _SESSION_AFTER_TWO)
    twice = signals.per_turn(once, _SESSION_AFTER_TWO)

    assert twice == once


# --- describing a turn to a reader that has to judge it ---------------------


def test_describe_states_what_went_wrong_in_plain_words():
    turn = _turn(
        state=TurnState.ERROR,
        error="connection reset by peer",
        prompt="add the ragu recipe",
        skills={"ingest"},
        tool_failures=["Write"],
        tool_failure_details={"Write": ["EIO: input/output error"]},
        permission_denials=["WebFetch", "Bash"],
        human_denials=["WebFetch"],
    )

    text = signals.describe(turn)

    assert "Outcome of the turn: error" in text
    assert "connection reset by peer" in text
    assert "A person refused to let the assistant use the tool WebFetch" in text
    assert "denied the tool Bash with nobody present" in text
    assert "A call to the tool Write failed" in text
    # A failed tool's output is whatever it was reading; only its name leaves.
    assert "EIO" not in text
    assert "ingest" in text
    assert "add the ragu recipe" in text


def test_describe_does_not_call_a_human_refusal_an_unexplained_denial():
    """The same subtraction record_turn makes, or the gate would be told that
    a person saying no was a deployment defect."""
    turn = _turn(permission_denials=["WebFetch"], human_denials=["WebFetch"])

    assert "nobody present" not in signals.describe(turn)


def test_describe_bounds_what_it_quotes():
    """This text leaves the process; the bounds are the data-flow statement."""
    turn = _turn(state=TurnState.ERROR, error="e" * 5000, prompt="p" * 5000)

    text = signals.describe(turn)

    assert text.count("e" * 501) == 0
    assert text.count("p" * (signals.MAX_PROMPT_CHARS + 1)) == 0


def test_the_hours_share_of_a_cache_write_is_read_and_summed_across_runs():
    """`usage.cache_creation` splits a write by lifetime, and the hour's costs
    2x an input token where the five-minute one costs 1.25x."""
    one = signals.usage_of(
        _result(
            usage={
                "cache_creation_input_tokens": 1500,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": 1200,
                    "ephemeral_5m_input_tokens": 300,
                },
            }
        )
    )
    two = signals.usage_of(
        _result(usage={"cache_creation_input_tokens": 50, "cache_creation": "?"})
    )

    assert one["cache_write_1h_tokens"] == 1200
    assert two["cache_write_1h_tokens"] is None
    assert signals.add_usage(one, two)["cache_write_1h_tokens"] == 1200
