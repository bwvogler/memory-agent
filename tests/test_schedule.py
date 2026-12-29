"""What runs on a timer: when it is due, who may set it up, and how it ends.

The SQL is stubbed here and exercised for real in tests/test_container.py; what
these pin is everything decided in Python - the calendar arithmetic, who gets a
permission card, and that a run goes through the one door every turn does.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import HTTPException

from app import agent, auth, chat_search, interact, kb, main, schedule, signals
from app.config import config
from app.conversations import conversations
from app.outbox import Pending
from app.turns import Registry, Turn, TurnState

ZURICH = {"timezone": "Europe/Zurich"}
CONV = "c" * 32


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


# --- when -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "after", "due"),
    [
        # Winter, then summer: 19:00 stays 19:00 on the wall.
        ({"every": "daily", "at": "19:00"}, _utc(2027, 1, 5, 12), _utc(2027, 1, 5, 18)),
        ({"every": "daily", "at": "19:00"}, _utc(2027, 7, 5, 12), _utc(2027, 7, 5, 17)),
        # Exactly due is not due again.
        ({"every": "daily", "at": "19:00"}, _utc(2027, 1, 5, 18), _utc(2027, 1, 6, 18)),
        # 02:30 does not exist on 28 March 2027: an hour later by the clock.
        (
            {"every": "daily", "at": "02:30"},
            _utc(2027, 3, 28),
            _utc(2027, 3, 28, 1, 30),
        ),
        # 02:30 happens twice on 31 October 2027: the first, and only once.
        (
            {"every": "daily", "at": "02:30"},
            _utc(2027, 10, 30, 12),
            _utc(2027, 10, 31, 0, 30),
        ),
        (
            {"every": "daily", "at": "02:30"},
            _utc(2027, 10, 31, 0, 30),
            _utc(2027, 11, 1, 1, 30),
        ),
        # 5 January 2027 is a Tuesday.
        (
            {"every": "weekly", "weekday": "sunday", "at": "19:00"},
            _utc(2027, 1, 5),
            _utc(2027, 1, 10, 18),
        ),
        (
            {"every": "weekly", "weekday": "tuesday", "at": "08:00"},
            _utc(2027, 1, 5, 12),
            _utc(2027, 1, 12, 7),
        ),
        (
            {"every": "monthly", "day": 28, "at": "08:00"},
            _utc(2027, 12, 30),
            _utc(2028, 1, 28, 7),
        ),
        (
            {"every": "once", "date": "2027-01-06", "at": "08:00"},
            _utc(2027, 1, 5),
            _utc(2027, 1, 6, 7),
        ),
        (
            {"every": "once", "date": "2027-01-06", "at": "08:00"},
            _utc(2027, 1, 7),
            None,
        ),
    ],
)
def test_next_run(spec, after, due):
    assert schedule.next_run({**spec, **ZURICH}, after) == due


def test_the_local_day_is_the_zones_not_utcs():
    """23:30 UTC on Monday is already Tuesday in Auckland."""
    spec = {
        "every": "weekly",
        "weekday": "tuesday",
        "at": "23:00",
        "timezone": "Pacific/Auckland",
    }
    assert schedule.next_run(spec, _utc(2027, 1, 4, 23, 30)) == _utc(2027, 1, 5, 10)


@pytest.mark.parametrize(
    "bad",
    [
        {"every": "hourly", "at": "19:00", **ZURICH},
        {"every": "daily", "at": "7pm", **ZURICH},
        {"every": "daily", "at": "24:00", **ZURICH},
        {"every": "daily", "at": "19:00"},
        {"every": "daily", "at": "19:00", "timezone": "Mars/Base"},
        {"every": "daily", "at": "19:00", "timezone": "../../etc/passwd"},
        {"every": "weekly", "at": "19:00", **ZURICH},
        {"every": "monthly", "at": "19:00", "day": 31, **ZURICH},
        {"every": "once", "at": "19:00", "date": "soon", **ZURICH},
    ],
)
def test_a_malformed_time_is_refused(bad):
    with pytest.raises(schedule.ScheduleError):
        schedule.parse_spec(bad)


def test_a_partial_change_keeps_the_rest():
    current = schedule.parse_spec({"every": "daily", "at": "19:00", **ZURICH})
    assert schedule.changed_spec(current, {"at": "08:00"}) == {**current, "at": "08:00"}
    assert schedule.changed_spec(current, {"new_name": "x"}) is None


# --- quiet, or not ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("events", "quiet"),
    [
        ([("text_delta", "NOTHING TO"), ("text_delta", " REPORT")], True),
        ([("text", "`NOTHING TO REPORT`.")], True),
        # Narration before a tool call is not the reply.
        (
            [
                ("text_delta", "Checking."),
                ("tool_use", '{"name": "Read"}'),
                ("text_delta", "NOTHING TO REPORT"),
            ],
            True,
        ),
        # It changed a page, so there is something to look at.
        (
            [
                ("tool_use", '{"name": "Write", "target": {"path": "wiki/a.md"}}'),
                ("text_delta", "NOTHING TO REPORT"),
            ],
            False,
        ),
        # close_question has no target; its event is the only trace.
        (
            [
                ("tool_use", '{"name": "mcp__ask__close_question"}'),
                ("kb_removed", '{"path": "wiki/questions/a.md"}'),
                ("text_delta", "NOTHING TO REPORT"),
            ],
            False,
        ),
        ([("text_delta", "NOTHING TO REPORT except the boiler")], False),
        ([], False),
    ],
)
def test_is_quiet(events, quiet):
    assert schedule.is_quiet(events) is quiet


def _ended(state=TurnState.DONE, reason="completed", **kw) -> Turn:
    turn = Turn(id="t", user_email="b@e.com", conversation_id=CONV, **kw)
    turn.terminal_reason = reason
    turn.finish(state)
    return turn


def test_how_a_run_ended():
    quiet = [("text_delta", schedule.QUIET)]
    assert schedule.outcome(_ended(), quiet) == "quiet"
    assert schedule.outcome(_ended(), [("text_delta", "Rain.")]) == "done"
    # A failed run is failed whatever it managed to say first.
    assert schedule.outcome(_ended(TurnState.ERROR, "error"), quiet) == "failed"
    stopped = _ended(reason=signals.OUTCOME_STOPPED)
    assert schedule.outcome(stopped, quiet) == "stopped"


@pytest.fixture(autouse=True)
def scratch(monkeypatch, tmp_path):
    """Building a turn's options makes its scratch directory, and the default
    /work is writable here only for root."""
    for module in (agent, kb):
        here = dataclasses.replace(module.config, work_dir=str(tmp_path / "work"))
        monkeypatch.setattr(module, "config", here)


# --- who may set one up -------------------------------------------------------------

ADD = {
    "name": "Week",
    "prompt": "Prepare it.",
    "every": "daily",
    "at": "19:00",
} | ZURICH


def _gate(turn: Turn | None, tool: str, args: dict) -> str | None:
    out = asyncio.run(
        schedule.gate_for(turn)({"tool_name": tool, "tool_input": args}, None, None)
    )
    return (out.get("hookSpecificOutput") or {}).get("permissionDecisionReason")


def _turn(**kw) -> Turn:
    return Turn(id="t", user_email="b@e.com", conversation_id=CONV, **kw)


def test_only_reading_is_pre_approved():
    """The permission card is the approval; allowlisting a write removes it."""
    opts = agent._options("b", None, _turn())
    assert "mcp__schedule__list" in opts.allowed_tools
    for name in schedule.WRITE_TOOLS:
        assert name not in opts.allowed_tools
    assert not [
        t for t in opts.allowed_tools if t in ("mcp__schedule", "mcp__schedule__*")
    ]


def test_a_reflection_has_no_schedule_server():
    opts = agent._reflection_options("b", _turn())
    assert schedule.SERVER not in cast("dict", opts.mcp_servers)


def test_a_watched_turn_reaches_the_card():
    assert _gate(_turn(), "mcp__schedule__add", ADD) is None


@pytest.mark.parametrize(
    "args", [{**ADD, "timezone": ""}, {**ADD, "prompt": "x" * 2001}]
)
def test_a_request_that_cannot_work_never_reaches_a_person(args):
    assert "Not asked for approval yet" in (
        _gate(_turn(), "mcp__schedule__add", args) or ""
    )


@pytest.mark.parametrize("name", schedule.WRITE_TOOLS)
def test_an_unattended_or_planning_turn_may_change_nothing(name):
    planning = _turn()
    planning.plan_mode = True
    for turn in (_turn(interactive=False), planning, None):
        assert "Refused" in (_gate(turn, name, ADD) or "")
    assert _gate(_turn(interactive=False), "mcp__schedule__list", {}) is None


def test_every_turn_carries_the_gate():
    async def ask(turn):
        reasons = []
        hooks = cast("dict[str, Any]", agent._options("b", None, turn).hooks)
        for matcher in hooks["PreToolUse"]:
            for hook in matcher.hooks:
                out = await hook(
                    {"tool_name": "mcp__schedule__add", "tool_input": ADD}, None, None
                )
                specific = out.get("hookSpecificOutput") or {}
                reasons.append(specific.get("permissionDecisionReason") or "")
        return "".join(reasons)

    assert "nobody is present" in asyncio.run(ask(_turn(interactive=False)))
    assert asyncio.run(ask(_turn())) == ""


@pytest.mark.parametrize("interactive", [True, False])
def test_the_tool_refuses_too_if_the_hook_failed_open(monkeypatch, interactive):
    made = []
    tools: dict[str, Any] = {}

    async def create(who, args):
        made.append((who, args["name"]))
        raise schedule.ScheduleError("stop here")

    def server(_name, tools: list) -> None:
        tools_by_name.update({t.name: t for t in tools})

    tools_by_name = tools
    monkeypatch.setattr(schedule, "create", create)
    monkeypatch.setattr(schedule, "create_sdk_mcp_server", server)
    schedule.server_for(_turn(interactive=interactive, actor_email="laura@e.com"))
    result = asyncio.run(tools["add"].handler(ADD))
    assert result["is_error"]
    # Whoever spoke, not whoever's scratch directory it is.
    assert made == ([("laura@e.com", "Week")] if interactive else [])


def test_a_deletion_must_name_what_it_deletes(monkeypatch):
    """The card shows the arguments; an id alone tells nobody which it is."""

    async def get(_id):
        return {"id": "sch-1", "name": "Week", "spec": {}}

    monkeypatch.setattr(kb, "get_schedule", get)
    remove = "mcp__schedule__remove"
    assert _gate(_turn(), remove, {"id": "sch-1", "name": "Week"}) is None
    assert "'Week'" in (_gate(_turn(), remove, {"id": "sch-1", "name": "Bins"}) or "")


def test_the_whole_prompt_is_on_the_card():
    assert schedule.MAX_PROMPT_CHARS <= interact.MAX_ARGUMENT_CHARS


# --- running one ----------------------------------------------------------------------


class Store:
    """The schedule tables, as far as main and schedule.py can tell."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = {
            "id": "sch-1",
            "name": "Week",
            "prompt": "Prepare the week.",
            "spec": schedule.parse_spec({"every": "daily", "at": "19:00", **ZURICH}),
            "created_by": "brian@e.com",
            "conversation_id": CONV,
            "enabled": True,
            "next_run_at": datetime.now(UTC) - timedelta(minutes=5),
        }
        self.claims: list[dict] = []
        self.finished: list[tuple] = []
        self.state = "started"
        self.pauses = False

    async def summary(self):
        due = self.row["next_run_at"] if self.row["enabled"] else None
        return {"count": 1, "next_run_at": due, "last_run": None}

    async def next_due(self):
        due = self.row["next_run_at"]
        return dict(self.row) if due and due <= datetime.now(UTC) else None

    async def claim(self, _id, due_at, next_run_at, **kw):
        if self.row["next_run_at"] != due_at:
            return None
        self.row["next_run_at"] = next_run_at
        self.claims.append({"due_at": due_at, "next": next_run_at, **kw})
        return {
            "run_id": kw["run_id"],
            "state": self.state,
            "due_at": due_at,
            "retry": False,
        }

    async def finish(self, run_id, state, error, **_kw):
        self.finished.append((run_id, state, error))
        return self.pauses


@pytest.fixture
def ran(monkeypatch):
    started: list[dict[str, Any]] = []

    async def fake_run_turn(turn, **kwargs):
        started.append({"turn": turn, **kwargs})
        turn.append("text_delta", schedule.QUIET)
        turn.terminal_reason = "completed"
        turn.finish(TurnState.DONE)

    monkeypatch.setattr(main.agent, "run_turn", fake_run_turn)
    return started


@pytest.fixture
def table(monkeypatch):
    store = Store()
    monkeypatch.setattr(kb, "schedule_summary", store.summary)
    monkeypatch.setattr(kb, "next_due_schedule", store.next_due)
    monkeypatch.setattr(kb, "claim_schedule", store.claim)
    monkeypatch.setattr(kb, "finish_schedule_run", store.finish)
    monkeypatch.setattr(schedule, "_state", {"state": "unknown"})
    monkeypatch.setattr(schedule, "_next_due", None)
    monkeypatch.setattr(schedule, "_check_at", 0.0)
    monkeypatch.setattr(schedule, "_closing", False)
    monkeypatch.setattr(schedule, "_misses", 0)
    monkeypatch.setattr(schedule, "_missed_at", 0.0)
    monkeypatch.setattr(schedule, "_retry_at", 0.0)
    monkeypatch.setattr(schedule, "_FINISH_DELAYS", (0.0, 0.0))
    return store


@pytest.fixture
def reg(monkeypatch):
    fresh = Registry()
    monkeypatch.setattr(main, "registry", fresh)
    monkeypatch.setattr(agent, "registry", fresh)
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(conversations, "_conversations", {})
    monkeypatch.setattr(main.outbox, "_items", type(main.outbox._items)())
    return fresh


@pytest.fixture
def news(monkeypatch):
    marked: list[str] = []

    async def mark(conversation_id):
        marked.append(conversation_id)

    monkeypatch.setattr(conversations, "mark_news", mark)
    return marked


async def _dispatch() -> None:
    await main._dispatch_outbox()
    for _ in range(20):
        await asyncio.sleep(0)


def _events(kind: str) -> list[dict]:
    conv = conversations.get(CONV)
    return [json.loads(e.data) for e in conv.events if e.kind == kind] if conv else []


def test_a_due_schedule_runs_unattended_in_its_own_chat(reg, table, ran, news):
    asyncio.run(_dispatch())

    (run,) = ran
    turn = run["turn"]
    assert not turn.interactive
    assert (turn.scheduled, turn.kind) == ("sch-1", "scheduled")
    assert turn.conversation_id == CONV
    assert run["prompt"] == "Prepare the week."
    assert run["resume"] is None
    assert "nobody is present" in run["edit_note"]
    assert _events("user_message")[0]["scheduled"] == "Week"
    # Quiet: recorded, and nobody is told.
    assert [f[1] for f in table.finished] == ["quiet"]
    assert news == []


def test_a_run_never_resumes_the_chats_session(reg, table, ran, news, monkeypatch):
    class Sessions:
        async def get_conversation(self, _id):
            return {"session_id": "last-week"}

    monkeypatch.setattr(main, "store", Sessions())
    asyncio.run(_dispatch())
    assert ran[0]["resume"] is None


def test_a_missed_week_is_one_run(reg, table, ran, news):
    table.row["next_run_at"] = datetime.now(UTC) - timedelta(days=7)

    async def go():
        await _dispatch()
        await _dispatch()

    asyncio.run(go())
    assert len(ran) == 1
    assert table.claims[0]["next"] > datetime.now(UTC)
    assert "168 hours late" in ran[0]["edit_note"]


def test_a_persons_message_goes_first(reg, table, ran, news):
    main.outbox.add(Pending("d" * 32, "laura@e.com", "laura", "hello"))
    asyncio.run(_dispatch())
    assert ran[0]["prompt"] == "hello"


def test_nothing_starts_while_a_turn_runs(reg, table, ran, news):
    reg.begin(user_email="laura@e.com", conversation_id="x", actor_email="laura@e.com")
    asyncio.run(_dispatch())
    assert ran == []
    assert table.claims == []


def test_a_message_never_joins_a_scheduled_run():
    item = Pending(CONV, "laura@e.com", "laura", "what about Tuesday?")
    running = _turn(interactive=False)
    assert item.joins(running)
    running.scheduled = "sch-1"
    assert not item.joins(running)


def test_news_and_failure_mark_the_chat(table, news, monkeypatch):
    monkeypatch.setattr(conversations, "_conversations", {})
    run = {**table.row, "run_id": "r"}

    async def go():
        await schedule.finish(run, _ended())  # said something else than QUIET
        await schedule.finish(run, _ended(TurnState.ERROR, "error"))
        await schedule.finish(run, _ended(reason=signals.OUTCOME_STOPPED))

    asyncio.run(go())
    assert [f[1] for f in table.finished] == ["done", "failed", "stopped"]
    assert news == [CONV, CONV]


def test_the_failure_that_pauses_says_so_once(table, news, monkeypatch):
    monkeypatch.setattr(conversations, "_conversations", {})
    table.pauses = True
    asyncio.run(
        schedule.finish({**table.row, "run_id": "r"}, _ended(TurnState.ERROR, "error"))
    )
    assert "Paused after 3" in _events("schedule_note")[0]["text"]
    assert news == [CONV]


def test_over_the_cap_it_says_so_and_frees_the_instance(reg, table, ran, news):
    table.state = "skipped"
    asyncio.run(_dispatch())
    assert ran == []
    assert reg.running() is None
    assert "Skipped" in _events("schedule_note")[0]["text"]
    assert news == [CONV]


def test_a_claim_that_fails_frees_the_instance_and_backs_off(
    reg, table, ran, news, monkeypatch
):
    tries = []

    async def boom(*_a, **_k):
        tries.append(1)
        raise OSError

    monkeypatch.setattr(kb, "claim_schedule", boom)
    asyncio.run(_dispatch())
    assert ran == []
    assert reg.running() is None
    # Still busy, so the timer holds the machine for the retry - which is not
    # made on the next poll.
    assert schedule.due_now()
    asyncio.run(_dispatch())
    assert len(tries) == 1

    # A database that stays down does not hold it for ever, and is still tried.
    for _ in range(schedule.HOLD_MISSES):
        monkeypatch.setattr(schedule, "_retry_at", 0.0)
        asyncio.run(_dispatch())
    assert not schedule.due_now()
    assert len(tries) == 1 + schedule.HOLD_MISSES

    monkeypatch.setattr(schedule, "_retry_at", 0.0)
    monkeypatch.setattr(kb, "claim_schedule", table.claim)
    asyncio.run(_dispatch())
    assert len(ran) == 1
    assert schedule._misses == 0


def test_an_old_outage_does_not_cost_the_next_wake_its_hold(table, monkeypatch):
    asyncio.run(schedule.refresh())
    for _ in range(schedule.HOLD_MISSES):
        schedule.back_off()
    assert not schedule.due_now()

    # Suspended since; the tick that wakes it must be told to stay.
    now = time.time()
    later = now + schedule.MISS_EXPIRY_SECONDS + 1
    monkeypatch.setattr(schedule.time, "time", lambda: later)
    assert schedule.due_now()
    schedule.back_off()
    assert schedule.due_now()  # and it counts from the start again


def test_misses_end_with_the_schedule_they_were_about(table, monkeypatch):
    asyncio.run(schedule.refresh())
    for _ in range(schedule.HOLD_MISSES):
        schedule.back_off()
    monkeypatch.setattr(schedule, "_retry_at", 0.0)

    async def gone():
        return None

    monkeypatch.setattr(kb, "next_due_schedule", gone)
    assert asyncio.run(schedule.due()) is None
    assert schedule.due_now()  # whatever falls due next is held for


def test_a_write_the_buffer_has_dropped_is_still_news(table, news, monkeypatch):
    """The in-memory tail keeps the newest events; the store has them all."""
    monkeypatch.setattr(conversations, "_conversations", {})
    stored = [
        {"kind": "tool_use", "data": '{"name": "Write", "target": {"path": "a.md"}}'},
        {"kind": "text_delta", "data": schedule.QUIET},
    ]

    async def turn_events(_conv, _turn):
        return stored

    monkeypatch.setattr(conversations, "turn_events", turn_events)
    run = {**table.row, "run_id": "r"}

    async def go():
        conv = await conversations.get_or_load(CONV)
        conv.append("text_delta", schedule.QUIET, turn_id="t")
        await schedule.finish(run, _ended())
        stored.clear()  # no store, or a fault: the tail answers
        await schedule.finish(run, _ended())

    asyncio.run(go())
    assert [f[1] for f in table.finished] == ["done", "quiet"]
    assert news == [CONV]


@pytest.mark.parametrize("ours", [True, False, None])
def test_a_skill_change_marks_only_a_schedules_chat(news, monkeypatch, ours):
    async def is_schedule_chat(_conv):
        if ours is None:
            raise OSError
        return ours

    monkeypatch.setattr(kb, "is_schedule_chat", is_schedule_chat)
    asyncio.run(schedule.mark_skill_change(CONV))
    assert news == ([] if ours is False else [CONV])


def test_a_one_time_schedule_that_was_missed_cannot_be_resumed(monkeypatch):
    spec = schedule.parse_spec(
        {"every": "once", "at": "09:00", "date": "2020-01-01", **ZURICH}
    )

    async def get_schedule(_id):
        return {"id": "sch-1", "spec": spec, "next_run_at": None}

    async def update_schedule(*_a, **_k):
        raise AssertionError

    monkeypatch.setattr(kb, "get_schedule", get_schedule)
    monkeypatch.setattr(kb, "update_schedule", update_schedule)
    who = auth.Identity(email="b@e.com", subject="b")

    class Req:
        async def json(self):
            return {"enabled": True}

    with pytest.raises(HTTPException) as refused:
        asyncio.run(main.schedule_change("sch-1", cast("Any", Req()), who))
    assert refused.value.status_code == 409
    assert "already passed" in refused.value.detail


def test_a_shutdown_leaves_the_run_for_the_next_process(table, news, monkeypatch):
    """The cancel a shutdown sends looks like Stop; recorded as that, the run
    would never be repeated."""
    monkeypatch.setattr(schedule, "_closing", True)
    asyncio.run(
        schedule.finish(
            {**table.row, "run_id": "r"}, _ended(reason=signals.OUTCOME_STOPPED)
        )
    )
    assert table.finished == []


def test_a_finish_that_fails_once_is_tried_again(table, news, monkeypatch):
    monkeypatch.setattr(conversations, "_conversations", {})
    real, calls = table.finish, []

    async def flaky(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise OSError
        return await real(*a, **k)

    monkeypatch.setattr(kb, "finish_schedule_run", flaky)
    asyncio.run(schedule.finish({**table.row, "run_id": "r"}, _ended()))
    assert len(table.finished) == 1


def test_turned_off_means_nothing_is_read_or_run(reg, table, ran, monkeypatch):
    monkeypatch.setattr(
        schedule, "config", type("C", (), {"schedule_max_runs_per_day": 0})()
    )

    async def touched():
        raise AssertionError

    monkeypatch.setattr(kb, "schedule_summary", touched)
    asyncio.run(_dispatch())
    assert ran == []
    assert schedule.refusal(_turn()) is not None


def test_idle_does_not_query_every_tick(table):
    table.row["next_run_at"] = datetime.now(UTC) + timedelta(hours=1)
    reads = []
    real = table.summary

    async def counted():
        reads.append(1)
        return await real()

    async def go():
        for _ in range(10):
            assert await schedule.due() is None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(kb, "schedule_summary", counted)
        asyncio.run(go())
    assert len(reads) == 1


def test_healthz_is_busy_for_a_due_schedule_without_a_query(reg, table, monkeypatch):
    asyncio.run(schedule.refresh())

    async def touched():
        raise AssertionError

    monkeypatch.setattr(kb, "schedule_summary", touched)
    monkeypatch.setattr(kb, "next_due_schedule", touched)
    body = json.loads(bytes(asyncio.run(main.healthz()).body))
    assert body["busy"] is True
    assert body["schedules"]["due"] is True


def test_a_long_scheduled_run_is_not_reviewed():
    turn = (
        _ended(tool_calls=50) if "tool_calls" in Turn.__dataclass_fields__ else _ended()
    )
    assert signals.worth_reviewing(turn)
    turn.scheduled = "sch-1"
    assert signals.worth_reviewing(turn) is None


def test_the_stored_prompt_is_not_indexed_as_something_said():
    typed = json.dumps({"text": "Prepare the week."})
    sent = json.dumps({"text": "Prepare the week.", "scheduled": "Week"})
    assert chat_search._message_text(typed)
    assert not chat_search._message_text(sent)


# --- the routes ----------------------------------------


def test_an_unreachable_table_is_a_503_not_an_empty_list(monkeypatch):
    async def boom():
        raise OSError

    monkeypatch.setattr(kb, "list_schedules", boom)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.schedules_list())
    assert caught.value.status_code == 503


def test_run_now_refuses_a_paused_schedule(table, monkeypatch):
    async def get(_id):
        return {**table.row, "enabled": False}

    monkeypatch.setattr(kb, "get_schedule", get)
    who = auth.Identity(email="brian@e.com", subject="s")
    with pytest.raises(HTTPException) as caught:
        asyncio.run(main.schedule_run_now("sch-1", who))
    assert caught.value.status_code == 409


# --- the timer ----------------------------------------


def _tick(answers: list[tuple[int, dict]]) -> tuple[int, int]:
    """Run scripts/tick.sh against a server giving `answers` in turn."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            code, body = answers[min(len(seen), len(answers) - 1)]
            seen.append(self.path)
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_args):  # ty: ignore[invalid-method-override]
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    script = Path(__file__).resolve().parent.parent / "scripts" / "tick.sh"
    try:
        done = subprocess.run(
            [str(script), f"http://127.0.0.1:{server.server_port}"],
            env={**os.environ, "TICK_INTERVAL": "0", "NO_PROXY": "127.0.0.1"},
            capture_output=True,
            timeout=60,
            check=False,
        )
    finally:
        server.shutdown()
    return done.returncode, len(seen)


def test_the_timer_holds_the_machine_awake_until_the_run_is_over():
    busy, idle = (200, {"busy": True}), (200, {"busy": False})
    # A blip mid-run is not the end of it.
    assert _tick([busy, busy, (502, {}), busy, idle]) == (0, 5)
    assert _tick([idle]) == (0, 1)


def test_config_default():
    assert config.schedule_max_runs_per_day == 8
