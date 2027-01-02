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

from app import agent, auth, kb, main
from app.conversations import Conversation, ConversationRegistry, conversations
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


def test_a_savepoint_whose_add_timed_out_is_skipped_not_committed(monkeypatch):
    """Committing after a killed `git add` would record a half-staged index."""
    calls: list[tuple[str, ...]] = []

    async def timed_out(*argv, **_kwargs):
        calls.append(argv)
        return kb.TIMED_OUT, "", "git timed out after 120s"

    monkeypatch.setattr(kb, "_run", timed_out)

    assert asyncio.run(kb.create_savepoint("turn-x")) is False
    assert [c for c in calls if "commit" in c] == []


@pytest.fixture
def fake_git(tmp_path, monkeypatch):
    """A `git` on PATH that hangs, and a git dir holding the lock it 'took'."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "git"
    script.write_text("#!/bin/sh\nexec sleep 30\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    gitdir = tmp_path / "kb.git"
    gitdir.mkdir()
    monkeypatch.setattr(kb, "GIT_DIR", str(gitdir))
    lock = gitdir / "index.lock"
    lock.write_text("")
    return lock


def test_a_timed_out_git_leaves_no_stale_lock(fake_git):
    """Any git, not just `add`: a killed commit or reset leaves it too."""

    async def go():
        return await kb._run("git", "commit", timeout=0.2)

    rc, _, _ = asyncio.run(asyncio.wait_for(go(), timeout=10))

    assert rc == kb.TIMED_OUT
    assert not fake_git.exists()


def test_a_git_killed_by_stop_leaves_no_stale_lock(fake_git):
    """Stop SIGKILLs git too, and SIGKILL cannot be trapped to clean up."""

    async def go():
        task = asyncio.create_task(kb._run("git", "add", "-A"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*kb._reapers)

    asyncio.run(asyncio.wait_for(go(), timeout=10))

    assert not fake_git.exists()


def test_reaping_a_process_that_will_not_die_is_bounded(tmp_path, monkeypatch):
    """A git stuck in a FUSE call ignores SIGKILL until the call returns."""
    monkeypatch.setattr(kb, "REAP_SECONDS", 0.1)
    monkeypatch.setattr(kb, "GIT_DIR", str(tmp_path))
    lock = tmp_path / "index.lock"
    lock.write_text("")

    class _Undying:
        returncode = None

        async def wait(self):
            await asyncio.Event().wait()

    async def go():
        await kb._reap(cast("asyncio.subprocess.Process", _Undying()), ("git",))

    asyncio.run(asyncio.wait_for(go(), timeout=5))

    assert not lock.exists()


def test_a_revert_gets_a_longer_bound_and_reports_a_partial_reset(monkeypatch):
    seen: dict[str, float] = {}

    async def fake_run(*argv, **kwargs):
        if "log" in argv:
            return 0, "abc123 savepoint:turn-x\n", ""
        seen["reset"] = kwargs.get("timeout", kb.SUBPROCESS_TIMEOUT_SECONDS)
        return kb.TIMED_OUT, "", "git timed out"

    monkeypatch.setattr(kb, "_run", fake_run)

    assert asyncio.run(kb.undo_to_savepoint("turn-x")) is False
    assert seen["reset"] == kb.RESET_TIMEOUT_SECONDS > kb.SUBPROCESS_TIMEOUT_SECONDS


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
    # Its signal bead quotes what was asked, even though setup never finished.
    assert turn.prompt == "hi"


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
    conv = conversations.get("conv-stop")
    assert conv is not None
    done = json.loads(next(e.data for e in conv.events if e.kind == "turn_done"))
    assert done["stopped"] is True
    assert done["seconds"] == 0


# --- the injection window ----------------------------------------------------


def test_a_message_after_the_input_stream_closed_is_queued_not_dropped(monkeypatch):
    """Injected, it would sit behind the stream's closing None, shown and never
    answered. It used to be refused; now it waits for the next turn."""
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
    response = asyncio.run(
        main.post_message("conv-closing", cast("Request", _Req()), identity)
    )

    assert response.status_code == 202
    assert json.loads(bytes(response.body))["queued"] is True
    assert running.inbox is not None
    assert running.inbox.empty()


# --- the restart -------------------------------------------------------------


class _OrphanStore:
    def __init__(self, orphans):
        self.orphans = orphans
        self.appended: list[tuple[str, list[dict]]] = []
        self.ended: list[tuple[str, str]] = []
        self.turn_events: list[dict] = []
        self.unreadable = False

    async def unfinished_conversation_turns(self):
        return self.orphans

    async def max_conversation_seq(self, _conversation_id):
        return 7

    async def append_conversation_events(self, conversation_id, events, *, touch=True):
        self.appended.append((conversation_id, events))
        self.touched = touch

    async def finish_conversation_turn(self, turn_id, state):
        self.ended.append((turn_id, state))

    async def read_turn_events(self, _conversation_id, _turn_id):
        if self.unreadable:
            raise TimeoutError
        return self.turn_events


def test_a_turn_orphaned_by_a_restart_is_closed_at_startup():
    store = _OrphanStore([("conv-r", "t-dead")])
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", store))

    closed = asyncio.run(registry.close_orphaned_turns())

    assert closed == ["t-dead"]
    assert store.ended == [("t-dead", "error")]
    assert store.touched is False  # bookkeeping must not reorder the sidebar
    [(conversation_id, events)] = store.appended
    assert conversation_id == "conv-r"
    [event] = events
    # After the durable head, so a replay delivers it after the turn it closes.
    assert event["seq"] == 8
    assert event["kind"] == "turn_failed"
    assert json.loads(event["data"])["turn_id"] == "t-dead"


def test_a_restart_hands_back_the_question_card_its_turn_was_answering():
    store = _OrphanStore([("conv-r", "t-dead")])
    message = {"text": "My answers", "turn_id": "t-dead", "card_ref": "abc123"}
    store.turn_events = [
        {"kind": "user_message", "data": json.dumps(message)},
        {"kind": "questions_resolved", "data": json.dumps({"card_id": "abc123"})},
    ]
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", store))

    asyncio.run(registry.close_orphaned_turns())

    [(_, events)] = store.appended
    assert [e["kind"] for e in events] == ["questions_reopened", "turn_failed"]
    assert json.loads(events[0]["data"])["card_id"] == "abc123"


def test_an_orphan_whose_events_cannot_be_read_is_still_closed(monkeypatch):
    """Closed at once, so no client shows it working; only the card waits."""
    monkeypatch.setattr("app.conversations.CARD_RETRY_SECONDS", 0)
    store = _OrphanStore([("conv-r", "t-dead")])
    store.unreadable = True
    message = {"text": "My answers", "turn_id": "t-dead", "card_ref": "abc123"}
    store.turn_events = [{"kind": "user_message", "data": json.dumps(message)}]
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", store))

    async def go():
        closed = await registry.close_orphaned_turns()
        first = [e["kind"] for _, evs in store.appended for e in evs]
        store.unreadable = False  # the store comes back
        await asyncio.gather(*registry._retries)
        return closed, first

    closed, first = asyncio.run(go())
    assert closed == ["t-dead"]
    assert first == ["turn_failed"]
    kinds = [e["kind"] for _, evs in store.appended for e in evs]
    assert kinds == ["turn_failed", "questions_reopened"]


def test_no_store_means_nothing_to_close():
    assert asyncio.run(ConversationRegistry().close_orphaned_turns()) == []


# --- the retired backlog page -------------------------------------------------


def test_a_finished_turn_writes_no_backlog_page(monkeypatch, tmp_path, quiet_tail):
    """The Tasks tab replaced `memory/backlog.md` (docs/decisions/0024). A
    turn used to rewrite it on the way out; nothing may now, even with a
    ledger that has tasks to render."""
    monkeypatch.setattr(agent.kb, "workspace_root", lambda: tmp_path)
    reg = Registry()
    turn = reg.begin(user_email="a@e.com")

    async def ok(*_args, **_kwargs):
        return True

    async def some_tasks(*_args, **_kwargs):
        return [{"id": "kb-a", "title": "a", "status": "open", "priority": 1}]

    async def no_messages(**_kwargs):
        return
        yield

    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.kb, "list_beads", some_tasks)
    monkeypatch.setattr(agent, "_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "query", no_messages)

    asyncio.run(
        asyncio.wait_for(agent.run_turn(turn, prompt="hi", user_slug="a"), timeout=5)
    )

    assert turn.state is TurnState.DONE
    assert not (tmp_path / "backlog.md").exists()
    assert not hasattr(agent.kb, "export_backlog")


# --- when the input stream closes --------------------------------------------


def _conversation_turn():
    return Registry().begin(user_email="a@e.com", conversation_id="conv-input")


def test_the_input_closes_once_every_prompt_has_its_result():
    async def go():
        turn = _conversation_turn()
        turn.prompts_sent, turn.results_seen = 1, 1
        agent._after_result(turn)
        return turn

    turn = asyncio.run(go())
    assert turn.inbox_closed


def test_a_prompt_still_owed_a_run_keeps_the_input_open(monkeypatch):
    """B injected mid-reply; the CLI took it, so the inbox is already empty.

    Closing here refused every message for the whole of B's run.
    """
    monkeypatch.setattr(agent, "INPUT_IDLE_GRACE_SECONDS", 0.1)

    async def go():
        turn = _conversation_turn()
        turn.prompts_sent, turn.results_seen = 2, 1
        agent._after_result(turn)
        assert not turn.inbox_closed
        for _ in range(5):  # B's run streams
            await asyncio.sleep(0.05)
            turn.sdk_messages += 1
        await asyncio.sleep(0.15)
        return turn

    assert not asyncio.run(go()).inbox_closed


def test_a_folded_prompt_does_not_hang_the_input_open(monkeypatch):
    """The CLI may answer two prompts in one run: one result, then silence."""
    monkeypatch.setattr(agent, "INPUT_IDLE_GRACE_SECONDS", 0.1)

    async def go():
        turn = _conversation_turn()
        turn.prompts_sent, turn.results_seen = 2, 1
        agent._after_result(turn)
        await asyncio.sleep(0.2)
        return turn

    assert asyncio.run(go()).inbox_closed


# --- reflection --------------------------------------------------------------


def test_a_reflection_hung_in_setup_times_out(monkeypatch, quiet_tail, short_timeout):
    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)
    monkeypatch.setattr(agent.kb, "create_savepoint", _hang)

    async def go():
        await agent.run_reflection(turn, "a", trigger="test")

    asyncio.run(asyncio.wait_for(go(), timeout=5))

    assert turn.state is TurnState.ERROR
    assert reg.running() is None


def test_a_reflection_whose_setup_raises_still_finishes(monkeypatch, quiet_tail):
    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)

    async def boom(*_args, **_kwargs):
        msg = "no git"
        raise FileNotFoundError(msg)

    monkeypatch.setattr(agent.kb, "create_savepoint", boom)

    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "test"), timeout=5))

    assert turn.state is TurnState.ERROR
    assert reg.running() is None


# --- between begin() and spawn -----------------------------------------------


class _Body:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


def test_a_store_blip_before_spawn_still_starts_the_turn(monkeypatch):
    fresh = Registry()
    monkeypatch.setattr(main, "registry", fresh)

    class _Down:
        async def get_conversation(self, _id):
            msg = "connection lost"
            raise ConnectionError(msg)

    # A chat already in use. The first message of a new one needs the store.
    monkeypatch.setitem(
        conversations._conversations,
        "conv-blip",
        Conversation(id="conv-blip", next_seq=1),
    )
    monkeypatch.setattr(main, "store", _Down())
    started: list[str] = []

    async def fake_run_turn(turn, **_kwargs):
        started.append(turn.id)

    monkeypatch.setattr(main.agent, "run_turn", fake_run_turn)
    identity = auth.Identity(email="a@e.com", subject="s")

    async def go():
        response = await main.post_message(
            "conv-blip", cast("Request", _Body({"message": "hi"})), identity
        )
        await asyncio.sleep(0)
        return response

    response = asyncio.run(go())

    assert response.status_code == 202
    assert len(started) == 1


def test_a_failure_before_spawn_ends_the_turn_and_says_so(monkeypatch):
    fresh = Registry()
    monkeypatch.setattr(main, "registry", fresh)
    monkeypatch.setattr(main, "store", None)

    def broken_spawn(coro, **_kwargs):
        coro.close()
        msg = "no event loop capacity"
        raise RuntimeError(msg)

    monkeypatch.setattr(main, "spawn", broken_spawn)
    identity = auth.Identity(email="a@e.com", subject="s")

    with pytest.raises(RuntimeError):
        asyncio.run(
            main.post_message(
                "conv-nospawn", cast("Request", _Body({"message": "hi"})), identity
            )
        )

    assert fresh.running() is None
    conv = conversations.get("conv-nospawn")
    assert conv is not None
    assert [e.kind for e in conv.events][-1] == "turn_failed"


def test_a_tail_holding_only_a_later_message_does_not_answer_for_the_first():
    """The tail keeps the newest events, so it can hold a message injected
    into a turn and not the one that started it - the one naming the card."""
    store = _OrphanStore([])
    first = {"text": "My answers", "turn_id": "t-long", "card_ref": "abc123"}
    store.turn_events = [
        {"kind": "user_message", "data": json.dumps(first)},
        {"kind": "user_message", "data": json.dumps({"text": "and one more"})},
    ]
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", store))

    async def go():
        conv = await registry.get_or_load("conv-r")  # seq 7 is durable already
        conv.append(
            "user_message", json.dumps({"text": "and one more"}), turn_id="t-long"
        )
        return await registry.card_answered_by("conv-r", "t-long")

    assert asyncio.run(go()) == "abc123"


def test_a_tail_that_is_the_whole_conversation_is_not_second_guessed():
    store = _OrphanStore([])
    store.unreadable = True  # reading it would raise
    registry = ConversationRegistry()

    async def go():
        conv = await registry.get_or_load("conv-new")
        registry.attach_store(cast("PostgresSessionStore", store))
        conv.append("user_message", json.dumps({"text": "hello"}), turn_id="t-1")
        return await registry.card_answered_by("conv-new", "t-1")

    assert asyncio.run(go()) == ""


def test_a_revert_takes_the_pages_made_since_the_savepoint(tmp_path, monkeypatch):
    """Real git. `reset --hard` alone keeps a file git was never told about,
    which is every page the reverted turn created."""
    root = tmp_path / "memory"
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "old.md").write_text("as it was\n")
    monkeypatch.setattr(kb, "GIT_DIR", str(tmp_path / "kb.git"))
    monkeypatch.setattr(kb, "workspace_root", lambda: root)
    # Who commits, without writing a git config anywhere.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.email")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "t@example.org")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "t")

    async def go():
        rc, _, err = await kb._run("git", f"--git-dir={kb.GIT_DIR}", "init", "-q")
        assert rc == 0, err
        assert await kb.create_savepoint("turn-a")
        (root / "wiki" / "old.md").write_text("changed\n")
        (root / "wiki" / "new.md").write_text("made by the turn\n")
        (root / "wiki" / "deep").mkdir()
        (root / "wiki" / "deep" / "page.md").write_text("and a folder\n")
        rolled_back = await kb.diff_since_savepoint("turn-a")
        return rolled_back, await kb.undo_to_savepoint("turn-a")

    rolled_back, undone = asyncio.run(asyncio.wait_for(go(), timeout=60))
    assert undone is True
    # What a revert records as rolled back names the pages it deleted too,
    # not only the ones it put back.
    for name in ("old.md", "new.md", "deep/page.md"):
        assert name in rolled_back
    assert (root / "wiki" / "old.md").read_text() == "as it was\n"
    assert not (root / "wiki" / "new.md").exists()
    assert not (root / "wiki" / "deep" / "page.md").exists()


def test_a_revert_still_resets_when_the_workspace_cannot_be_staged(monkeypatch):
    calls: list[str] = []

    async def fake_run(*argv, **_kwargs):
        if "log" in argv:
            return 0, "abc123 savepoint:turn-x\n", ""
        calls.append("add" if "add" in argv else "reset")
        return (1, "", "the mount said no") if "add" in argv else (0, "", "")

    monkeypatch.setattr(kb, "_run", fake_run)

    assert asyncio.run(kb.undo_to_savepoint("turn-x")) is True
    assert calls == ["add", "reset"]
