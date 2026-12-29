"""An injected message is placed where the agent READ it, not where it arrived.

A message sent mid-turn waits in the CLI until the agent's current step ends -
measured against the pinned CLI with a stub Messages API, a whole model reply
can stream in between. Placing it at arrival put words the agent wrote
before seeing it underneath it, as if they answered it. So the message carries
a uuid to the CLI, the CLI reports taking it in, and `agent._mark_read`
appends `user_message_read` at exactly that point in the event log.

These pin the server half. The client half (static/app.js: markUnread, the
`user_message_read` listener) has no Python tier; it was checked in a
headless browser.
"""

from __future__ import annotations

import asyncio
import json
import types

import pytest
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    UserMessage,
)

from app import agent, auth, main, mcp_server
from app.turns import Registry


@pytest.fixture
def clean_registry(monkeypatch):
    fresh = Registry()
    for module in (main, agent, mcp_server):
        monkeypatch.setattr(module, "registry", fresh)
    return fresh


def _request(body: dict):
    async def _json():
        return body

    return types.SimpleNamespace(json=_json)


def _turn(*uuids: str):
    turn = Registry().begin(user_email="a@e.com")
    turn.awaiting_read = list(uuids)
    return turn


def _reads(turn) -> list[list[str]]:
    return [
        json.loads(e.data)["message_uuids"]
        for e in turn.events
        if e.kind == "user_message_read"
    ]


def _stream_event(**kw) -> StreamEvent:
    return StreamEvent(
        uuid="frame", session_id="s", event={"type": "message_start"}, **kw
    )


# --- the route -----------------------------------------------------------


def test_an_injected_message_carries_one_uuid_everywhere(clean_registry):
    """The event the client sees, the inbox the CLI is fed from, and the list
    _mark_read checks must all name the same uuid, or nothing ever matches."""
    running = clean_registry.begin(
        user_email="a@e.com", conversation_id="conv-order", actor_email="a@e.com"
    )
    identity = auth.Identity(email="b@e.com", subject="s")

    asyncio.run(main.post_message("conv-order", _request({"message": "hi"}), identity))

    sent = running.inbox.get_nowait()[5]  # after main's seq, see _inject
    conv = main.conversations.get("conv-order")
    assert conv is not None
    event = next(e for e in conv.events if e.kind == "user_message")
    assert json.loads(event.data)["message_uuid"] == sent
    assert running.awaiting_read == [sent]


# --- what goes to the CLI -------------------------------------------------


def test_the_uuid_is_sent_to_the_cli():
    assert agent._content_message("hi", None, None, "u-1")["uuid"] == "u-1"


def test_a_message_with_no_uuid_lets_the_sdk_assign_one():
    """The SDK fills in a missing uuid itself; an empty one would be sent as is."""
    assert "uuid" not in agent._content_message("hi", None, None)


def test_the_replay_echo_is_asked_for_only_with_injection(tmp_path, monkeypatch):
    monkeypatch.setattr(
        agent,
        "config",
        types.SimpleNamespace(
            work_dir=str(tmp_path),
            kb_mount=str(tmp_path / "kb"),
            agent_model="m",
            max_turns=3,
            tool_search="true",
            consultant_model="claude-opus-5-5",
            agent_effort="medium",
        ),
    )
    monkeypatch.setattr(agent.kb, "scratch_dir_for", lambda slug: tmp_path / slug)
    (tmp_path / "a").mkdir()
    chat = Registry().begin(user_email="a@e.com", conversation_id="c")
    mcp = Registry().begin(user_email="a@e.com")

    assert "replay-user-messages" in agent._options("a", None, chat).extra_args
    assert "replay-user-messages" not in agent._options("a", None, mcp).extra_args


# --- recognising the moment it is read -------------------------------------


def test_the_replay_echo_marks_it_read():
    """The signal that matters most: a message picked up at a tool boundary
    mid-run is folded into the tool result, and NO reply frame names it -
    only this echo does, at the moment the CLI takes it in."""
    turn = _turn("u-1")
    agent._mark_read(turn, UserMessage(content=[], uuid="u-1"))
    assert _reads(turn) == [["u-1"]]
    assert turn.awaiting_read == []


def test_a_reply_frame_naming_it_marks_it_read():
    turn = _turn("u-1")
    agent._mark_read(turn, _stream_event(user_message_uuid="u-1"))
    assert _reads(turn) == [["u-1"]]


def test_the_result_is_the_backstop():
    turn = _turn("u-1")
    result = ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
        user_message_uuids=["u-0", "u-1"],
    )
    agent._mark_read(turn, result)
    assert _reads(turn) == [["u-1"]]


def test_it_is_marked_once():
    turn = _turn("u-1")
    agent._mark_read(turn, UserMessage(content=[], uuid="u-1"))
    agent._mark_read(turn, _stream_event(user_message_uuid="u-1"))
    assert _reads(turn) == [["u-1"]]


def test_two_read_together_are_one_marker_in_send_order():
    turn = _turn("u-1", "u-2")
    agent._mark_read(turn, _stream_event(user_message_uuids=["u-2", "u-1"]))
    assert _reads(turn) == [["u-1", "u-2"]]


def test_a_subagent_frame_never_marks_it_read():
    """Injected messages go to the main thread; a subagent answering its own
    prompt is not the agent having read the household's message."""
    turn = _turn("u-1")
    agent._mark_read(
        turn,
        AssistantMessage(
            content=[TextBlock(text="x")],
            model="m",
            parent_tool_use_id="toolu_1",
            user_message_uuid="u-1",
        ),
    )
    assert _reads(turn) == []
    assert turn.awaiting_read == ["u-1"]


def test_the_cli_echoing_some_other_message_changes_nothing():
    turn = _turn("u-1")
    agent._mark_read(turn, UserMessage(content=[], uuid="the-first-prompt"))
    agent._mark_read(turn, UserMessage(content=[], uuid=None))
    assert _reads(turn) == []


def test_the_uuid_from_the_inbox_is_the_one_the_cli_gets():
    """The inbox tuple carries main's seq in slot 4 and the uuid in slot 5. A
    merge that lined them up wrong would send the seq as the uuid, the SDK
    would replace it, and every injected message would sit unread until the
    turn ended - with every other test here still green."""

    async def go():
        turn = Registry().begin(user_email="a@e.com")
        turn.inbox = asyncio.Queue()
        stream = agent._input_stream(turn, "first")
        await anext(stream)
        turn.inbox.put_nowait(("follow-up", None, "b@e.com", None, 7, "u-42"))
        return await anext(stream)

    assert asyncio.run(go())["uuid"] == "u-42"
