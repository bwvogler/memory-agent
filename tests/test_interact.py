"""The interaction surface, and the one bug enabling Task would have introduced.

Three things here are load-bearing and would all fail silently:

* Subagent text must never reach the main reply. `_render` used to forward every
  delta regardless of `parent_tool_use_id`, so turning on `Task` would have
  spliced a subagent's tokens into the middle of a sentence the user was reading.
  No exception, no log line - just a corrupted transcript.
* A timeout must resolve, not hang. A question that waits forever on someone who
  closed the tab is worse than an unanswered one, and a permission request that
  waits forever burns the turn budget on a call nobody was going to allow.
* The structured payloads have to survive `main._sse_escape`. It rewrites
  newlines, and a payload it mangled would reach the browser as a parse error
  that looks like a network fault.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime

import pytest
from claude_agent_sdk.types import (
    AssistantMessage,
    PermissionResult,
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)

from app import agent, interact
from app.main import _sse_escape
from app.turns import Turn, TurnState


def _turn(*, interactive: bool = True) -> Turn:
    return Turn(id="t1", user_email="dev@localhost", interactive=interactive)


def _impatient(monkeypatch, **overrides) -> None:
    """Shrink the human-wait timeouts. Config is frozen, so replace it wholesale."""
    monkeypatch.setattr(
        interact, "config", dataclasses.replace(interact.config, **overrides)
    )


def _delta(text: str, parent: str | None = None) -> StreamEvent:
    return StreamEvent(
        uuid="u1",
        session_id="s1",
        event={
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": text},
        },
        parent_tool_use_id=parent,
    )


def _kinds(rendered) -> list[str]:
    return [kind for kind, _ in rendered]


async def _asked(turn: Turn) -> str:
    """Wait for the request event and return its id, then answer as the route does.

    Uses the turn's own wake mechanism rather than polling, which is also what
    the SSE handler does - `append` wakes every waiter, so this returns on the
    same signal the browser would have been woken by.
    """
    while not turn.pending:
        await turn.wait_for_change(timeout=1)
    return next(iter(turn.pending))


# --- the transcript-corruption bug -----------------------------------------


def test_main_agent_deltas_stream_as_reply_text():
    assert agent._render(_delta("hello")) == [("text_delta", "hello")]


def test_subagent_deltas_never_reach_the_reply():
    """The whole reason Task could not be enabled before this change."""
    rendered = agent._render(_delta("subagent chatter", parent="toolu_123"))

    assert _kinds(rendered) == ["agent_text"]
    payload = json.loads(rendered[0][1])
    assert payload == {"agent": "toolu_123", "text": "subagent chatter"}


def test_subagent_whole_message_text_never_reaches_the_reply():
    message = AssistantMessage(
        content=[TextBlock(text="done")], model="m", parent_tool_use_id="toolu_9"
    )
    assert _kinds(agent._render(message)) == ["agent_text"]


def test_main_agent_whole_message_text_is_the_non_streaming_fallback():
    message = AssistantMessage(content=[TextBlock(text="done")], model="m")
    assert agent._render(message) == [("text", "done")]


# --- the rest of the render vocabulary -------------------------------------


def test_thinking_is_surfaced_rather_than_dropped():
    message = AssistantMessage(
        content=[ThinkingBlock(thinking="weighing it up", signature="sig")], model="m"
    )
    assert agent._render(message) == [("thinking", "weighing it up")]


def test_a_subagents_thinking_is_not_shown_as_the_agents_own():
    message = AssistantMessage(
        content=[ThinkingBlock(thinking="hmm", signature="sig")],
        model="m",
        parent_tool_use_id="toolu_1",
    )
    assert agent._render(message) == []


def test_a_tool_call_carries_what_it_is_doing():
    message = AssistantMessage(
        content=[
            ToolUseBlock(
                id="tu1", name="Read", input={"file_path": "/mnt/kb/memory/a.md"}
            )
        ],
        model="m",
    )
    rendered = agent._render(message)

    assert _kinds(rendered) == ["tool_use"]
    payload = json.loads(rendered[0][1])
    assert payload["id"] == "tu1"
    assert payload["name"] == "Read"
    assert payload["detail"] == "memory/a.md", "the mount prefix is noise on every line"


def test_todowrite_also_emits_the_list_it_wrote():
    todos = [{"content": "read the guide", "status": "in_progress"}]
    message = AssistantMessage(
        content=[ToolUseBlock(id="tu2", name="TodoWrite", input={"todos": todos})],
        model="m",
    )
    rendered = agent._render(message)

    assert _kinds(rendered) == ["tool_use", "todo"]
    assert json.loads(rendered[1][1]) == {"todos": todos}


def test_tool_input_descriptions_are_useful_per_tool():
    assert interact.describe_tool_input("Bash", {"command": "bd ready"}) == "bd ready"
    assert (
        interact.describe_tool_input(
            "Task", {"subagent_type": "kb-query", "description": "look"}
        )
        == "kb-query: look"
    )
    assert interact.describe_tool_input("Grep", {"pattern": "tea"}) == "tea"
    # An unrecognised tool still says something rather than nothing.
    assert interact.describe_tool_input("Frobnicate", {"target": "x.md"}) == "x.md"
    assert interact.describe_tool_input("Read", None) == ""


def test_long_details_are_clipped():
    detail = interact.describe_tool_input("Bash", {"command": "echo " + "x" * 500})
    assert len(detail) == interact.MAX_DETAIL_CHARS
    assert detail.endswith("...")


# --- describe_tool_target: what the centre pane opens ----------------------


def test_a_write_into_the_kb_names_the_api_accepted_path():
    """Must be byte-identical to what /api/kb/file?path= accepts - which is
    rooted at $KB_MOUNT/memory, not $KB_MOUNT (kb.workspace_root)."""
    target = interact.describe_tool_target(
        "Write", {"file_path": "/mnt/kb/memory/recipes/x.md"}
    )
    assert target == {"kind": "kb", "path": "recipes/x.md"}


def test_an_edit_into_the_kb_root_names_a_bare_path():
    assert interact.describe_tool_target(
        "Edit", {"file_path": "/mnt/kb/memory/backlog.md"}
    ) == {"kind": "kb", "path": "backlog.md"}


def test_a_write_into_scratch_is_not_the_wiki():
    assert interact.describe_tool_target("Write", {"file_path": "/work/dev/x.md"}) == {}


def test_a_read_is_never_a_target():
    """Following every Read would flicker the pane through the whole corpus
    while the agent researches, for a call that changed nothing."""
    assert (
        interact.describe_tool_target("Read", {"file_path": "/mnt/kb/memory/a.md"})
        == {}
    )


def test_a_tool_with_no_input_has_no_target():
    assert interact.describe_tool_target("Write", None) == {}


# --- denial_detail: img-b7u, what a denied call was aimed at ---------------


def test_a_denied_kb_write_names_the_workspace_path():
    detail = interact.denial_detail(
        "Write", {"file_path": "/mnt/kb/memory/people/x.md"}
    )
    assert detail == "kb:people/x.md"


def test_a_denied_scratch_write_says_it_left_the_workspace():
    detail = interact.denial_detail("Write", {"file_path": "/work/dev/x.md"})
    assert detail == "/work/dev/x.md (outside the KB workspace)"


def test_a_denied_non_write_tool_has_no_workspace_claim():
    """Bash has no notion of 'the KB workspace' - it must not say so."""
    detail = interact.denial_detail("Bash", {"command": "bd ready"})
    assert detail == "bd ready"
    assert "workspace" not in detail


def test_a_denial_with_nothing_to_show_still_says_something():
    assert interact.denial_detail("WebFetch", {}) == "no target recorded"


# --- payloads have to survive the wire -------------------------------------


def test_structured_payloads_are_unchanged_by_sse_escaping():
    """`_sse_escape` rewrites newlines; json.dumps must never emit a raw one."""
    payload = interact.json_event(
        question="line one\nline two", options=["a\nb"], note="tab\there"
    )

    assert _sse_escape(payload) == payload
    assert json.loads(payload)["question"] == "line one\nline two"


# --- the pending-request table ---------------------------------------------


def test_a_request_cannot_be_answered_twice():
    """Two clicks on one form is an ordinary event, and must be a 409 not a 500."""

    async def scenario() -> tuple[bool, bool]:
        turn = _turn()
        turn.open_request("r1")
        return turn.resolve("r1", {"answers": ["yes"]}), turn.resolve(
            "r1", {"answers": ["no"]}
        )

    first, second = asyncio.run(scenario())
    assert first is True
    assert second is False


def test_answering_something_that_was_never_asked_is_refused():
    async def scenario() -> bool:
        return _turn().resolve("nope", {"answers": []})

    assert asyncio.run(scenario()) is False


def test_finishing_a_turn_cancels_whoever_is_waiting_on_a_human():
    """Otherwise an errored turn strands a coroutine on a future nobody resolves."""

    async def scenario() -> bool:
        turn = _turn()
        future = turn.open_request("r1")
        turn.finish(TurnState.ERROR, error="boom")
        await asyncio.sleep(0)
        return future.cancelled()

    assert asyncio.run(scenario()) is True


# --- asking ----------------------------------------------------------------


def test_an_unanswered_question_tells_the_agent_to_proceed(monkeypatch):
    """Permissive on purpose: a stalled turn is the worse failure."""
    _impatient(monkeypatch, ask_timeout_seconds=0.01)

    async def scenario() -> tuple[str, Turn]:
        turn = _turn()
        return await interact._ask(turn, {"question": "which one?"}), turn

    answer, turn = asyncio.run(scenario())

    assert "best judgement" in answer
    assert [e.kind for e in turn.events] == ["ask", "answered"]
    assert json.loads(turn.events[1].data)["timeout"] is True
    assert turn.pending == {}, "a timed-out question must not stay pending forever"


def test_an_answered_question_reaches_the_agent():
    async def scenario() -> tuple[str, Turn]:
        turn = _turn()
        asking = asyncio.create_task(interact._ask(turn, {"question": "which one?"}))
        turn.resolve(
            await _asked(turn), {"answers": ["the second"], "notes": "roughly"}
        )
        return await asking, turn

    answer, turn = asyncio.run(scenario())

    assert "the second" in answer
    assert "roughly" in answer
    assert [e.kind for e in turn.events] == ["ask", "answered"]


def test_an_empty_submission_is_no_preference_not_an_empty_answer():
    """The exact failure that makes the built-in AskUserQuestion unusable here."""
    answer = interact._format_answer({"answers": [], "notes": ""})
    assert "no preference" in answer


def test_a_machine_caller_is_told_nobody_is_there():
    async def scenario() -> tuple[str, Turn]:
        turn = _turn(interactive=False)
        return await interact._ask(turn, {"question": "which one?"}), turn

    answer, turn = asyncio.run(scenario())

    assert "no human" in answer.lower()
    assert turn.events == [], "nothing to show a browser that is not there"


# --- locating --------------------------------------------------------------


def test_a_shared_location_reaches_the_agent_and_stays_off_the_log():
    """The event log is durable and household-shared; it says only *that*."""

    async def scenario() -> tuple[str, Turn]:
        turn = _turn()
        locating = asyncio.create_task(interact._locate(turn, {"reason": "weather"}))
        turn.resolve(
            await _asked(turn),
            {"latitude": 47.3769, "longitude": 8.5417, "accuracy": 12.0},
        )
        return await locating, turn

    answer, turn = asyncio.run(scenario())

    assert "47.37690" in answer
    assert "8.54170" in answer
    assert [e.kind for e in turn.events] == ["locate", "located"]
    assert json.loads(turn.events[0].data)["reason"] == "weather"
    assert json.loads(turn.events[1].data)["shared"] is True
    assert "47.3" not in turn.events[1].data


def test_declining_to_share_is_an_answer_not_a_retry():
    async def scenario() -> tuple[str, Turn]:
        turn = _turn()
        locating = asyncio.create_task(interact._locate(turn, {"reason": "x"}))
        turn.resolve(await _asked(turn), {"declined": True})
        return await locating, turn

    answer, turn = asyncio.run(scenario())

    assert "did not share" in answer
    assert "do not call this again" in answer
    assert json.loads(turn.events[1].data)["shared"] is False


def test_a_location_nobody_sends_lets_the_turn_carry_on(monkeypatch):
    _impatient(monkeypatch, locate_timeout_seconds=0.01)

    async def scenario() -> tuple[str, Turn]:
        turn = _turn()
        return await interact._locate(turn, {"reason": "x"}), turn

    answer, turn = asyncio.run(scenario())

    assert "Proceed without it" in answer
    assert json.loads(turn.events[1].data)["timeout"] is True
    assert turn.pending == {}


def test_a_machine_caller_has_no_device_to_ask():
    async def scenario() -> tuple[str, Turn]:
        turn = _turn(interactive=False)
        return await interact._locate(turn, {"reason": "x"}), turn

    answer, turn = asyncio.run(scenario())

    assert "no device" in answer
    assert turn.events == []


def test_someone_elses_position_is_named_as_theirs():
    """Either person can press Share on a card either person can see."""
    fix = {"latitude": 1.0, "longitude": 2.0, "actor": "laura@example.com"}

    theirs = interact._format_location(fix, "brian@example.com")
    own = interact._format_location(fix, "laura@example.com")

    assert "laura@example.com's position" in theirs
    assert "laura@example.com" not in own


def test_once_a_second_person_has_spoken_no_device_answers_unasked():
    """A starts the turn, B injects "near me": A's standing consent must not fire.

    `for` is what a device set to "always" matches itself against, so it goes
    empty, and the result names whoever did press Share - even the starter.
    """

    async def scenario() -> tuple[str, Turn]:
        turn = Turn(id="t1", user_email="a@example.com", actor_email="a@example.com")
        turn.injected_by.add("b@example.com")
        locating = asyncio.create_task(interact._locate(turn, {"reason": "x"}))
        turn.resolve(
            await _asked(turn),
            {"latitude": 1.0, "longitude": 2.0, "actor": "a@example.com"},
        )
        return await locating, turn

    answer, turn = asyncio.run(scenario())

    assert json.loads(turn.events[0].data)["for"] == ""
    assert "a@example.com's position" in answer


def test_a_turn_that_is_only_ever_one_persons_names_them_for_auto_share():
    async def scenario() -> Turn:
        turn = Turn(id="t1", user_email="a@example.com", actor_email="a@example.com")
        turn.injected_by.add("a@example.com")  # their own follow-up
        locating = asyncio.create_task(interact._locate(turn, {"reason": "x"}))
        turn.resolve(await _asked(turn), {"declined": True})
        await locating
        return turn

    turn = asyncio.run(scenario())

    assert json.loads(turn.events[0].data)["for"] == "a@example.com"


def test_a_turn_stopped_mid_request_still_closes_the_card():
    """An open `locate` in the durable log is re-answered on every reload."""

    async def scenario() -> Turn:
        turn = _turn()
        locating = asyncio.create_task(interact._locate(turn, {"reason": "x"}))
        await _asked(turn)
        turn.finish(TurnState.ERROR, error="stopped")
        with pytest.raises(asyncio.CancelledError):
            await locating
        return turn

    turn = asyncio.run(scenario())

    assert [e.kind for e in turn.events] == ["locate", "located"]
    assert json.loads(turn.events[1].data)["cancelled"] is True


@pytest.mark.parametrize(
    "response",
    [
        "The person's device reports latitude 47.37690, longitude 8.54170.",
        [{"type": "text", "text": "latitude 47.37690, longitude 8.54170"}],
    ],
)
def test_the_tool_result_event_never_carries_the_position(response):
    """Whatever shape the CLI hands the result back in - it is a list today."""
    turn = _turn()
    interact._on_tool_result(
        turn,
        {
            "tool_name": interact.LOCATE_TOOL,
            "tool_use_id": "u1",
            "tool_response": response,
        },
    )

    assert "47.3" not in turn.events[0].data
    assert json.loads(turn.events[0].data)["ok"] is True


def test_a_coarse_fix_says_it_is_coarse():
    text = interact._format_location(
        {"latitude": 1.0, "longitude": 2.0, "accuracy": 25_000.0}
    )
    assert "coarse" in text


def test_the_device_time_zone_gives_the_agent_local_time():
    text = interact._format_location(
        {"latitude": 1.0, "longitude": 2.0, "timezone": "Europe/Zurich"},
        now=datetime(2026, 1, 5, 12, 0, tzinfo=UTC),
    )
    assert "Europe/Zurich (now Monday 13:00)" in text


def test_an_unknown_time_zone_is_quoted_rather_than_fatal():
    text = interact._format_location(
        {"latitude": 1.0, "longitude": 2.0, "timezone": "Not/AZone"}
    )
    assert "Not/AZone" in text


@pytest.mark.parametrize(
    "body",
    [
        {"latitude": 91, "longitude": 0},
        {"latitude": 0, "longitude": 181},
        {"latitude": float("nan"), "longitude": 0},
        {"latitude": "47.3", "longitude": 8.5},
        {"latitude": True, "longitude": 8.5},
        {"longitude": 8.5},
        {"latitude": 1, "longitude": 2, "accuracy": -1},
        {"latitude": 10**400, "longitude": 0},
    ],
)
def test_a_position_that_is_not_on_the_globe_is_refused(body):
    """It arrives from a client and would be handed to the model as fact."""
    with pytest.raises(ValueError, match=r"latitude|longitude|accuracy"):
        interact.parse_location(body)


def test_a_refusal_carries_no_coordinates_even_if_some_were_sent():
    assert interact.parse_location(
        {"declined": True, "latitude": 1, "longitude": 2}
    ) == {"declined": True}


def test_a_time_zone_that_is_not_text_is_dropped():
    assert "timezone" not in interact.parse_location(
        {"latitude": 1, "longitude": 2, "timezone": {"a": 1}}
    )


def test_a_real_fix_survives_validation():
    assert interact.parse_location(
        {"latitude": 47, "longitude": 8.5, "accuracy": 30, "timezone": "Europe/Zurich"}
    ) == {
        "latitude": 47.0,
        "longitude": 8.5,
        "accuracy": 30.0,
        "timezone": "Europe/Zurich",
    }


# --- permission ------------------------------------------------------------


class _Context:
    """A stand-in for ToolPermissionContext, whose fields we read but never set."""

    def __init__(self, **kwargs) -> None:
        defaults = {
            "title": None,
            "display_name": None,
            "description": None,
            "blocked_path": None,
            "decision_reason": None,
            "agent_id": None,
        }
        for key, value in {**defaults, **kwargs}.items():
            setattr(self, key, value)


def test_an_unapproved_tool_times_out_denied(monkeypatch):
    """Restrictive on purpose, and the opposite of the question timeout."""
    _impatient(monkeypatch, permission_timeout_seconds=0.01)

    async def scenario() -> tuple[PermissionResult, Turn]:
        turn = _turn()
        callback = interact.can_use_tool_for(turn)
        return await callback("Bash", {"command": "rm -rf /"}, _Context()), turn

    result, turn = asyncio.run(scenario())

    assert result.behavior == "deny"
    assert turn.human_denials == ["Bash"]
    assert turn.denial_details == {"Bash": ["rm -rf /"]}
    assert [e.kind for e in turn.events] == ["permission", "permission_resolved"]


def test_allowing_a_tool_records_no_denial():
    async def scenario() -> tuple[PermissionResult, Turn]:
        turn = _turn()
        callback = interact.can_use_tool_for(turn)
        deciding = asyncio.create_task(
            callback("WebFetch", {"url": "http://x"}, _Context())
        )
        turn.resolve(await _asked(turn), {"decision": "allow"})
        return await deciding, turn

    result, turn = asyncio.run(scenario())

    assert result.behavior == "allow"
    assert turn.human_denials == []


def test_a_refusal_is_recorded_as_the_humans_and_not_a_defect():
    """turn.human_denials is what stops signals filing a P1 against the person."""

    async def scenario() -> tuple[PermissionResult, Turn]:
        turn = _turn()
        callback = interact.can_use_tool_for(turn)
        deciding = asyncio.create_task(
            callback("Bash", {"command": "curl x"}, _Context())
        )
        turn.resolve(await _asked(turn), {"decision": "deny", "note": "not that one"})
        return await deciding, turn

    result, turn = asyncio.run(scenario())

    assert result.behavior == "deny"
    assert "not that one" in result.message
    assert turn.human_denials == ["Bash"]
    assert turn.denial_details == {"Bash": ["curl x"]}


def test_the_prompt_prefers_what_the_sdk_composed():
    """The CLI writes these sentences everywhere else; do not reword them here."""

    async def scenario() -> dict:
        turn = _turn()
        context = _Context(
            title="Claude wants to read foo.txt",
            display_name="Read file",
            blocked_path="/etc/passwd",
            agent_id="agent-1",
        )
        callback = interact.can_use_tool_for(turn)
        deciding = asyncio.create_task(
            callback("Read", {"file_path": "/etc/passwd"}, context)
        )
        turn.resolve(await _asked(turn), {"decision": "deny"})
        await deciding
        return json.loads(turn.events[0].data)

    payload = asyncio.run(scenario())

    assert payload["title"] == "Claude wants to read foo.txt"
    assert payload["display_name"] == "Read file"
    assert payload["blocked_path"] == "/etc/passwd"
    assert payload["agent"] == "agent-1"


def test_a_broken_permission_callback_denies_rather_than_allows(monkeypatch):
    """Fails CLOSED, unlike the guards. An approval nobody granted is worse."""

    def explode(*args, **kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(interact, "_request_permission", explode)

    async def scenario() -> tuple[PermissionResult, Turn]:
        turn = _turn()
        return await interact.can_use_tool_for(turn)("Bash", {}, _Context()), turn

    result, turn = asyncio.run(scenario())
    assert result.behavior == "deny"
    # Never appended to human_denials (the human was never asked), so this
    # denial would otherwise be `unexpected` in signals.py with no target at
    # all - worth being able to name even here.
    assert turn.denial_details == {"Bash": ["no target recorded"]}


# --- the observer hooks ----------------------------------------------------


def _run_hook(hook, payload) -> None:
    asyncio.run(hook(payload, None, None))


def test_a_failed_tool_call_is_visible():
    """It was not before: results arrive on a message _render drops wholesale."""
    turn = _turn()
    _run_hook(
        interact.tool_failure_for(turn),
        {"tool_name": "Write", "tool_use_id": "tu1", "error": "no such directory"},
    )

    assert turn.tool_failures == ["Write"]
    assert turn.tool_failure_details == {"Write": ["no such directory"]}
    payload = json.loads(turn.events[0].data)
    assert payload["ok"] is False
    assert payload["detail"] == "no such directory"


def test_an_interrupted_tool_call_is_shown_but_not_signalled():
    """A person hitting Stop mid-call is not a deployment defect - same
    distinction as OUTCOME_STOPPED vs OUTCOME_ERROR in app/signals.py."""
    turn = _turn()
    _run_hook(
        interact.tool_failure_for(turn),
        {
            "tool_name": "Write",
            "tool_use_id": "tu1",
            "error": "interrupted",
            "is_interrupt": True,
        },
    )

    assert turn.tool_failures == []
    assert turn.tool_failure_details == {}
    assert json.loads(turn.events[0].data)["ok"] is False


def test_a_successful_tool_call_is_reported_as_such():
    turn = _turn()
    _run_hook(
        interact.tool_result_for(turn),
        {"tool_name": "Read", "tool_use_id": "tu1", "tool_response": "contents"},
    )

    assert json.loads(turn.events[0].data)["ok"] is True
    assert turn.tool_failures == []


def test_subagent_lifecycle_is_recorded_on_the_turn():
    turn = _turn()
    _run_hook(
        interact.subagent_start_for(turn),
        {"agent_id": "a1", "agent_type": "kb-query"},
    )
    _run_hook(
        interact.subagent_stop_for(turn), {"agent_id": "a1", "agent_type": "kb-query"}
    )

    assert turn.subagents == [{"agent_id": "a1", "agent_type": "kb-query"}]
    assert [e.kind for e in turn.events] == ["agent_start", "agent_stop"]


def test_the_effort_level_the_cli_reports_is_kept_on_the_turn():
    """The app passes no effort, so this is the only record of which default
    the CLI applied. Every observer notes it, whatever else it is there for."""
    turn = _turn()
    assert turn.effort is None

    _run_hook(
        interact.tool_result_for(turn),
        {"tool_name": "Read", "tool_use_id": "tu1", "effort": {"level": "medium"}},
    )

    assert turn.effort == "medium"


def test_a_turn_with_no_tool_call_still_reports_its_effort():
    """The other observers fire on tools; a plain answer reaches only Stop."""
    turn = _turn()

    _run_hook(interact.effort_for(turn), {"effort": {"level": "high"}})

    assert turn.effort == "high"
    assert turn.events == []


def test_a_subagents_effort_is_not_taken_for_the_turns_own():
    """The consultant is another model at its own level; the row is about the
    main one."""
    turn = _turn()
    _run_hook(interact.effort_for(turn), {"effort": {"level": "medium"}})

    _run_hook(
        interact.tool_result_for(turn),
        {
            "tool_name": "Read",
            "tool_use_id": "tu2",
            "agent_id": "a1",
            "effort": {"level": "xhigh"},
        },
    )

    assert turn.effort == "medium"


@pytest.mark.parametrize("effort", [None, "high", {}, {"level": ""}, {"level": 3}])
def test_an_effort_field_of_another_shape_records_nothing(effort):
    """Absent on a model without effort; anything else is drift, not a level."""
    turn = _turn()

    _run_hook(interact.effort_for(turn), {"effort": effort})

    assert turn.effort is None


@pytest.mark.parametrize(
    "factory",
    [
        "tool_result_for",
        "tool_failure_for",
        "subagent_start_for",
        "subagent_stop_for",
        "effort_for",
    ],
)
def test_a_broken_observer_does_not_break_the_turn(factory):
    """Same rule as app/guards.py: fail open, never take down what you watch."""
    turn = _turn()
    hook = getattr(interact, factory)(turn)

    # A payload of the wrong type entirely, which is the shape drift these
    # hooks would hit if the SDK renamed a field.
    _run_hook(hook, {"tool_name": object(), "agent_id": object()})


# --- a tool call has to be visible before it finishes ------------------------


def _block_start(block: dict, parent: str | None = None) -> StreamEvent:
    return StreamEvent(
        uuid="u1",
        session_id="s1",
        event={"type": "content_block_start", "content_block": block},
        parent_tool_use_id=parent,
    )


def test_a_tool_call_is_announced_the_moment_it_starts():
    """The earliest possible signal, and the fix for a turn that looked hung.

    The reported case: the agent said "Reading the CSV now.", then read a large
    file. Text streams first, the AssistantMessage carrying the tool call does
    not arrive until the model's response completes, and a successful tool
    result is deliberately quiet - so nothing moved on screen for the length of
    the read. `content_block_start` carries the name and id before the arguments
    and before the tool runs, which is what closes that window.
    """
    rendered = agent._render(
        _block_start({"type": "tool_use", "id": "toolu_1", "name": "Read"})
    )

    assert _kinds(rendered) == ["tool_use"]
    payload = json.loads(rendered[0][1])
    assert payload["id"] == "toolu_1"
    assert payload["name"] == "Read"
    assert payload["detail"] == "", "the arguments have not arrived yet"


def test_the_start_and_the_completed_call_share_an_id():
    """That shared id lets the UI fill the line in rather than duplicate it."""
    start = json.loads(
        agent._render(
            _block_start({"type": "tool_use", "id": "toolu_7", "name": "Read"})
        )[0][1]
    )
    complete = json.loads(
        agent._render(
            AssistantMessage(
                content=[
                    ToolUseBlock(
                        id="toolu_7",
                        name="Read",
                        input={"file_path": "/work/dev/deck.csv"},
                    )
                ],
                model="m",
            )
        )[0][1]
    )

    assert start["id"] == complete["id"] == "toolu_7"
    assert complete["detail"] == "/work/dev/deck.csv", (
        "the second event carries the detail"
    )
    assert start["target"] == {}, "arguments are not there yet at content_block_start"
    assert complete["target"] == {}, "scratch is not the wiki"


def test_a_subagents_tool_call_is_announced_against_the_subagent():
    rendered = agent._render(
        _block_start({"type": "tool_use", "id": "toolu_2", "name": "Grep"}, parent="p1")
    )

    assert json.loads(rendered[0][1])["agent"] == "p1"


def test_a_thinking_block_start_is_not_a_tool_call():
    assert agent._render(_block_start({"type": "thinking"})) == []


def test_a_text_block_start_is_not_a_tool_call():
    assert agent._render(_block_start({"type": "text"})) == []


def test_input_json_deltas_are_not_forwarded():
    """The arguments are assembled by the SDK; we take them whole.

    Forwarding fragments would mean reimplementing describe_tool_input in
    JavaScript and keeping the two in step.
    """
    event = StreamEvent(
        uuid="u1",
        session_id="s1",
        event={
            "type": "content_block_delta",
            "delta": {"type": "input_json_delta", "partial_json": '{"file_path": "/a'},
        },
    )
    assert agent._render(event) == []


# --- what a permission card shows ------------------------------------------
#
# The one-line detail is right for a tool line and wrong for a decision: for
# an email draft it showed 200 characters of the body and nothing else.


def test_a_permission_request_carries_every_argument_not_just_the_first():
    args = interact.describe_tool_arguments(
        {"to": "a@example.com", "subject": "Hello", "body": "line one\nline two"}
    )
    assert [a["name"] for a in args] == ["to", "subject", "body"]
    assert args[2]["value"] == "line one\nline two"
    assert all("omitted" not in a for a in args)


def test_a_long_argument_is_shown_well_past_the_one_line_clip():
    body = "x" * (interact.MAX_DETAIL_CHARS * 10)
    (arg,) = interact.describe_tool_arguments({"body": body})
    assert arg["value"] == body


def test_a_cut_argument_says_how_much_is_missing():
    body = "x" * (interact.MAX_ARGUMENT_CHARS + 123)
    (arg,) = interact.describe_tool_arguments({"body": body})
    assert len(arg["value"]) == interact.MAX_ARGUMENT_CHARS
    assert arg["omitted"] == 123


def test_a_single_short_argument_is_not_repeated():
    assert interact.describe_tool_arguments({"command": "ls"}) == []
    assert interact.describe_tool_arguments(None) == []


@pytest.mark.parametrize(
    "args", [{"event_id": 12345}, {"confirm": True}, {"ids": [1]}, {"n": 3, "s": ""}]
)
def test_a_single_argument_that_is_not_a_string_is_still_shown(args):
    rows = interact.describe_tool_arguments(args)
    assert len(rows) == 1
    assert rows[0]["name"] in args


def test_structured_and_empty_arguments():
    args = interact.describe_tool_arguments(
        {"attendees": ["a@example.com", "b@example.com"], "notes": "", "all_day": True}
    )
    assert [a["name"] for a in args] == ["attendees", "all_day"]
    assert "b@example.com" in args[0]["value"]


def test_more_arguments_than_the_cap_is_stated():
    args = interact.describe_tool_arguments(
        {f"k{i}": "v" for i in range(interact.MAX_ARGUMENTS + 3)}
    )
    assert args[-1] == {"name": "...", "value": "3 more arguments"}


def test_the_permission_event_carries_the_arguments(monkeypatch):
    _impatient(monkeypatch, permission_timeout_seconds=0.01)

    async def scenario() -> Turn:
        turn = _turn()
        callback = interact.can_use_tool_for(turn)
        await callback(
            "mcp__gmail__draft_email",
            {"to": "a@example.com", "subject": "Hi", "body": "b" * 900},
            _Context(),
        )
        return turn

    turn = asyncio.run(scenario())
    payload = json.loads(turn.events[0].data)
    assert [a["name"] for a in payload["arguments"]] == ["to", "subject", "body"]
    assert payload["arguments"][2]["value"] == "b" * 900
    assert "\n" not in turn.events[0].data
