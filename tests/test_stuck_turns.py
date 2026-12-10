"""A turn must always end, and its conversation must always be told it ended.

The failure this file pins: a conversation whose agent bubble shows the
working indicator forever while every message sent after it lands as a "you"
bubble with no reply. Three ways got there, and each is held here:

* A `git`/`bd` call in the turn's setup hung. Those awaits sat ABOVE the
  whole-turn timeout, so the turn stayed RUNNING forever - and a running turn
  for the same conversation is where app/main.py injects new messages.
* Stop cancelled a turn that was still in setup. The turn finished, but the
  `turn_failed`/`turn_done` event was only ever appended inside the agent
  loop's `finally`, so the client - which clears the indicator ONLY on one of
  those - never heard. The cancelled git/bd also kept running, holding its
  lock for the next turn to hang on.
* The process restarted mid-turn. The durable log then holds a turn with a
  start and no end, and every client replays it as running, on every load.

A fourth, quieter one: a message sent in the seconds between the turn closing
its input stream and finishing was shown and never answered.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pathlib
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import HTTPException

from app import agent, auth, kb, main
from app.conversations import ConversationRegistry, conversations
from app.turns import Registry, TurnState

if TYPE_CHECKING:
    from fastapi import Request

    from app.session_store import PostgresSessionStore


@pytest.fixture
def quiet_tail(monkeypatch):
    """The turn's tail files beads and may reflect; neither is under test."""

    async def no_signals(_turn, _slug):
        return []

    monkeypatch.setattr(agent.signals, "record_turn", no_signals)


@pytest.fixture
def short_timeout(monkeypatch):
    monkeypatch.setattr(
        agent, "config", dataclasses.replace(agent.config, turn_timeout_seconds=0.3)
    )


async def _hang(*_args, **_kwargs):
    await asyncio.Event().wait()


def _kinds(conversation_id: str, turn_id: str) -> list[str]:
    conv = conversations.get(conversation_id)
    assert conv is not None
    return [e.kind for e in conv.events if e.turn_id == turn_id]


# --- the subprocess bound ----------------------------------------------------


def test_a_hung_subprocess_is_killed_and_reported():
    async def go():
        return await kb._run("sleep", "30", timeout=0.2)

    rc, _, err = asyncio.run(asyncio.wait_for(go(), timeout=5))

    assert rc == kb.TIMED_OUT
    assert "timed out" in err


def _gone_or_zombie(pid: int) -> bool:
    status = pathlib.Path(f"/proc/{pid}/status")
    try:
        state = next(
            line
            for line in status.read_text().splitlines()
            if line.startswith("State:")
        )
    except FileNotFoundError:
        return True
    return "Z" in state


@pytest.mark.skipif(not pathlib.Path("/proc").is_dir(), reason="reads /proc")
def test_a_cancelled_subprocess_does_not_outlive_its_turn(tmp_path):
    """An orphaned git keeps .git/index.lock; an orphaned bd keeps Dolt's."""
    pidfile = tmp_path / "pid"

    async def go():
        task = asyncio.create_task(
            kb._run("sh", "-c", f"echo $$ > {pidfile}; exec sleep 30")
        )
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        pid = int(pidfile.read_text())
        for _ in range(100):
            if _gone_or_zombie(pid):
                return True
            await asyncio.sleep(0.02)
        os.kill(pid, 9)  # do not leak it past the test either way
        return False

    assert asyncio.run(go())


def test_a_savepoint_whose_add_timed_out_clears_the_stale_lock(tmp_path, monkeypatch):
    """SIGKILLed git leaves index.lock, which fails every later savepoint."""
    monkeypatch.setattr(kb, "GIT_DIR", str(tmp_path))
    lock = tmp_path / "index.lock"
    lock.write_text("")

    async def timed_out(*_argv, **_kwargs):
        return kb.TIMED_OUT, "", "git timed out after 120s"

    monkeypatch.setattr(kb, "_run", timed_out)

    assert asyncio.run(kb.create_savepoint("turn-x")) is False
    assert not lock.exists()


# --- the turn ----------------------------------------------------------------


def test_a_turn_hung_in_setup_still_times_out_and_says_so(
    monkeypatch, quiet_tail, short_timeout
):
    reg = Registry()
    turn = reg.begin(user_email="a@e.com", conversation_id="conv-hang")
    monkeypatch.setattr(agent.kb, "create_savepoint", _hang)

    async def go():
        await conversations.get_or_load("conv-hang")
        await agent.run_turn(turn, prompt="hi", user_slug="a_e_com")

    asyncio.run(asyncio.wait_for(go(), timeout=5))

    assert turn.state is TurnState.ERROR
    assert reg.running() is None  # the next message starts a turn
    assert "turn_failed" in _kinds("conv-hang", turn.id)


def test_stopping_a_turn_in_setup_tells_the_conversation(monkeypatch, quiet_tail):
    reg = Registry()
    turn = reg.begin(user_email="a@e.com", conversation_id="conv-stop")
    entered = asyncio.Event()

    async def hang(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(agent.kb, "create_savepoint", hang)

    async def go():
        await conversations.get_or_load("conv-stop")
        task = asyncio.create_task(agent.run_turn(turn, prompt="hi", user_slug="a"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(go(), timeout=5))

    assert turn.finished
    assert reg.running() is None
    kinds = _kinds("conv-stop", turn.id)
    assert "turn_done" in kinds or "turn_failed" in kinds


# --- the injection window ----------------------------------------------------


def test_a_message_after_the_input_stream_closed_is_refused_not_dropped(monkeypatch):
    fresh = Registry()
    monkeypatch.setattr(main, "registry", fresh)
    running = fresh.begin(
        user_email="a@e.com", conversation_id="conv-closing", actor_email="a@e.com"
    )
    running.inbox_closed = True

    class _Req:
        async def json(self):
            return {"message": "one more thing"}

    identity = auth.Identity(email="a@e.com", subject="s")
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            main.post_message("conv-closing", cast("Request", _Req()), identity)
        )

    assert caught.value.status_code == 409
    assert running.inbox is not None
    assert running.inbox.empty()


# --- the restart -------------------------------------------------------------


class _OrphanStore:
    def __init__(self, orphans):
        self.orphans = orphans
        self.appended: list[tuple[str, list[dict]]] = []
        self.ended: list[tuple[str, str]] = []

    async def unfinished_conversation_turns(self):
        return self.orphans

    async def max_conversation_seq(self, _conversation_id):
        return 7

    async def append_conversation_events(self, conversation_id, events):
        self.appended.append((conversation_id, events))

    async def finish_conversation_turn(self, turn_id, state):
        self.ended.append((turn_id, state))


def test_a_turn_orphaned_by_a_restart_is_closed_at_startup():
    store = _OrphanStore([("conv-r", "t-dead")])
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", store))

    closed = asyncio.run(registry.close_orphaned_turns())

    assert closed == ["t-dead"]
    assert store.ended == [("t-dead", "error")]
    [(conversation_id, events)] = store.appended
    assert conversation_id == "conv-r"
    [event] = events
    # After the durable head, so a replay delivers it after the turn it closes.
    assert event["seq"] == 8
    assert event["kind"] == "turn_failed"
    assert json.loads(event["data"])["turn_id"] == "t-dead"


def test_no_store_means_nothing_to_close():
    assert asyncio.run(ConversationRegistry().close_orphaned_turns()) == []
