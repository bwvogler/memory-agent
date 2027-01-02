"""Wiki writes from a chat held in another Claude app (docs/decisions/0034).

The model that writes runs somewhere else, so nothing here can watch it
think. What these hold is the bound around what it does: the instance is
taken through the one door, a savepoint comes first or the write does not
happen, the household is shown what was written on the turn that asked for
it, and a chat left open cannot hold the wiki. Rows are real ones, in the
Postgres tests/test_outside.py uses; the wiki is a directory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

from app import kb, mcp_chat, mcp_server, outside, outside_writes, related, search
from app.auth import Identity
from app.search import Candidate
from app.turns import Registry, TurnState

from .test_outside import ANA, BEN, WEB, ledger  # noqa: F401 - a fixture
from .test_provision_scripts import server  # noqa: F401 - the fixture it needs

PERSON = Identity(email=ANA, subject="a-real-sub")
MACHINE = Identity(email=ANA, subject="laptop.access")


class Clock:
    """The wall clock, moved by hand. A suspended machine moves it too, and
    moves nothing else."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def time(self) -> float:
        return self.now


@pytest.fixture
def world(ledger, monkeypatch, tmp_path):  # noqa: F811 - the fixture, imported above
    """A wiki on disk, a free instance and a log, with savepoints recorded."""
    root = tmp_path / "memory"
    (root / "wiki").mkdir(parents=True)
    state: dict[str, Any] = {"savepoints": [], "savepoint_ok": True, "reindexed": 0}
    clock = Clock()

    async def savepoint(name: str) -> bool:
        if state["savepoint_ok"]:
            state["savepoints"].append(name)
        else:
            # As the real one does: every failure is kept by name, for Revert.
            kb._savepoint_failed(name, 1, "the repository said no")
        return state["savepoint_ok"]

    async def reindex() -> int:
        state["reindexed"] += 1
        return 0

    registry = Registry()
    monkeypatch.setattr(kb, "workspace_root", lambda: root)
    monkeypatch.setattr(kb, "is_mounted", lambda: True)
    monkeypatch.setattr(kb, "create_savepoint", savepoint)
    monkeypatch.setattr(kb, "_failed", [])
    monkeypatch.setattr(kb, "_savepoints", dict(kb._savepoints))
    monkeypatch.setattr(search, "reindex", reindex)
    monkeypatch.setattr(outside_writes, "registry", registry)
    monkeypatch.setattr(outside_writes, "time", clock)
    monkeypatch.setattr(outside_writes, "_open", None)
    monkeypatch.setattr(outside_writes, "_kept", {})
    monkeypatch.setattr(outside_writes, "_settling", None)
    state |= {"root": root, "registry": registry, "clock": clock}

    def run(scenario) -> Any:
        async def with_writes(store):
            outside_writes.attach_store(store)
            try:
                return await scenario(store, state)
            finally:
                held = outside_writes._open
                if held is not None and held.watcher is not None:
                    held.watcher.cancel()
                if outside_writes._settling is not None:
                    outside_writes._settling.cancel()

        return ledger(with_writes)

    yield run
    outside_writes.attach_store(None)


def _log(turn: str = "p1", *, email: str = ANA, chat: str = "s1", **more: Any):
    return outside.log_turn(email, source=WEB, chat=chat, turn=turn, **more)


def _ids(turn: str = "p1", *, email: str = ANA, chat: str = "s1") -> tuple[str, str]:
    conversation = outside.chat_id_for(email, WEB, chat)
    return conversation, outside.turn_id_for(conversation, turn)


async def _events(store, conversation: str) -> list[tuple[str, dict | str]]:
    out: list[tuple[str, dict | str]] = []
    for event in await store.read_conversation_events(conversation):
        try:
            out.append((event["kind"], json.loads(event["data"])))
        except ValueError:
            out.append((event["kind"], event["data"]))
    return out


# --- the turn a write belongs to ---------------------------------------------


def test_a_write_is_the_logged_turn_and_the_reply_shows_what_it_wrote(world):
    """One turn, not two: the savepoint, the row a revert reads and the events
    the household is shown all carry the id the message was logged under."""

    async def scenario(store, state):
        conversation, turn_id = _ids()
        await _log(message="add the soup recipe")
        said = await outside_writes.write(ANA, "wiki/soup.md", "# Soup\n")
        running = state["registry"].running()
        before = await _events(store, conversation)
        await _log(reply="Added it.")
        return {
            "said": said,
            "running": (running.id, running.kind, running.outside),
            "turn_id": turn_id,
            "before": before,
            "after": await _events(store, conversation),
            "free": state["registry"].running() is None,
            "facts": await store.conversation_turn_facts(turn_id),
            "named": await store.conversation_turns_by_id([turn_id]),
        }

    seen = world(scenario)
    conversation, turn_id = _ids()

    assert "Created wiki/soup.md" in seen["said"]
    assert seen["running"] == (turn_id, "outside", conversation)
    # Whole or not at all: nothing is in the log until the turn can end in it.
    assert seen["before"] == []
    kinds = [kind for kind, _ in seen["after"]]
    assert kinds == ["user_message", "tool_use", "tool_result", "text", "turn_done"]
    wrote = dict(seen["after"])
    assert wrote["tool_use"]["target"]["path"] == "wiki/soup.md"
    assert wrote["tool_result"]["ok"] is True
    assert wrote["turn_done"]["wrote"] is True
    assert seen["free"]
    # What Revert is built from after a restart, and what it names the turn by.
    assert seen["facts"]["savepoint"] == f"turn-{turn_id}"
    assert seen["facts"]["state"] == "done"
    assert "soup recipe" in seen["named"][0]["first_message"]


def test_a_savepoint_comes_first_and_later_writes_take_no_second_one(world):
    async def scenario(_store, state):
        await _log(message="two pages please")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        taken_before_the_file = list(state["savepoints"])
        await outside_writes.write(ANA, "wiki/b.md", "b")
        return taken_before_the_file, state

    first, state = world(scenario)
    _, turn_id = _ids()

    assert first == [f"turn-{turn_id}"]
    assert state["savepoints"] == first
    assert (state["root"] / "wiki/a.md").read_text() == "a"
    assert (state["root"] / "wiki/b.md").read_text() == "b"


def test_without_a_savepoint_nothing_is_written_and_nothing_is_held(world):
    """A deployed turn answers anyway when its savepoint fails. This one has
    nothing else bounding it, so being undoable is the condition."""

    async def scenario(store, state):
        state["savepoint_ok"] = False
        await _log(message="add it")
        with pytest.raises(outside_writes.Refused) as refused:
            await outside_writes.write(ANA, "wiki/a.md", "a")
        _, turn_id = _ids()
        return (
            str(refused.value),
            state,
            state["registry"].running(),
            await store.outside_turn_wrote(turn_id),
        )

    said, state, running, recorded = world(scenario)

    assert "Nothing was written" in said
    assert not (state["root"] / "wiki/a.md").exists()
    assert running is None
    assert recorded is False
    # A deployed turn runs without its savepoint, so a revert must name it.
    # This one wrote nothing, and a revert that listed it would ask someone
    # to confirm undoing a turn that changed no page.
    assert kb.failed_savepoints_since(0) == []
    assert kb.savepoint_health()["state"] == "failing"


def test_someone_elses_turn_is_not_written_into(world):
    """Savepoints cover the whole workspace, so a write during another turn
    would be swept into that turn's savepoint and undone with it."""

    async def scenario(_store, state):
        theirs = state["registry"].begin(BEN, conversation_id="c1", actor_email=BEN)
        with pytest.raises(outside_writes.Refused) as in_app:
            await outside_writes.write(ANA, "wiki/a.md", "a")
        theirs.finish(TurnState.DONE)
        await outside_writes.write(ANA, "wiki/a.md", "a")
        with pytest.raises(outside_writes.Refused) as from_chat:
            await outside_writes.write(BEN, "wiki/b.md", "b")
        return str(in_app.value), str(from_chat.value), state

    in_app, from_chat, state = world(scenario)

    assert "turn running in the household's app" in in_app
    assert "from another Claude chat" in from_chat
    assert "Nothing was written" in in_app
    assert "Nothing was written" in from_chat
    assert not (state["root"] / "wiki/b.md").exists()
    assert len(state["savepoints"]) == 1


# --- what may be written -----------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "../outside.md",
        "wiki/../../outside.md",
        ".delete/sql.md",
        "wiki/.hidden/a.md",
        "wiki/notes.txt",
        "",
    ],
)
def test_a_path_that_is_not_a_page_opens_no_turn(world, path):
    async def scenario(_store, state):
        with pytest.raises(outside_writes.Refused):
            await outside_writes.write(ANA, path, "x")
        return state

    state = world(scenario)

    assert state["savepoints"] == []
    assert state["registry"].running() is None
    assert not (state["root"].parent / "outside.md").exists()


def test_an_absolute_path_is_read_as_one_inside_the_wiki(world):
    async def scenario(_store, state):
        await outside_writes.write(ANA, "/etc/passwd.md", "x")
        return state

    state = world(scenario)

    assert (state["root"] / "etc/passwd.md").read_text() == "x"


def test_a_page_that_exists_is_not_replaced_unasked_and_holds_nothing(world):
    """Refused before a turn is opened: a write that was never going to
    happen must not keep the household out of its wiki for two minutes."""

    async def scenario(_store, state):
        page = state["root"] / "wiki/a.md"
        page.write_text("the household's own words")
        with pytest.raises(outside_writes.Refused) as refused:
            await outside_writes.write(ANA, "wiki/a.md", "mine")
        untouched = page.read_text(), list(state["savepoints"])
        await outside_writes.write(ANA, "wiki/a.md", "mine", replace=True)
        return str(refused.value), untouched, page.read_text(), state

    said, untouched, after, state = world(scenario)

    assert "already a page there" in said
    assert untouched == ("the household's own words", [])
    assert after == "mine"
    assert len(state["savepoints"]) == 1


def test_an_edit_changes_one_place_or_says_why_it_changed_none(world):
    async def scenario(_store, state):
        page = state["root"] / "wiki/a.md"
        page.write_text("milk\neggs\nmilk\n")
        refusals = []
        for old in ("butter", "milk", ""):
            with pytest.raises(outside_writes.Refused) as refused:
                await outside_writes.edit(ANA, "wiki/a.md", old, "oat milk")
            refusals.append(str(refused.value))
        unopened = list(state["savepoints"])
        await outside_writes.edit(ANA, "wiki/a.md", "eggs", "six eggs")
        once = page.read_text()
        await outside_writes.edit(
            ANA, "wiki/a.md", "milk", "oat milk", replace_all=True
        )
        return refusals, unopened, once, page.read_text()

    refusals, unopened, once, everywhere = world(scenario)

    assert "not in the page" in refusals[0]
    assert "2 times" in refusals[1]
    assert "not in the page" in refusals[2]
    assert unopened == []
    assert once == "milk\nsix eggs\nmilk\n"
    assert everywhere == "oat milk\nsix eggs\noat milk\n"


def test_a_service_token_changes_nothing(world, monkeypatch):
    """It acts for the whole household under a member's address, so only the
    token's subject tells it from that member."""
    monkeypatch.setattr(
        mcp_server,
        "config",
        dataclasses.replace(mcp_server.config, mcp_client_ids=["laptop.access"]),
    )

    async def fail(*_args, **_kwargs):
        pytest.fail("a service token reached a write")

    monkeypatch.setattr(outside_writes, "write", fail)
    monkeypatch.setattr(outside_writes, "edit", fail)
    monkeypatch.setattr(mcp_chat.tasks, "add", fail)
    monkeypatch.setattr(mcp_chat.tasks, "update", fail)
    monkeypatch.setattr(mcp_chat.tasks, "note", fail)

    async def scenario(_store, _state):
        token = mcp_server._caller.set(MACHINE)
        try:
            return [
                await mcp_chat.wiki_write("wiki/a.md", "a"),
                await mcp_chat.wiki_edit("wiki/a.md", "a", "b"),
                await mcp_chat.tasks_add("Buy milk"),
                await mcp_chat.tasks_update("kb-1", status="closed"),
                await mcp_chat.tasks_note("kb-1", "done"),
            ]
        finally:
            mcp_server._caller.reset(token)

    for answer in world(scenario):
        assert "Nothing was changed" in answer


def test_filing_a_task_takes_no_turn(world, monkeypatch):
    """The ledger is outside every savepoint, so there is nothing for a turn
    to make undoable, and no reason to keep anyone out of the wiki."""
    filed: list[tuple[str, str]] = []

    async def create(filed_by: str, title: str, **_more: Any) -> str:
        filed.append((filed_by, title))
        return "kb-abc"

    monkeypatch.setattr(kb, "create_bead", create)

    async def scenario(_store, state):
        token = mcp_server._caller.set(PERSON)
        try:
            said = await mcp_chat.tasks_add("Fix the gutter", priority=1)
        finally:
            mcp_server._caller.reset(token)
        return said, state

    said, state = world(scenario)

    assert "kb-abc" in said
    assert filed == [(PERSON.slug, "Fix the gutter")]
    assert state["savepoints"] == []
    assert state["registry"].running() is None


# --- how it ends --------------------------------------------------------------


def test_it_ends_by_the_wall_clock_so_a_suspended_machine_ends_it(world):
    """Nothing here advances the event loop. A machine suspended mid-turn
    wakes with its timers where they were and its clock moved on."""

    async def scenario(_store, state):
        await _log(message="add it")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        idle = outside_writes.config.outside_write_idle_seconds
        state["clock"].now += idle - 1
        early = await outside_writes.end_if_idle()
        still = state["registry"].running() is not None
        state["clock"].now += 2
        late = await outside_writes.end_if_idle()
        return early, still, late, state

    early, still, late, state = world(scenario)

    assert (early, still, late) == (False, True, True)
    assert state["registry"].running() is None
    assert state["reindexed"] == 1


def test_a_turn_ended_by_the_clock_is_still_logged_with_what_it_wrote(world):
    """A model that thinks for longer than the idle bound between its last
    write and its reply. The writes are the part the household needs shown."""

    async def scenario(store, state):
        conversation, _ = _ids()
        await _log(message="add it")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        state["clock"].now += 10_000
        await outside_writes.end_if_idle()
        waiting = await _events(store, conversation)
        await _log(reply="Done.")
        return waiting, await _events(store, conversation)

    waiting, after = world(scenario)

    assert waiting == []
    assert [k for k, _ in after] == [
        "user_message",
        "tool_use",
        "tool_result",
        "text",
        "turn_done",
    ]
    assert dict(after)["turn_done"]["wrote"] is True


async def _logged_after() -> None:
    """Let a stretch that is logged behind its turn's reply land."""
    for task in asyncio.all_tasks():
        if task.get_name() == "outside-write-log":
            await task


def test_a_reply_that_never_comes_does_not_keep_the_write_out_of_the_app(
    world, monkeypatch
):
    """The answer was interrupted, or the hook that sends replies failed. The
    page is in the wiki, so the turn has to be shown, with its Revert
    button, without waiting for that chat's next message or a restart."""

    async def scenario(store, state):
        conversation, _ = _ids()
        await _log(message="add it")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        state["clock"].now += 10_000
        await outside_writes.end_if_idle()
        in_time = await outside_writes.settle_written()
        early = await _events(store, conversation)
        monkeypatch.setattr(outside_writes, "REPLY_WINDOW_SECONDS", 0)
        overdue = await outside_writes.settle_written()
        again = await outside_writes.settle_written()
        return in_time, early, overdue, again, await _events(store, conversation)

    in_time, early, overdue, again, events = world(scenario)

    # Inside the window the reply is still waited for, and nothing is logged.
    assert (in_time, early) == (True, [])
    assert (overdue, again) == (False, False)
    assert [k for k, _ in events] == [
        "user_message",
        "tool_use",
        "tool_result",
        "turn_done",
    ]
    done = dict(events)["turn_done"]
    assert (done["wrote"], done["no_reply"]) == (True, True)


async def _looked() -> None:
    """Let the loop that looks for an overdue reply run until it stops."""
    looking = outside_writes._settling
    assert looking is not None, "nothing started the look for an overdue reply"
    await asyncio.wait_for(asyncio.shield(looking), timeout=20)


def test_the_clock_ending_a_turn_starts_the_look_for_its_reply(world, monkeypatch):
    """Nothing calls `settle_written` but its loop, so the loop has to be
    started by the thing that leaves a turn waiting."""
    monkeypatch.setattr(outside_writes, "SETTLE_STEP_SECONDS", 0.01)
    monkeypatch.setattr(outside_writes, "REPLY_WINDOW_SECONDS", 0)

    async def scenario(store, state):
        conversation, _ = _ids()
        await _log(message="add it")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        state["clock"].now += 10_000
        await outside_writes.end_if_idle()
        await _looked()
        return await _events(store, conversation)

    events = world(scenario)

    assert [k for k, _ in events] == [
        "user_message",
        "tool_use",
        "tool_result",
        "turn_done",
    ]


def test_a_restart_starts_the_look_for_a_reply_the_last_process_waited_on(
    world, monkeypatch
):
    """Its tool lines went with that process. That it wrote did not."""
    monkeypatch.setattr(outside_writes, "SETTLE_STEP_SECONDS", 0.01)
    monkeypatch.setattr(outside_writes, "REPLY_WINDOW_SECONDS", 0)

    async def scenario(store, _state):
        conversation, turn_id = _ids()
        await _log(message="add it")
        await store.create_conversation_turn(turn_id, conversation, ANA, "outside")
        await outside_writes.close_orphaned()
        await _looked()
        return await _events(store, conversation)

    events = world(scenario)

    assert [k for k, _ in events] == ["user_message", "turn_done"]
    assert dict(events)["turn_done"]["wrote"] is True


def test_an_overdue_message_does_not_end_the_writing_it_is_still_doing(
    world, monkeypatch
):
    """A long turn whose message is past the window while its first stretch
    is still open. Written off now, the instance would be let go under a
    model that is still writing, and its next page would have no turn."""

    async def scenario(store, state):
        conversation, _ = _ids()
        await _log(message="add two pages")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        turn = state["registry"].running()
        monkeypatch.setattr(outside_writes, "REPLY_WINDOW_SECONDS", 0)
        waiting = await outside_writes.settle_written()
        logged = await _events(store, conversation)
        await outside_writes.write(ANA, "wiki/b.md", "b")
        return waiting, logged, turn, state

    waiting, logged, turn, state = world(scenario)

    assert (waiting, logged) == (False, [])
    assert state["registry"].running() is turn
    assert len(state["savepoints"]) == 1


def _looks(monkeypatch, answers: list[Any]) -> list[Any]:
    """Stand in for `settle_written` with one answer per look, in order. An
    exception among them is raised. Returns the list the looks are taken from."""
    left = list(answers)

    async def look() -> bool:
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(outside_writes, "settle_written", look)
    monkeypatch.setattr(outside_writes, "SETTLE_STEP_SECONDS", 0.01)
    monkeypatch.setattr(outside_writes, "_settling", None)
    return left


def test_the_look_for_a_reply_comes_round_until_nothing_is_waiting(monkeypatch):
    """Deployed, the first look finds the message inside its hour. The turn
    is logged only because the loop looks again, and again after a look that
    failed: a store that was away for one look is back for the next."""
    left = _looks(monkeypatch, [True, OSError("the store was away"), True, False, True])

    asyncio.run(asyncio.wait_for(outside_writes._settle_later(), timeout=20))

    # Four looks, stopping at the first that found nothing waiting.
    assert left == [True]


def test_a_second_unanswered_write_is_looked_for_after_the_first_look_ended(
    monkeypatch,
):
    left = _looks(monkeypatch, [False, False])

    async def twice():
        outside_writes._start_settling()
        first = outside_writes._settling
        await _looked()
        outside_writes._start_settling()
        second = outside_writes._settling
        await _looked()
        return first, second

    first, second = asyncio.run(twice())

    assert first is not second
    assert left == []


def test_one_look_at_a_time(monkeypatch):
    _looks(monkeypatch, [False])

    async def twice():
        outside_writes._start_settling()
        first = outside_writes._settling
        outside_writes._start_settling()
        same = outside_writes._settling is first
        await _looked()
        return same

    assert asyncio.run(twice())


def test_a_turn_that_only_talked_is_not_written_off_early(world, monkeypatch):
    """What was said can wait a day for its reply. Only a write cannot."""

    async def scenario(store, _state):
        conversation, _ = _ids()
        await _log(message="just a question")
        monkeypatch.setattr(outside_writes, "REPLY_WINDOW_SECONDS", 0)
        return await outside_writes.settle_written(), await _events(store, conversation)

    assert world(scenario) == (False, [])


def test_more_writing_after_the_clock_ended_it_is_a_turn_of_its_own(world):
    """Two savepoints under one name could not be told apart by a revert."""

    async def scenario(store, state):
        conversation, turn_id = _ids()
        await _log(message="add two pages, slowly")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        state["clock"].now += 10_000
        await outside_writes.write(ANA, "wiki/b.md", "b")
        second = state["registry"].running().id
        await _log(reply="Both added.")
        # The reply ends the turn, so it ends the second stretch too: the
        # instance is not held until the clock runs out a second time.
        free = state["registry"].running() is None
        await _logged_after()
        return turn_id, second, free, state, await _events(store, conversation)

    first, second, free, state, events = world(scenario)

    assert second != first
    assert free
    assert state["savepoints"] == [f"turn-{first}", f"turn-{second}"]
    done = [data for kind, data in events if kind == "turn_done"]
    # In the order it happened: the turn and its reply, then the rest.
    assert [d["turn_id"] for d in done] == [first, second]
    assert all(d["wrote"] for d in done)
    assert done[1]["unlogged"] is True
    said = [data["text"] for kind, data in events if kind == "user_message"]
    # This chat is logged, so the stand-in must not say that it is not.
    assert "not logged" not in said[1]
    assert "during a turn in this chat" in said[1]


def test_writing_off_a_turn_does_not_end_writes_still_going_on_in_it(
    world, monkeypatch
):
    """Only a reply says a turn is over. Its first stretch being logged as
    unanswered must not let the instance go under a stretch still writing."""

    async def scenario(store, state):
        await _log(message="add two pages, slowly")
        await outside_writes.write(ANA, "wiki/a.md", "a")
        state["clock"].now += 10_000
        await outside_writes.write(ANA, "wiki/b.md", "b")
        second = state["registry"].running()
        monkeypatch.setattr(outside_writes, "REPLY_WINDOW_SECONDS", 0)
        await outside_writes.settle_written()
        return second, state["registry"].running()

    second, running = world(scenario)

    assert running is second
    assert not second.finished


def test_writes_from_a_chat_that_logs_nothing_are_still_shown(world):
    """No hooks on that account: what was said is not here, and what was
    written to the household's wiki has to be."""

    async def scenario(store, state):
        await outside_writes.write(ANA, "wiki/a.md", "a")
        turn = state["registry"].running()
        state["clock"].now += 10_000
        await outside_writes.end_if_idle()
        chats = await store.list_conversations()
        return turn, await _events(store, turn.outside), chats

    turn, events, chats = world(scenario)

    assert outside.is_outside(turn.outside)
    assert [k for k, _ in events] == [
        "user_message",
        "tool_use",
        "tool_result",
        "turn_done",
    ]
    shown = dict(events)
    assert "not logged" in shown["user_message"]["text"]
    assert shown["turn_done"]["wrote"] is True
    assert shown["turn_done"]["unlogged"] is True
    # Not "no reply was logged": there was no message either.
    assert shown["turn_done"]["no_reply"] is False
    assert any("chat not logged" in (c["title"] or "") for c in chats)


def test_a_write_turn_cut_off_by_a_restart_is_closed_and_said(world):
    async def scenario(store, _state):
        held_chat, held_turn = _ids("p1", chat="held")
        await _log("p1", chat="held", message="add it")
        await store.create_conversation_turn(held_turn, held_chat, ANA, "outside")
        lone_chat = outside.chat_id_for(ANA, WEB, outside_writes.UNLOGGED_CHAT)
        await store.create_outside_conversation(
            lone_chat, ANA, title="t", source=WEB, account=None
        )
        await store.create_conversation_turn("l" * 32, lone_chat, ANA, "outside")

        closed = await outside_writes.close_orphaned()
        return (
            closed,
            await store.running_outside_turns(),
            await _events(store, held_chat),
            await _events(store, lone_chat),
        )

    closed, running, held, lone = world(scenario)

    assert closed == 2
    assert running == []
    # Its reply may still come, and is what logs it.
    assert held == []
    assert [k for k, _ in lone] == ["user_message", "turn_done"]
    assert "restarted" in dict(lone)["user_message"]["text"]


# --- logging without a turn id -----------------------------------------------


def test_a_reply_with_no_turn_id_belongs_to_the_message_still_waiting(world):
    """Not every app fills a turn id into its hooks."""

    async def scenario(store, _state):
        conversation, _ = _ids()
        await _log("", message="when is bin day?")
        await _log("", message="when is bin day?")
        await _log("", reply="Thursday.")
        again = await _log("", message="when is bin day?", reply="Thursday.")
        return await _events(store, conversation), again

    events, again = world(scenario)

    kinds = [k for k, _ in events]
    assert kinds[:3] == ["user_message", "text", "turn_done"]
    # The whole turn sent again without an id is told apart only by what it
    # says, so it is a second turn, and never half of one.
    assert kinds[3:] in ([], ["user_message", "text", "turn_done"])
    assert again["ok"] is True


# --- what a session is told ---------------------------------------------------


@pytest.fixture
def household(monkeypatch):
    """A long guide and more skills than fit."""
    skills = [
        {
            "name": f"skill-{i}",
            "tier": "image" if i == 0 else "kb",
            "description": "d" * 900,
        }
        for i in range(40)
    ]

    async def guide(_path: str) -> dict[str, Any]:
        return {"body": "Call the dog Biscuit. " * 600, "fields": {}}

    monkeypatch.setattr(mcp_chat.agent, "skill_inventory", lambda: skills)
    monkeypatch.setattr(mcp_chat.kb, "sql_read_document", guide)


def test_what_a_session_is_told_fits_under_the_cap_on_hook_output(household):
    """Over 10,000 characters a hook's context reaches the model as a file
    path and a preview, which is the guide silently missing."""
    text = asyncio.run(mcp_chat.context_for("claude.ai", "c" * 32))

    assert len(text) <= mcp_chat.CONTEXT_MAX_CHARS < 10_000
    assert text.startswith("Working with this household's wiki")
    assert "Call the dog Biscuit." in text
    assert "read AGENT_GUIDE.md with wiki_read" in text
    assert "image-skills/skill-0/SKILL.md" in text
    assert "skills/skill-1/SKILL.md" in text
    assert f'chat="{"c" * 32}"' in text


def test_a_hook_is_answered_in_the_shape_a_hook_reads(household, monkeypatch):
    """A hook takes a tool's answer as hook output only when it is one JSON
    object. Plain words would be dropped, or worse, count as a failure."""
    calls: list[dict[str, Any]] = []

    async def logged(email: str, **said: Any) -> dict[str, Any]:
        calls.append(said)
        first = len(calls) == 1
        return {"ok": True, "chat": "c" * 32, "status": "waiting", "first": first}

    monkeypatch.setattr(outside, "log_turn", logged)

    async def scenario():
        token = mcp_server._caller.set(PERSON)
        try:
            start = await mcp_chat.session_context(hook="SessionStart")
            plain = await mcp_chat.session_context()
            first = await mcp_chat.log_turn(
                WEB, "s1", "p1", message="hi", hook="UserPromptSubmit", contract=1
            )
            later = await mcp_chat.log_turn(
                WEB, "s1", "p2", message="again", hook="UserPromptSubmit"
            )
            by_model = await mcp_chat.log_turn(WEB, "s1", "p3", message="hi")
            return json.loads(start), plain, first, later, by_model
        finally:
            mcp_server._caller.reset(token)

    start, plain, first, later, by_model = asyncio.run(scenario())

    assert start["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert start["hookSpecificOutput"]["additionalContext"].startswith("Working with")
    assert plain.startswith("Working with")
    told = first["hookSpecificOutput"]
    assert told["hookEventName"] == "UserPromptSubmit"
    assert f'chat="{"c" * 32}"' in told["additionalContext"]
    # Once per chat: it stays in the transcript, and is tokens on every turn.
    assert later == {}
    assert by_model["ok"] is True


# --- the pages the wiki already holds about a message ------------------------

MESSAGE = "I have been thinking about redoing the back deck"


@pytest.fixture
def searched(monkeypatch):
    """Fake the search and the guide lookup, as tests/test_related.py does."""
    state: dict[str, Any] = {
        "candidates": [
            Candidate(
                path="wiki/projects/patio.md",
                heading="Patio rebuild",
                score=0.03,
                dense_rank=1,
                lexical_rank=1,
                distance=0.4,
                matched=3,
                terms=6,
            )
        ],
        "queries": [],
    }

    async def candidates(text: str, *, never: str = "") -> list[Candidate]:
        state["queries"].append(text)
        if isinstance(state["candidates"], Exception):
            raise state["candidates"]
        return state["candidates"]

    async def existing(_sql: str, _wanted: list[str]) -> list[dict[str, str]]:
        return [{"path": "wiki/projects/GUIDE.md"}]

    async def no_guide(_path: str) -> dict[str, Any]:
        return {"body": "", "fields": {}}

    # `_prompt` points the lookup at the log's registry; this puts it back.
    monkeypatch.setattr(related, "conversations", related.conversations)
    monkeypatch.setattr(related.search, "candidates", candidates)
    monkeypatch.setattr(related.kb, "fetch", existing)
    monkeypatch.setattr(mcp_chat.kb, "sql_read_document", no_guide)
    monkeypatch.setattr(mcp_chat.agent, "skill_inventory", list)
    monkeypatch.setattr(
        related,
        "config",
        dataclasses.replace(
            related.config, related_max_pages=5, related_max_distance=None
        ),
    )
    return state


async def _prompt(turn: str, message: str = MESSAGE, **more: Any) -> str:
    """Send a message as the plugin's prompt hook does; the model's context."""
    # In the app one registry serves both modules. `ledger` swaps it where
    # the log is written, so the lookup is pointed at the same one.
    related.conversations = outside.conversations
    token = mcp_server._caller.set(PERSON)
    try:
        answer = await mcp_chat.log_turn(
            WEB, "s1", turn, message=message, hook="UserPromptSubmit", **more
        )
    finally:
        mcp_server._caller.reset(token)
    return answer.get("hookSpecificOutput", {}).get("additionalContext", "")


def test_a_message_sent_from_a_hook_is_answered_with_the_pages_about_it(
    world, searched
):
    """The deployed agent is handed these with every message. A chat held
    elsewhere gets them the only way it can: in the prompt hook's answer."""

    async def scenario(store, _state):
        conversation, turn_id = _ids()
        first = await _prompt("p1")
        before = await _events(store, conversation)
        await _log(reply="Worth a look at the patio notes.")
        return first, before, await _events(store, conversation), turn_id

    first, before, after, turn_id = world(scenario)

    # Behind the session's instructions, which a first message also carries.
    assert first.startswith("Working with this household's wiki")
    note = first[first.index("[Related pages]") :]
    # As `wiki_read` takes them, and naming this server's tools, not ours.
    assert "- wiki/projects/patio.md · Patio rebuild" in note
    assert "- wiki/projects/GUIDE.md" in note
    assert str(kb.workspace_root()) not in note
    assert "`wiki_search`, `wiki_list` and `wiki_grep`" in note
    assert "mcp__wiki__search" not in note
    # Logged with the turn, straight after the message, as in a turn of ours.
    assert before == []
    assert [kind for kind, _ in after] == [
        "user_message",
        "related",
        "text",
        "turn_done",
    ]
    event = dict(after)["related"]
    assert event["outside"] is True
    assert event["turn_id"] == turn_id
    assert [page["path"] for page in event["pages"]] == ["wiki/projects/patio.md"]
    assert searched["queries"] == [MESSAGE]


def test_a_page_is_offered_to_a_chat_held_elsewhere_once(world, searched):
    """The note stays in that session's transcript. Once from the log, and
    once from a message still waiting, whose event is in no log yet."""

    async def scenario(store, _state):
        await _prompt("p1")
        waiting = await _prompt("p2", "and what did the back deck cost us last time")
        await _log("p1", reply="One.")
        await _log("p2", reply="Two.")
        logged = await _prompt("p3", "so is the back deck worth doing this year")
        return waiting, logged

    waiting, logged = world(scenario)

    assert "[Related pages]" not in waiting
    assert "[Related pages]" not in logged
    assert len(searched["queries"]) == 3


def test_a_message_sent_twice_is_searched_for_once(world, searched):
    """The first answer carried the note. A second lookup would find its own
    pages used up, and must not put a second event on the turn."""

    async def scenario(store, _state):
        conversation, _ = _ids()
        first = await _prompt("p1")
        again = await _prompt("p1")
        await _log(reply="Done.")
        return first, again, await _events(store, conversation)

    first, again, events = world(scenario)

    assert "[Related pages]" in first
    assert again == ""
    assert searched["queries"] == [MESSAGE]
    assert [kind for kind, _ in events].count("related") == 1


def test_a_lookup_that_fails_is_no_note_and_the_message_is_still_logged(
    world, searched
):
    searched["candidates"] = RuntimeError("the index is away")

    async def scenario(store, _state):
        conversation, _ = _ids()
        await _prompt("p0", "hello there")  # so the next is not the first
        await _log("p0", reply="Hello.")
        told = await _prompt("p1")
        await _log(reply="Done.")
        return told, await _events(store, conversation)

    told, events = world(scenario)

    assert told == ""
    kinds = [kind for kind, _ in events]
    assert kinds[-4:] == ["user_message", "related", "text", "turn_done"]
    failed = [data for kind, data in events if kind == "related"][-1]
    assert (failed["status"], failed["pages"], failed["outside"]) == ("error", [], True)


def test_only_a_hook_sending_a_message_is_searched_for(world, searched):
    """A model that logs for itself has no use for a note in a tool result it
    did not ask for, and a turn sent whole is already over."""

    async def scenario(_store, _state):
        related.conversations = outside.conversations
        token = mcp_server._caller.set(PERSON)
        try:
            by_model = await mcp_chat.log_turn(WEB, "s1", "p1", message=MESSAGE)
            whole = await mcp_chat.log_turn(
                WEB, "s1", "p2", message=MESSAGE, reply="Yes.", hook="Stop"
            )
            short = await mcp_chat.log_turn(
                WEB, "s1", "p3", message="thanks", hook="UserPromptSubmit"
            )
        finally:
            mcp_server._caller.reset(token)
        return by_model, whole, short

    by_model, whole, short = world(scenario)

    assert by_model["ok"] is True
    assert "hookSpecificOutput" not in whole
    assert "hookSpecificOutput" not in short
    assert searched["queries"] == []


def test_the_note_and_the_instructions_share_the_cap_on_hook_output(
    world, searched, household
):
    """Together over 10,000 characters they reach the model as a file path,
    which is both of them missing. The instructions give way, and say so."""

    async def scenario(_store, _state):
        return await _prompt("p1")

    told = world(scenario)

    assert len(told) <= mcp_chat.CONTEXT_MAX_CHARS < 10_000
    assert told.startswith("Working with this household's wiki")
    assert "read AGENT_GUIDE.md with wiki_read" in told
    assert told.rstrip().endswith("find what it left out.")
    assert "- wiki/projects/patio.md · Patio rebuild" in told


def test_a_turn_a_hook_could_not_log_is_said_to_the_person(monkeypatch):
    async def refused(_email: str, **_said: Any) -> dict[str, Any]:
        msg = "No message is waiting in this chat, so its reply has no place."
        raise outside.LogError(msg)

    monkeypatch.setattr(outside, "log_turn", refused)

    async def scenario():
        token = mcp_server._caller.set(PERSON)
        try:
            return await mcp_chat.log_turn(WEB, "s1", reply="ok", hook="Stop")
        finally:
            mcp_server._caller.reset(token)

    answer = asyncio.run(scenario())

    assert set(answer) == {"systemMessage"}
    assert "not logged" in answer["systemMessage"]


def test_an_old_plugin_is_told_to_update_and_a_model_is_not(household, monkeypatch):
    monkeypatch.setattr(mcp_chat, "MIN_PLUGIN_CONTRACT", 3)

    old = asyncio.run(mcp_chat.context_for("claude.ai", contract=2))
    current = asyncio.run(mcp_chat.context_for("claude.ai", contract=3))
    model = asyncio.run(mcp_chat.context_for("claude.ai"))

    assert "should be updated" in old
    assert "should be updated" not in current
    assert "should be updated" not in model


def test_a_skill_that_ships_with_the_app_can_be_read_and_nothing_beside_it():
    async def scenario():
        return (
            await mcp_chat.wiki_read("image-skills/kb-curator/SKILL.md"),
            await mcp_chat.wiki_read("image-skills/kb-curator/../../app/config.py"),
            await mcp_chat.wiki_read("image-skills/nope/SKILL.md"),
        )

    skill, escape, missing = asyncio.run(scenario())

    assert "Ships with the app" in skill
    assert "Ships with the app" not in escape
    assert "Ships with the app" not in missing
