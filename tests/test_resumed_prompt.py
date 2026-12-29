"""A chat that is continued must be sent the current system prompt.

The CLI's default is to record a session's prompt on its first request and
re-send that copy on every `resume`. `_options` rebuilt the prompt each turn
and the CLI threw it away, so an existing chat never saw an edited guide or a
skill description reflection had rewritten (docs/decisions/0004).

This runs the CLI the SDK bundles, against a stub Messages API on loopback: no
key, no network, no model. Asserting only that the option is set would pass
on a release where the option had stopped meaning anything.
"""

from __future__ import annotations

import asyncio
import json
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import claude_agent_sdk
import pytest

from app import agent

BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"


# Far above the few seconds a turn takes, and far below a CI job's limit.
TURN_TIMEOUT_SECONDS = 60


def _signature(request: dict) -> str:
    """What the stub signs thinking with: the system prompt it came from."""
    # Only the marker, since the CLI's own part of the prompt is not ours.
    return "new" if "NEW-GUIDE-TEXT" in json.dumps(request["system"]) else "old"


def _misplaced_thinking(request: dict) -> str | None:
    """The API's complaint about thinking produced under another prompt."""
    for i, message in enumerate(request["messages"]):
        blocks = message["content"] if isinstance(message["content"], list) else []
        for j, block in enumerate(blocks):
            if block["type"] == "thinking" and (
                block["signature"] != _signature(request)
            ):
                return (
                    f"messages.{i}.content.{j}: Invalid `signature` in `thinking` "
                    "block. The block is bound to a different conversation. "
                    "Remove the block, or set "
                    "`thinking.block_binding.prefix_mismatch_behavior` to "
                    '"drop_block".'
                )
    return None


def _reply(request: dict) -> bytes:
    """One finished assistant message, thinking first, as the API streams it."""
    usage = {"input_tokens": 1, "output_tokens": 1}
    message = {
        "id": "msg_stub",
        "type": "message",
        "role": "assistant",
        "model": request["model"],
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    events = [
        {"type": "message_start", "message": message},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": _signature(request)},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "ok"},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": usage,
        },
        {"type": "message_stop"},
    ]
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
    ).encode()


@pytest.fixture
def requests_sent(monkeypatch):
    """Every Messages request the CLI makes, answered by a stub.

    One carrying thinking from under another system prompt is refused, as the
    API may, and gets `"refused": True`.
    """
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            status = 200
            payload = b"{}"
            kind = "application/json"
            if self.path.split("?")[0] == "/v1/messages":
                request = json.loads(body)
                seen.append(request)
                complaint = _misplaced_thinking(request)
                request["refused"] = complaint is not None
                if complaint:
                    status = 400
                    error = {"type": "invalid_request_error", "message": complaint}
                    payload = json.dumps({"type": "error", "error": error}).encode()
                else:
                    payload = _reply(request)
                    kind = "text/event-stream"
            self.send_response(status)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):  # noqa: A002 - the base's name
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-stub")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    yield seen
    server.shutdown()
    server.server_close()


@pytest.fixture
def guide(tmp_path, monkeypatch):
    """A workspace on local disk, returning its AGENT_GUIDE.md."""
    fake = types.SimpleNamespace(
        work_dir=str(tmp_path / "work"),
        kb_mount=str(tmp_path / "kb"),
        agent_model="claude-sonnet-5-5",
        max_turns=2,
        tool_search="true",
        consultant_model="",
        agent_effort="medium",
    )
    workspace = tmp_path / "kb" / "memory"
    workspace.mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(agent, "config", fake)
    monkeypatch.setattr(agent.kb, "workspace_root", lambda: workspace)
    monkeypatch.setattr(agent.kb, "scratch_dir_for", lambda slug: scratch)
    return workspace / "AGENT_GUIDE.md"


async def _turn(text: str, resume: str | None) -> str:
    async def prompt():
        yield {
            "type": "user",
            "message": {"role": "user", "content": text},
            "parent_tool_use_id": None,
        }

    session = result = None
    async with asyncio.timeout(TURN_TIMEOUT_SECONDS):
        async for message in claude_agent_sdk.query(
            prompt=prompt(), options=agent._options("alice", resume)
        ):
            session = getattr(message, "session_id", None) or session
            if isinstance(message, claude_agent_sdk.ResultMessage):
                result = message
    assert session, "the CLI reported no session to resume"
    assert result, "the turn ended with no result"
    assert not result.is_error, result.result
    assert result.result == "ok"
    return session


def _prompt_of(requests: list[dict], text: str) -> str:
    """The system prompt sent with the turn that said `text`.

    The first request to carry it, since later turns repeat it as history. Not
    by position: the CLI makes requests of its own, such as naming the
    session, which carry no tools.
    """
    for request in requests:
        if request.get("tools") and text in json.dumps(request["messages"]):
            return json.dumps(request["system"])
    raise AssertionError(f"no request carried {text!r}")


@pytest.mark.skipif(not BUNDLED_CLI.exists(), reason="this SDK build bundles no CLI")
def test_a_continued_chat_is_sent_the_edited_guide(guide, requests_sent):
    guide.write_text("# Guide\n\nOLD-GUIDE-TEXT\n")
    session = asyncio.run(_turn("message-one", None))
    session = asyncio.run(_turn("message-two", session))

    guide.write_text("# Guide\n\nNEW-GUIDE-TEXT\n")
    asyncio.run(_turn("message-three", session))

    first, second, third = (
        _prompt_of(requests_sent, f"message-{n}") for n in ("one", "two", "three")
    )
    assert "OLD-GUIDE-TEXT" in first
    # Unchanged files must give an identical prompt, or every turn of every
    # chat would miss the prompt cache.
    assert second == first
    assert "NEW-GUIDE-TEXT" in third
    assert "OLD-GUIDE-TEXT" not in third
    # The edit made the earlier thinking unusable, and the turn survived it:
    # `_turn` asserts it succeeded, this that it was refused first.
    assert [r["refused"] for r in requests_sent if r.get("tools")] == [
        False,
        False,
        True,
        False,
    ]
    # And it really was one continued chat, not three new ones.
    assert any(
        "message-one" in sent and "message-three" in sent
        for sent in (json.dumps(r["messages"]) for r in requests_sent)
    )


def test_a_failed_read_keeps_the_last_guide(guide, monkeypatch):
    """One bad read must not strip an existing chat of its conventions."""
    guide.write_text("# Guide\n\nHOUSE-RULE\n")
    assert "HOUSE-RULE" in agent._read_guide()

    def broken(*args, **kwargs):
        raise OSError("Input/output error")

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", broken)
        assert "HOUSE-RULE" in agent._read_guide()

    guide.unlink()
    monkeypatch.setattr(agent.kb, "is_mounted", lambda: False)
    assert "HOUSE-RULE" in agent._read_guide(), "the mount went away"

    # Deleted from a live mount is an edit, and is not undone from memory -
    # nor brought back by a later failure.
    monkeypatch.setattr(agent.kb, "is_mounted", lambda: True)
    assert agent._read_guide() == ""
    monkeypatch.setattr(agent.kb, "is_mounted", lambda: False)
    assert agent._read_guide() == ""
