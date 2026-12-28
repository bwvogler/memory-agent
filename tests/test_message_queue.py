"""A message sent while the instance is busy waits its turn, and a reflection
gets out of the way.

Two halves. The queue (app/outbox.py, main._dispatch_outbox): a message that
used to answer 409 is accepted, drawn as queued, cancellable, and started the
moment the instance frees - still one turn at a time. And reflection, which is
never urgent: a message pauses a running one, its intact edits are kept and
logged, and it resumes its own session once nothing is queued.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import HTTPException

from app import agent, auth, evolve, main, signals
from app.conversations import conversations
from app.outbox import MAX_QUEUED, Outbox, OutboxFullError, Pending
from app.turns import Registry, TurnState

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import Request

    from app.session_store import PostgresSessionStore


class _Req:
    def __init__(self, body: dict) -> None:
        self.body = body

    async def json(self) -> dict:
        return self.body


BRIAN = auth.Identity(email="brian@e.com", subject="s")


@pytest.fixture(autouse=True)
def _fresh_conversations(monkeypatch):
    """Conversation ids repeat across these tests; their logs must not."""
    monkeypatch.setattr(conversations, "_conversations", {})


@pytest.fixture
def reg(monkeypatch):
    fresh = Registry()
    monkeypatch.setattr(main, "registry", fresh)
    monkeypatch.setattr(agent, "registry", fresh)
    monkeypatch.setattr(main, "store", None)
    return fresh


@pytest.fixture
def launched(monkeypatch):
    """Turns the dispatcher starts, without running an agent."""
    started: list[dict[str, Any]] = []

    async def fake_run_turn(turn, **kwargs):
        started.append({"turn": turn, **kwargs})

    monkeypatch.setattr(main.agent, "run_turn", fake_run_turn)
    return started


def _post(conversation_id: str, body: dict, identity=BRIAN):
    return main.post_message(conversation_id, cast("Request", _Req(body)), identity)


def _kinds(conversation_id: str) -> list[str]:
    conv = conversations.get(conversation_id)
    assert conv is not None
    return [e.kind for e in conv.events]


def _data(conversation_id: str, kind: str) -> list[dict]:
    conv = conversations.get(conversation_id)
    assert conv is not None
    return [json.loads(e.data) for e in conv.events if e.kind == kind]


# --- the queue itself ---------------------------------------------------------


def test_the_outbox_is_bounded():
    box = Outbox(max_items=2)
    box.add(Pending("c", "a@e.com", "a", "one"))
    box.add(Pending("c", "a@e.com", "a", "two"))
    with pytest.raises(OutboxFullError):
        box.add(Pending("c", "a@e.com", "a", "three"))


def test_a_full_outbox_answers_429(reg):
    reg.begin(user_email="laura@e.com", conversation_id="busy", actor_email="l@e.com")

    async def go():
        for i in range(MAX_QUEUED):
            await _post("c1", {"message": f"m{i}"})
        await _post("c1", {"message": "one too many"})

    with pytest.raises(HTTPException) as caught:
        asyncio.run(go())
    assert caught.value.status_code == 429


def test_injectable_followers_stop_at_an_attachment():
    box = Outbox()
    first = Pending("c", "a@e.com", "a", "one")
    other = Pending("d", "a@e.com", "a", "elsewhere")
    blocked = Pending("c", "a@e.com", "a", "file", decoded=[("x.csv", b"1")])
    after = Pending("c", "a@e.com", "a", "after the file")
    for item in (first, other, blocked, after):
        box.add(item)
    assert box.take_injectable("c") == [first]
    assert [i.prompt for i in box] == ["elsewhere", "file", "after the file"]


# --- posting a message ----------------------------------------------------------


def test_a_message_behind_another_conversation_is_queued_and_drawn(reg):
    reg.begin(
        user_email="laura@e.com", conversation_id="busy", actor_email="laura@e.com"
    )
    response = asyncio.run(_post("c1", {"message": "charity receipts?"}))

    body = json.loads(bytes(response.body))
    assert response.status_code == 202
    assert body["queued"] is True
    assert body["position"] == 1
    (queued,) = _data("c1", "queued")
    assert queued["queue_id"] == body["queue_id"]
    assert queued["text"] == "charity receipts?"
    assert queued["actor"] == "brian@e.com"
    assert "Laura" in queued["waiting_for"]
    # The client says "your turn" from these, since only it knows the viewer.
    assert queued["waiting_kind"] == "turn_elsewhere"
    assert queued["waiting_actor"] == "laura@e.com"
    assert "user_message" not in _kinds("c1")


def test_attachments_for_a_running_turn_queue_rather_than_refuse(reg):
    reg.begin(user_email="b@e.com", conversation_id="c1", actor_email="b@e.com")
    files = [{"name": "a.csv", "data": "YSxiCjEsMgo="}]
    response = asyncio.run(_post("c1", {"message": "and this", "files": files}))
    assert json.loads(bytes(response.body))["queued"] is True
    (queued,) = _data("c1", "queued")
    assert queued["files"] == ["a.csv"]


def test_a_follow_up_never_overtakes_a_queued_message_for_its_conversation(reg):
    running = reg.begin(
        user_email="b@e.com", conversation_id="c1", actor_email="b@e.com"
    )
    files = [{"name": "a.csv", "data": "YSxiCjEsMgo="}]
    asyncio.run(_post("c1", {"message": "with a file", "files": files}))
    response = asyncio.run(_post("c1", {"message": "and also"}))
    assert json.loads(bytes(response.body))["queued"] is True
    assert running.inbox is not None
    assert running.inbox.empty()


def test_a_queued_message_counts_as_busy_for_a_deploy(reg):
    reg.begin(user_email="laura@e.com", conversation_id="busy", actor_email="l@e.com")
    asyncio.run(_post("c1", {"message": "hi"}))
    reg.running().finish(TurnState.DONE)  # type: ignore[union-attr]

    health = json.loads(bytes(asyncio.run(main.healthz()).body))
    assert health["busy"] is True
    assert health["queued"] == 1


# --- dispatching -------------------------------------------------------------


def test_the_queue_starts_in_order_once_the_instance_frees(reg, launched):
    busy = reg.begin(
        user_email="laura@e.com", conversation_id="busy", actor_email="l@e.com"
    )

    async def go():
        a = json.loads(bytes((await _post("c1", {"message": "first"})).body))
        await _post("c2", {"message": "second"})
        await main._dispatch_outbox()  # still busy: nothing starts
        assert launched == []
        busy.finish(TurnState.DONE)
        await main._dispatch_outbox()
        await asyncio.sleep(0)
        return a

    first = asyncio.run(go())
    (only,) = launched
    assert only["prompt"] == "first"
    assert only["turn"].conversation_id == "c1"
    (started,) = _data("c1", "queue_started")
    assert started == {"queue_id": first["queue_id"], "turn_id": only["turn"].id}
    kinds = _kinds("c1")
    assert kinds.index("queue_started") < kinds.index("user_message")
    assert [p.prompt for p in main.outbox] == ["second"]


def test_follow_ups_for_the_same_conversation_join_the_started_turn(reg, launched):
    busy = reg.begin(
        user_email="laura@e.com", conversation_id="busy", actor_email="l@e.com"
    )

    async def go():
        await _post("c1", {"message": "first"})
        await _post("c1", {"message": "also this"})
        busy.finish(TurnState.DONE)
        await main._dispatch_outbox()
        await asyncio.sleep(0)

    asyncio.run(go())
    (only,) = launched
    turn = only["turn"]
    assert turn.inbox.get_nowait()[0] == "also this"
    assert len(_data("c1", "queue_started")) == 2
    assert len(main.outbox) == 0


def test_cancelling_a_queued_message(reg, launched):
    reg.begin(user_email="laura@e.com", conversation_id="busy", actor_email="l@e.com")

    async def go():
        sent = json.loads(bytes((await _post("c1", {"message": "never mind"})).body))
        result = await main.cancel_queued("c1", sent["queue_id"], BRIAN)
        with pytest.raises(HTTPException) as again:
            await main.cancel_queued("c1", sent["queue_id"], BRIAN)
        return result, again.value.status_code

    result, second = asyncio.run(go())
    assert result["text"] == "never mind"
    assert second == 409
    assert len(main.outbox) == 0
    assert _data("c1", "queue_cancelled")[0]["by"] == "brian@e.com"


def test_queued_messages_go_before_a_pending_reflection(reg, launched, monkeypatch):
    agent.defer_reflection("brian", "signal kb-1")
    reflected: list[str] = []

    async def fake_maybe_reflect(user_slug, trigger, decision=None, **_kw):
        reflected.append(trigger)
        return "r1"

    monkeypatch.setattr(agent, "maybe_reflect", fake_maybe_reflect)
    busy = reg.begin(
        user_email="l@e.com", conversation_id="busy", actor_email="l@e.com"
    )

    async def go():
        await _post("c1", {"message": "me first"})
        busy.finish(TurnState.DONE)
        await main._dispatch_outbox()
        await asyncio.sleep(0)

    asyncio.run(go())
    assert [s["prompt"] for s in launched] == ["me first"]
    assert reflected == []
    assert agent.load_pending_reflection() is not None


def test_an_idle_instance_starts_the_pending_reflection(reg, monkeypatch):
    agent.defer_reflection("brian", "signal kb-1", "a note", origins=[("c1", "t1")])
    agent.defer_reflection("brian", "flag kb-2", "another", origins=[("c2", "t2")])
    calls: list[dict] = []

    async def fake_maybe_reflect(user_slug, trigger, decision=None, **kw):
        calls.append({"trigger": trigger, **kw})
        return "r1"

    monkeypatch.setattr(agent, "maybe_reflect", fake_maybe_reflect)
    asyncio.run(main._dispatch_outbox())

    (call,) = calls
    assert call["trigger"] == "signal kb-1, flag kb-2"
    assert "a note" in call["trigger_detail"]
    assert "another" in call["trigger_detail"]
    assert call["origin"] == ("c1", "t1")
    assert call["extra_origins"] == [("c2", "t2")]
    assert call["resume"] is None
    assert agent.load_pending_reflection() is None


def test_a_signal_while_a_message_is_queued_waits_rather_than_skips(reg, monkeypatch):
    main.outbox.add(Pending("c9", "a@e.com", "a", "waiting"))
    said: list[dict] = []

    async def fake_announce(_conv, _kind, **payload):
        said.append(payload)

    async def must_not_start(*_a, **_k):
        msg = "a queued message goes first"
        raise AssertionError(msg)

    monkeypatch.setattr(agent, "announce", fake_announce)
    monkeypatch.setattr(agent, "maybe_reflect", must_not_start)
    turn = agent.Turn(id="t1", user_email="b@e.com", conversation_id="c1")
    asyncio.run(agent.reflect_on(turn, "brian", ["kb-1"]))

    assert [p["state"] for p in said] == ["waiting"]
    pending = agent.load_pending_reflection()
    assert pending is not None
    assert pending["triggers"] == ["signal kb-1"]


# --- a restart ----------------------------------------------------------------


class _QueueStore:
    def __init__(self, orphans):
        self.orphans = orphans
        self.appended: list[tuple[str, list[dict]]] = []

    async def unfinished_queued_messages(self):
        return self.orphans

    async def max_conversation_seq(self, _conversation_id):
        return 3

    async def append_conversation_events(self, conversation_id, events, *, touch=True):
        self.appended.append((conversation_id, events))
        self.touched = touch


def test_a_message_queued_before_a_restart_is_marked_dropped():
    from app.conversations import ConversationRegistry  # noqa: PLC0415

    store = _QueueStore([("conv-q", "q1")])
    registry = ConversationRegistry()
    registry.attach_store(cast("PostgresSessionStore", store))

    dropped = asyncio.run(registry.close_orphaned_queued())

    assert dropped == ["q1"]
    assert store.touched is False
    [(_, events)] = store.appended
    [event] = events
    assert event["kind"] == "queue_dropped"
    assert json.loads(event["data"])["queue_id"] == "q1"


# --- pausing a reflection -------------------------------------------------------


def test_a_message_during_a_reflection_pauses_it(reg):
    reflection = reg.begin(user_email="reflection@brian", interactive=False)
    reflection.reflection = True
    cancelled: list[bool] = []

    class _Task:
        def cancel(self):
            cancelled.append(True)

    reflection.task = _Task()  # type: ignore[assignment]
    response = asyncio.run(_post("c1", {"message": "quick question"}))

    assert json.loads(bytes(response.body))["queued"] is True
    assert reflection.preempted is True
    assert cancelled == [True]
    assert "reflection" in _data("c1", "queued")[0]["waiting_for"]


def test_a_reflection_cannot_be_stopped_outright(reg):
    reflection = reg.begin(user_email="reflection@brian", interactive=False)
    reflection.reflection = True
    reflection.task = object()  # type: ignore[assignment]
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.stop_turn(reflection.id, BRIAN))
    assert caught.value.status_code == 409


SKILL = """---
name: ingest
description: old words
---

Body.
"""

EDITED = """---
name: ingest
description: better words
---

Body.
"""


@pytest.fixture
def skill_file(tmp_path, monkeypatch):
    path = tmp_path / "skills" / "ingest" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(EDITED, encoding="utf-8")

    async def at_savepoint(_name, _path):
        return SKILL

    monkeypatch.setattr(agent.kb, "file_at_savepoint", at_savepoint)
    return path


def _paused_turn(path: Path):
    turn = agent.Turn(id="r1", user_email="reflection@brian")
    turn.reflection = True
    turn.savepoint = "reflect-r1"
    turn.session_id = "sess-1"
    turn.origin = ("c1", "t1")
    turn.evolved = [
        evolve.Change(skill="ingest", path=str(path), described=True, learned=0)
    ]
    return turn


def test_a_paused_reflection_keeps_intact_edits_and_resumes_its_session(
    skill_file, monkeypatch
):
    logged: list[tuple] = []

    async def fake_log(changes, savepoint, trigger, _records=None):
        logged.append((len(changes), savepoint, trigger))

    async def must_not_undo(_name):
        msg = "intact edits are kept"
        raise AssertionError(msg)

    consolidated: list[list] = []

    async def fake_consolidate(_slug, changes):
        consolidated.append(changes)

    monkeypatch.setattr(agent.evolve, "log_changes", fake_log)
    monkeypatch.setattr(agent.evolve, "request_consolidation", fake_consolidate)
    monkeypatch.setattr(agent.kb, "undo_to_savepoint", must_not_undo)
    turn = _paused_turn(skill_file)

    asyncio.run(agent._pause_reflection(turn, "brian", "signal kb-1", "", logged=False))

    assert turn.finished
    assert turn.terminal_reason == signals.OUTCOME_PREEMPTED
    assert logged == [(1, "reflect-r1", "signal kb-1 (paused for a message)")]
    # The resume is a new turn and never sees these edits, so the pause
    # files their consolidation bead itself.
    assert [len(c) for c in consolidated] == [1]
    pending = agent.load_pending_reflection()
    assert pending is not None
    assert pending["session_id"] == "sess-1"
    assert pending["kept"] == ["ingest: rewrote description"]
    assert pending["origins"] == [["c1", "t1"]]


def test_a_torn_edit_rolls_the_reflection_back_and_restarts_it_fresh(
    skill_file, monkeypatch
):
    skill_file.write_text("---\nname: ingest\ndescr", encoding="utf-8")
    undone: list[str] = []

    async def fake_undo(name):
        undone.append(name)
        return True

    monkeypatch.setattr(agent.kb, "undo_to_savepoint", fake_undo)
    turn = _paused_turn(skill_file)

    asyncio.run(agent._pause_reflection(turn, "brian", "signal kb-1", "", logged=False))

    assert undone == ["reflect-r1"]
    pending = agent.load_pending_reflection()
    assert pending is not None
    assert pending["session_id"] is None
    assert pending["kept"] == []


def test_an_approved_write_that_never_landed_is_not_a_change(skill_file):
    skill_file.write_text(SKILL, encoding="utf-8")
    kept, intact = asyncio.run(agent._verify_reflection_edits(_paused_turn(skill_file)))
    assert intact is True
    assert kept == []


def test_a_preempted_reflection_files_no_signal():
    turn = agent.Turn(id="r1", user_email="reflection@brian")
    turn.terminal_reason = signals.OUTCOME_PREEMPTED
    turn.state = TurnState.DONE
    assert signals._outcome(turn) == signals.OUTCOME_PREEMPTED


def test_a_resumed_reflection_passes_its_session(monkeypatch):
    agent.defer_reflection(
        "brian", "signal kb-1", session_id="sess-1", kept=["x"], paused=True
    )
    seen: list[dict] = []

    async def fake_maybe_reflect(user_slug, trigger, decision=None, **kw):
        seen.append(kw)
        return "r2"

    monkeypatch.setattr(agent, "maybe_reflect", fake_maybe_reflect)
    asyncio.run(agent.start_pending_reflection())
    assert seen[0]["resume"] == "sess-1"
    assert seen[0]["kept"] == ["x"]
    assert "x" in agent.resume_note(["x"])


def test_a_refused_start_puts_the_pending_reflection_back(monkeypatch):
    agent.defer_reflection("brian", "signal kb-1", "note")

    async def refused(*_a, **_k):
        return None

    monkeypatch.setattr(agent, "maybe_reflect", refused)
    asyncio.run(agent.start_pending_reflection())
    pending = agent.load_pending_reflection()
    assert pending is not None
    assert pending["details"] == ["note"]


def test_the_options_resume_only_when_asked(monkeypatch, tmp_path):
    # The options make the per-user CLI config dir under WORK_DIR, which is
    # not writable on CI.
    _scratch_work_dir(monkeypatch, tmp_path)
    turn = agent.Turn(id="r1", user_email="reflection@brian")
    assert agent._reflection_options("brian", turn, "").resume is None
    resumed = agent._reflection_options("brian", turn, "", resume="sess-1")
    assert resumed.resume == "sess-1"


def test_pausing_a_real_reflection_task_finishes_it_and_frees_the_instance(
    reg, monkeypatch, tmp_path
):
    """Through maybe_reflect and run_reflection, with the agent loop blocked:
    the cancel must land in run_reflection's pause branch, not its shutdown
    path, and the instance must be free for the waiting message."""
    entered = asyncio.Event()

    async def blocked_query(**_kwargs):
        entered.set()
        await asyncio.Event().wait()
        yield  # pragma: no cover - never reached

    async def ok(*_a, **_k):
        return True

    async def nothing(*_a, **_k):
        return ""

    async def zero(*_a, **_k):
        return 0

    async def no_beads(*_a, **_k):
        return []

    said: list[dict] = []

    async def fake_announce(_conv, _kind, **payload):
        said.append(payload)

    _scratch_work_dir(monkeypatch, tmp_path)
    monkeypatch.setattr(agent, "query", blocked_query)
    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.kb, "ensure_beads", lambda *_a: _false())
    monkeypatch.setattr(agent.signals, "evidence_summary", nothing)
    monkeypatch.setattr(agent.signals, "no_skill_failures", zero)
    monkeypatch.setattr(agent.signals, "record_turn", no_beads)
    monkeypatch.setattr(agent, "_settle_reflection", nothing)
    monkeypatch.setattr(agent, "announce", fake_announce)

    async def go():
        rid = await agent.maybe_reflect(
            "brian", trigger="signal kb-1", origin=("c1", "t1")
        )
        assert rid is not None
        turn = reg.get(rid)
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert agent.preempt_reflection(turn) is True
        await asyncio.wait_for(turn.task, timeout=2)
        return turn

    turn = asyncio.run(go())

    assert turn.finished
    assert turn.terminal_reason == signals.OUTCOME_PREEMPTED
    assert reg.running() is None
    assert [p["state"] for p in said] == ["started", "paused"]
    pending = agent.load_pending_reflection()
    assert pending is not None
    assert pending["triggers"] == ["signal kb-1"]
    assert pending["origins"] == [["c1", "t1"]]


def _scratch_work_dir(monkeypatch, tmp_path) -> None:
    """Point WORK_DIR at a temp dir: CI cannot create the real /work."""
    for module in (agent, agent.kb):
        monkeypatch.setattr(
            module, "config", dataclasses.replace(module.config, work_dir=str(tmp_path))
        )


async def _false() -> bool:
    return False


# --- review of PR #59 ---------------------------------------------------------


def test_pausing_a_reflection_before_its_task_runs_does_not_wedge(
    reg, monkeypatch, tmp_path
):
    """A cancel that lands before a task's first step runs none of its
    handlers. The pause must be noticed by the task itself, or the turn stays
    RUNNING and every later message queues forever."""
    _scratch_work_dir(monkeypatch, tmp_path)

    async def must_not_run(*_a, **_k):
        msg = "a reflection paused before it started must not run"
        raise AssertionError(msg)

    monkeypatch.setattr(agent, "run_reflection", must_not_run)

    async def go():
        rid = await agent.maybe_reflect("brian", trigger="t", decision="d1")
        assert rid is not None
        turn = reg.get(rid)
        assert agent.preempt_reflection(turn) is True  # before its first step
        await asyncio.sleep(0.05)
        return turn

    turn = asyncio.run(go())
    assert turn.finished
    assert turn.terminal_reason == signals.OUTCOME_PREEMPTED
    assert reg.running() is None
    pending = agent.load_pending_reflection()
    assert pending is not None
    assert pending["triggers"] == ["t"]
    assert pending["decisions"] == ["d1"]


def test_a_reflection_that_has_logged_its_changes_is_not_paused(
    reg, monkeypatch, tmp_path
):
    """Driven through run_reflection, so it fails if the line clearing
    `pausable` after log_changes goes: parked in consolidation, the
    reflection is finishing and a message must not pause it."""
    _scratch_work_dir(monkeypatch, tmp_path)
    consolidating = asyncio.Event()
    release = asyncio.Event()

    async def no_messages(**_kwargs):
        return
        yield  # pragma: no cover - makes this an async generator

    async def ok(*_a, **_k):
        return True

    async def nothing(*_a, **_k):
        return ""

    async def zero(*_a, **_k):
        return 0

    async def no_beads(*_a, **_k):
        return []

    async def parked(*_a, **_k):
        consolidating.set()
        await release.wait()

    monkeypatch.setattr(agent, "query", no_messages)
    monkeypatch.setattr(agent.kb, "create_savepoint", ok)
    monkeypatch.setattr(agent.kb, "ensure_beads", lambda *_a: _false())
    monkeypatch.setattr(agent.kb, "export_backlog", nothing)
    monkeypatch.setattr(agent.signals, "evidence_summary", nothing)
    monkeypatch.setattr(agent.signals, "no_skill_failures", zero)
    monkeypatch.setattr(agent.signals, "record_turn", no_beads)
    monkeypatch.setattr(agent.evolve, "log_changes", nothing)
    monkeypatch.setattr(agent.evolve, "request_consolidation", parked)
    monkeypatch.setattr(agent, "_settle_reflection", nothing)
    monkeypatch.setattr(agent, "announce", nothing)

    async def go():
        rid = await agent.maybe_reflect("brian", trigger="signal kb-1")
        assert rid is not None
        turn = reg.get(rid)
        await asyncio.wait_for(consolidating.wait(), timeout=2)
        refused = agent.preempt_reflection(turn)
        release.set()
        await asyncio.wait_for(turn.task, timeout=2)
        return turn, refused

    turn, refused = asyncio.run(go())
    assert refused is False
    assert turn.preempted is False
    assert turn.state is TurnState.DONE
    assert turn.terminal_reason != signals.OUTCOME_PREEMPTED
    assert agent.load_pending_reflection() is None


def test_a_shadow_answer_after_a_pause_travels_to_the_resume(monkeypatch):
    """Jev may answer after the reflection it is about was paused; the
    decision then belongs to the resume, not to the paused half."""
    settled: list = []

    async def fake_settle(decision, outcome):
        settled.append((decision, outcome))

    async def shadow(_turn, _filed):
        return True, "d1"

    monkeypatch.setattr(agent.decide, "settle", fake_settle)
    monkeypatch.setattr(agent, "_reflection_gate", shadow)
    fresh = Registry()
    monkeypatch.setattr(agent, "registry", fresh)
    paused = fresh.begin(user_email="reflection@brian", interactive=False)
    paused.reflection = True
    agent.defer_reflection("brian", "signal kb-1", paused=True, session_id="s1")
    paused.terminal_reason = signals.OUTCOME_PREEMPTED
    paused.finish(TurnState.DONE)

    turn = agent.Turn(id="t1", user_email="b@e.com")
    asyncio.run(agent._shadow_gate(turn, ["kb-1"], paused.id))

    assert settled == []
    pending = agent.load_pending_reflection()
    assert pending is not None
    assert pending["decisions"] == ["d1"]
    assert pending["triggers"] == ["signal kb-1"]


class _SlowStore:
    """get_conversation blocks until released: the await inside _launch."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def get_conversation(self, _conversation_id):
        await self.release.wait()

    async def create_conversation(self, _conversation_id, _created_by):
        """Every first message saves its chat; nothing to wait for here."""


def test_a_message_sent_while_a_queued_turn_launches_does_not_overtake(
    reg, launched, monkeypatch
):
    slow = _SlowStore()
    monkeypatch.setattr(main, "store", slow)
    busy = reg.begin(
        user_email="l@e.com", conversation_id="busy", actor_email="l@e.com"
    )

    async def go():
        await _post("c1", {"message": "first"})
        await _post("c1", {"message": "second"})
        busy.finish(TurnState.DONE)
        dispatch = asyncio.create_task(main._dispatch_outbox())
        await asyncio.sleep(0.01)  # parked inside _launch
        await _post("c1", {"message": "third"})
        slow.release.set()
        await dispatch

    asyncio.run(go())
    (only,) = launched
    inbox = only["turn"].inbox
    order = [inbox.get_nowait()[0] for _ in range(inbox.qsize())]
    assert order == ["second", "third"]
    texts = [d["text"] for d in _data("c1", "user_message")]
    assert texts == ["first", "second", "third"]
    assert len(main.outbox) == 0


def test_a_deferred_signal_reflection_still_meets_an_enforcing_gate(reg, monkeypatch):
    main.outbox.add(Pending("c9", "a@e.com", "a", "waiting"))
    said: list[dict] = []

    async def fake_announce(_conv, _kind, **payload):
        said.append(payload)

    async def skip(_turn, _filed):
        return False, "d1"

    monkeypatch.setattr(agent, "announce", fake_announce)
    monkeypatch.setattr(agent.decide, "mode", lambda _p: "enforce")
    monkeypatch.setattr(agent, "_reflection_gate", skip)
    turn = agent.Turn(id="t1", user_email="b@e.com", conversation_id="c1")
    asyncio.run(agent.reflect_on(turn, "brian", ["kb-1"]))

    assert [p["state"] for p in said] == ["skipped"]
    assert agent.load_pending_reflection() is None


def test_a_deferred_signal_reflection_carries_its_shadow_decision(reg, monkeypatch):
    main.outbox.add(Pending("c9", "a@e.com", "a", "waiting"))

    async def quiet(*_a, **_k):
        return None

    async def shadow(_turn, _filed):
        return True, "d1"

    monkeypatch.setattr(agent, "announce", quiet)
    monkeypatch.setattr(agent.decide, "mode", lambda _p: "shadow")
    monkeypatch.setattr(agent, "_reflection_gate", shadow)
    turn = agent.Turn(id="t1", user_email="b@e.com", conversation_id="c1")
    asyncio.run(agent.reflect_on(turn, "brian", ["kb-1"]))
    agent.defer_reflection("brian", "signal kb-2", decisions=["d2"])
    main.outbox.clear()

    calls: list[dict] = []

    async def fake_maybe_reflect(user_slug, trigger, decision=None, **kw):
        calls.append({"decision": decision, **kw})
        return "r1"

    monkeypatch.setattr(agent, "maybe_reflect", fake_maybe_reflect)
    asyncio.run(agent.start_pending_reflection())
    (call,) = calls
    assert call["decision"] == "d1"
    assert call["merged_decisions"] == ["d2"]


def test_a_merged_reflection_settles_every_decision(monkeypatch):
    settled: list[tuple] = []

    async def fake_settle(decision, outcome):
        settled.append((decision, outcome["result"]))

    monkeypatch.setattr(agent.decide, "settle", fake_settle)
    turn = agent.Turn(id="r1", user_email="reflection@brian")
    turn.gate_decision = "d1"
    turn.merged_decisions = ["d2"]
    turn.finish(TurnState.DONE)
    asyncio.run(agent._settle_reflection(turn))
    assert settled == [("d1", "unchanged"), ("d2", "unchanged")]


def test_a_queued_message_that_fails_to_start_is_dropped_after_starting(
    reg, launched, monkeypatch
):
    """The server's order is queued, queue_started, queue_dropped; the client
    hides rather than removes on queue_started so the drop can still be
    drawn (static/app.js)."""
    busy = reg.begin(
        user_email="l@e.com", conversation_id="busy", actor_email="l@e.com"
    )

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(main, "_stage_attachments", broken)

    async def go():
        await _post("c1", {"message": "x"})
        busy.finish(TurnState.DONE)
        await main._dispatch_outbox()

    asyncio.run(go())
    assert [k for k in _kinds("c1") if k.startswith("queue")] == [
        "queued",
        "queue_started",
        "queue_dropped",
    ]
    assert reg.running() is None


def test_a_turns_first_message_says_when_the_turn_started(reg, launched):
    """The page's elapsed clock counts from it, whenever the chat is opened."""
    asyncio.run(_post("c1", {"message": "hi"}))
    (only,) = launched
    (sent,) = _data("c1", "user_message")
    assert sent["started_at"] == only["turn"].started_at
