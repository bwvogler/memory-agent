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


def _reply(model: str) -> bytes:
    """One finished assistant message, as the API streams it."""
    usage = {"input_tokens": 1, "output_tokens": 1}
    message = {
        "id": "msg_stub",
        "type": "message",
        "role": "assistant",
        "model": model,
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
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "ok"},
        },
        {"type": "content_block_stop", "index": 0},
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
    """Every Messages request the CLI makes, answered by a stub."""
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            payload = b"{}"
            kind = "application/json"
            if self.path.split("?")[0] == "/v1/messages":
                request = json.loads(body)
                seen.append(request)
                payload = _reply(request["model"])
                kind = "text/event-stream"
            self.send_response(200)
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

    session = None
    async for message in claude_agent_sdk.query(
        prompt=prompt(), options=agent._options("alice", resume)
    ):
        session = getattr(message, "session_id", None) or session
    assert session, "the CLI reported no session to resume"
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
    # And it really was one continued chat, not three new ones.
    assert any(
        "message-one" in sent and "message-three" in sent
        for sent in (json.dumps(r["messages"]) for r in requests_sent)
    )
