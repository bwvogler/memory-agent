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
import contextlib
import dataclasses
import json
import os
import pathlib
import subprocess
import time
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
    gitdir = tmp_path / "kb.git"
    gitdir.mkdir()
    lock = gitdir / "index.lock"
    _fake_git(tmp_path, monkeypatch, f": > {lock}\nexec sleep 30")
    monkeypatch.setattr(kb, "GIT_DIR", str(gitdir))
    return lock


def _fake_git(tmp_path, monkeypatch, body: str) -> None:
    """Put a `git` on PATH that runs `body` - after its own start, like a real one."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "git"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")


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
        await kb._reap(
            cast("asyncio.subprocess.Process", _Undying()),
            ("git", "add", "-A"),
            started=time.time() - 60,
        )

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

    async def append_conversation_events(self, conversation_id, events, *, touch=True):
        self.appended.append((conversation_id, events))
        self.touched = touch

    async def finish_conversation_turn(self, turn_id, state):
        self.ended.append((turn_id, state))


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


def test_no_store_means_nothing_to_close():
    assert asyncio.run(ConversationRegistry().close_orphaned_turns()) == []


# --- the backlog export ------------------------------------------------------


def test_a_slow_backlog_export_does_not_fail_a_finished_reply(
    monkeypatch, quiet_tail, short_timeout
):
    reg = Registry()
    turn = reg.begin(user_email="a@e.com")

    async def ok(*_args, **_kwargs):
        return True

    async def empty(*_args, **_kwargs):
        return ""

    async def no_messages(**_kwargs):
        return
        yield

    async def slow_export(_slug):
        await asyncio.sleep(0.5)  # past the 0.3s turn timeout

    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.kb, "ensure_beads", ok)
    monkeypatch.setattr(agent.kb, "bd_prime", empty)
    monkeypatch.setattr(agent.kb, "export_backlog", slow_export)
    monkeypatch.setattr(agent, "_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "query", no_messages)

    async def go():
        await agent.run_turn(turn, prompt="hi", user_slug="a")

    asyncio.run(asyncio.wait_for(go(), timeout=5))

    assert turn.state is TurnState.DONE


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


# --- review follow-ups to #38 ------------------------------------------------
#
# Each test below failed before the fix it is named for. A revert does not go
# through Registry.begin, so its git can run beside a turn's - which is what
# makes "the lock is ours to remove" a claim that needs checking.


def test_a_killed_read_only_git_leaves_a_live_writers_lock_alone(tmp_path, monkeypatch):
    """A revert's `diff --stat` timing out must not delete a turn's live lock."""
    gitdir = tmp_path / "kb.git"
    gitdir.mkdir()
    monkeypatch.setattr(kb, "GIT_DIR", str(gitdir))
    lock = gitdir / "index.lock"
    # The diff starts, and THEN a concurrent `git add` takes the lock - so the
    # lock's age cannot tell the two apart; only the subcommand can.
    _fake_git(tmp_path, monkeypatch, f"sleep 0.1; : > {lock}; exec sleep 30")

    async def go():
        return await kb._run("git", "diff", "--stat", "abc123", timeout=0.4)

    rc, _, _ = asyncio.run(asyncio.wait_for(go(), timeout=10))

    assert rc == kb.TIMED_OUT
    assert lock.exists()


def test_a_killed_writer_leaves_an_older_lock_alone(tmp_path, monkeypatch):
    """A turn's `git add` timing out must not delete a live `reset --hard`'s lock.

    The reset took the lock before the add even started, so it cannot be the
    add's: git takes index.lock at once and fails if it is already held.
    """
    gitdir = tmp_path / "kb.git"
    gitdir.mkdir()
    monkeypatch.setattr(kb, "GIT_DIR", str(gitdir))
    lock = gitdir / "index.lock"
    lock.write_text("")
    old = time.time() - 60
    os.utime(lock, (old, old))
    _fake_git(tmp_path, monkeypatch, "exec sleep 30")

    async def go():
        return await kb._run("git", "add", "-A", timeout=0.2)

    rc, _, _ = asyncio.run(asyncio.wait_for(go(), timeout=10))

    assert rc == kb.TIMED_OUT
    assert lock.exists()


def test_a_reverts_diff_never_touches_the_shared_index(tmp_path, monkeypatch):
    """`git diff` refreshes stat info under index.lock, even read-only-looking.

    Measured on git 2.43: with stat-dirty files `diff --stat <sha>` creates
    index.lock and renames it over the index, and `--no-optional-locks` does
    not stop it. A revert runs its diff beside a turn's `git add`, so the two
    would contend for one lock - and a killed diff's lock is one that clearing
    only after writers would never clear.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(20):
        (ws / f"f{i}.md").write_text(f"{i}\n")
    gitdir = tmp_path / "kb.git"
    monkeypatch.setattr(kb, "GIT_DIR", str(gitdir))
    monkeypatch.setattr(kb, "workspace_root", lambda: ws)
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "t")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "t@example.com")
    subprocess.run([*kb._git_args(), "init", "-q"], check=True)
    assert asyncio.run(kb.create_savepoint("a"))
    (ws / "f0.md").write_text("changed\n")
    future = time.time() + 120
    for f in ws.iterdir():
        os.utime(f, (future, future))  # stat-dirty, mostly content-clean
    index = gitdir / "index"
    before = index.stat()

    stat = asyncio.run(kb.diff_since_savepoint("a"))

    after = index.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert "f0.md" in stat  # still the real diff
    assert "f1.md" not in stat
    assert sorted(p.name for p in gitdir.iterdir() if "diff-index" in p.name) == []


@pytest.mark.skipif(not pathlib.Path("/proc").is_dir(), reason="reads /proc")
def test_a_cancel_during_a_timeout_reap_still_clears_the_lock(tmp_path, monkeypatch):
    """The timeout path awaited _reap inline, so a Stop landing then skipped it."""
    gitdir = tmp_path / "kb.git"
    gitdir.mkdir()
    monkeypatch.setattr(kb, "GIT_DIR", str(gitdir))
    lock = gitdir / "index.lock"
    pidfile = tmp_path / "pid"
    _fake_git(tmp_path, monkeypatch, f"echo $$ > {pidfile}; : > {lock}; exec sleep 30")
    # A git stuck in FUSE: the kill is pending but the process does not exit,
    # so _reap sits in its bounded wait - the window a cancel can land in.
    monkeypatch.setattr(kb, "_kill", lambda _proc: None)
    monkeypatch.setattr(kb, "REAP_SECONDS", 0.6)

    async def go():
        task = asyncio.create_task(kb._run("git", "add", "-A", timeout=0.2))
        await asyncio.sleep(0.4)  # timed out; now inside the reap wait
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*kb._reapers)

    try:
        asyncio.run(asyncio.wait_for(go(), timeout=10))
    finally:
        if pidfile.exists():
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(pidfile.read_text()), 9)

    assert not lock.exists()


def test_a_child_exiting_124_is_not_reported_as_timed_out():
    rc, _, _ = asyncio.run(kb._run("sh", "-c", "exit 124"))

    assert rc == 124
    assert rc != kb.TIMED_OUT


def test_a_child_killed_by_sighup_is_not_reported_as_timed_out():
    """Why the sentinel is not -1: asyncio reports a signal death as -signum."""
    rc, _, _ = asyncio.run(kb._run("sh", "-c", "kill -HUP $$"))

    assert rc == -1
    assert rc != kb.TIMED_OUT


def _stub_reflection(monkeypatch, query_impl):
    async def ok(*_args, **_kwargs):
        return True

    async def nothing(*_args, **_kwargs):
        return ""

    async def zero(*_args, **_kwargs):
        return 0

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.kb, "ensure_beads", ok)
    monkeypatch.setattr(agent.kb, "bd_prime", nothing)
    monkeypatch.setattr(agent.kb, "export_backlog", noop)
    monkeypatch.setattr(agent.signals, "no_skill_failures", zero)
    monkeypatch.setattr(agent.signals, "evidence_summary", nothing)
    monkeypatch.setattr(agent.evolve, "request_consolidation", noop)
    monkeypatch.setattr(agent.evolve, "merge", list)
    monkeypatch.setattr(agent, "_reflection_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "query", query_impl)
    logged: list[tuple[list, str, str]] = []

    async def log_changes(changes, savepoint, trigger):
        logged.append((list(changes), savepoint, trigger))

    monkeypatch.setattr(agent.evolve, "log_changes", log_changes)
    return logged


def _accepting_query(turn_ref: list, then):
    async def fake_query(**_kwargs):
        # The write guard accepting an edit is what appends to turn.evolved,
        # and it runs mid-loop - before anything after the loop.
        turn_ref[0].evolved.append("edit to ingest")
        await then()
        return
        yield

    return fake_query


@pytest.mark.parametrize("how", ["timeout", "raises"])
def test_an_accepted_self_edit_is_logged_even_if_reflection_then_fails(
    monkeypatch, quiet_tail, short_timeout, how
):
    """An edit with no line in evolution.md is the unnoticed edit ADR 0008 fears."""
    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)

    async def boom():
        msg = "CLI exited"
        raise RuntimeError(msg)

    logged = _stub_reflection(
        monkeypatch, _accepting_query([turn], _hang if how == "timeout" else boom)
    )

    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "sig"), timeout=5))

    assert turn.state is TurnState.ERROR
    [(changes, savepoint, trigger)] = logged
    assert changes == ["edit to ingest"]
    assert savepoint == f"reflect-{turn.id}"
    assert trigger.startswith("sig")
    assert "ended in error" in trigger  # a reader must know it may be partial


def test_a_successful_reflection_logs_its_edits_once(monkeypatch, quiet_tail):
    reg = Registry()
    turn = reg.begin(user_email="reflection@a", interactive=False)

    async def fine():
        return None

    logged = _stub_reflection(monkeypatch, _accepting_query([turn], fine))

    asyncio.run(asyncio.wait_for(agent.run_reflection(turn, "a", "sig"), timeout=5))

    assert turn.state is TurnState.DONE
    assert [trigger for _, _, trigger in logged] == ["sig"]


def test_the_inbox_closes_when_the_run_ends_without_closing_it(monkeypatch, quiet_tail):
    """No final result, or a grace callback still pending: the CLI is gone.

    Anything injected during the backlog export was shown and never answered.
    """
    reg = Registry()
    turn = reg.begin(user_email="a@e.com", conversation_id="conv-ended")
    seen: dict[str, bool] = {}

    async def ok(*_args, **_kwargs):
        return True

    async def empty(*_args, **_kwargs):
        return ""

    async def no_messages(**_kwargs):
        return
        yield

    async def export(_slug):
        seen["closed"] = turn.inbox_closed

    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.kb, "ensure_beads", ok)
    monkeypatch.setattr(agent.kb, "bd_prime", empty)
    monkeypatch.setattr(agent.kb, "export_backlog", export)
    monkeypatch.setattr(agent, "_options", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "query", no_messages)

    async def go():
        await conversations.get_or_load("conv-ended")
        await agent.run_turn(turn, prompt="hi", user_slug="a")

    asyncio.run(asyncio.wait_for(go(), timeout=5))

    assert seen == {"closed": True}


def test_the_sdk_floor_keeps_stdin_open_after_our_input_ends():
    """Closing our input early must cost only a refused message, not the channel.

    From claude-agent-sdk 0.2.160 the SDK holds stdin open after the prompt
    iterable ends until the CLI reports `idle` (#1190), so the idle grace in
    agent._after_result closing our stream mid-run cannot cut off hooks, SDK
    MCP tools or can_use_tool. Below that floor it could - and `>=0.2.0` let
    a resolver pick one.
    """
    reqs = (pathlib.Path(__file__).parent.parent / "requirements.txt").read_text()
    floor = next(
        line.split(">=", 1)[1].split(",", 1)[0]
        for line in reqs.splitlines()
        if line.startswith("claude-agent-sdk>=")
    )

    assert tuple(int(x) for x in floor.split(".")) >= (0, 2, 160)
