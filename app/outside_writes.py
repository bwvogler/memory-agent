"""Wiki writes from a chat held in another Claude app, as a turn of ours.

A person signed in to `/mcp/chat` as themselves may write a page or change
one from claude.ai or Claude Code (docs/decisions/0034). The model doing the
writing runs there, on their subscription. What runs here is the part that
makes a write to the wiki tolerable at all: the instance is held, a savepoint
is taken first, and the household is shown what was written beside a Revert
button. Six rules shape this file.

1. **The first write opens a turn, through the door every turn uses.**
   `Registry.begin` is why a savepoint means anything: it is a `git add -A`
   over the whole workspace, so a write during someone else's turn would be
   swept into their savepoint. A busy instance is a refusal that says who
   holds it. Later writes join the turn that is open.
2. **No savepoint, no write.** A deployed turn whose savepoint fails still
   answers (docs/decisions/0003). This one refuses, because nothing else
   bounds it: there is no guard in front of the model and nobody reading
   along here.
3. **The turn is the chat's own turn, when the chat is logged.** Where the
   plugin's hooks run, the message was logged before the model acted and is
   held in `outside_turns` waiting for its reply. The write turn takes that
   turn's id, so the savepoint, the `conversation_turns` row and the logged
   events are one turn, and Revert sits on the message that caused the write.
4. **An unlogged chat's writes are still shown.** With no message waiting
   (no hooks on that account) the writes are logged by themselves, under a
   stand-in message, in one chat per person. The household sees what changed
   and can revert it; what was said is not there.
5. **It ends at the reply, or by the wall clock.** The reply being logged
   ends it (`outside._write` asks `_close_for`). Otherwise it ends
   `OUTSIDE_WRITE_IDLE_SECONDS` after its last write, measured with
   `time.time()` and not the event loop, which a suspended machine stops.
6. **It is not evidence about this household's agent.** No `turn_outcomes`
   row, no signal, no reflection, no review: those are about turns the
   deployed model took, and are what its skills are judged on.

One lock, `outside.lock()`, covers opening, writing, ending and logging. They
are the same question asked from different places: is this turn still
waiting for its reply.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import kb, outside, search
from .auth import display_name_for
from .config import config
from .interact import json_event
from .turns import TurnInProgressError, TurnState, registry, spawn

if TYPE_CHECKING:
    from .session_store import PostgresSessionStore
    from .turns import Turn

log = logging.getLogger(__name__)

# A write belongs to the turn its person most recently asked something in,
# and only a recent one: an hour covers a long agentic turn in Claude Code,
# and is short enough that a message whose reply was never logged yesterday
# is not taken for the one being answered now.
MATCH_WINDOW_SECONDS = 3600.0
# How often the idle check looks. Short, so a machine that was suspended ends
# a stale turn within seconds of waking.
WATCH_STEP_SECONDS = 5.0
# Tool lines kept for a turn that ended on the clock before its reply came.
MAX_KEPT_TURNS = 50
# How long such a turn waits for that reply before it is logged without one.
# The match window, counted from its message: after it no write can join the
# turn, and a reply that takes longer than a long agentic turn is not coming.
# Until then the page is in the wiki and no chat shows it, so this is the
# longest a write goes without its Revert button.
REPLY_WINDOW_SECONDS = MATCH_WINDOW_SECONDS
# How often that is looked for, while there is one to look for.
SETTLE_STEP_SECONDS = 30.0

# The chat an unlogged chat's writes are filed in, one per person and app.
UNLOGGED_CHAT = "writes-without-a-log"
UNLOGGED_TITLE = "Written from {app} (chat not logged)"
UNLOGGED_MESSAGE = (
    "These pages were written from {app}. That chat is not logged here, so "
    "what was asked is not known."
)
# Names no position in the chat. A reply ends such a stretch and it is
# logged behind its turn; the clock can end it first, and then it is logged
# at once, ahead of a turn still waiting for its reply. Holding it back until
# that turn is logged would keep it in memory, where a restart loses it.
CONTINUED_MESSAGE = (
    "More pages were written from {app} during a turn in this chat, after it "
    "had gone quiet for a while. They are shown separately so that they can "
    "be undone by themselves."
)
CUT_OFF_MESSAGE = (
    "Pages were written from {app} and the server restarted before the turn "
    "was logged. Which pages is not known here; Revert still undoes them."
)

NO_STORE = (
    "This household keeps no chat log, and a write from outside is only "
    "allowed where it can be shown and undone. Nothing was written."
)
NO_MOUNT = "The wiki is not reachable just now. Nothing was written."
NO_SAVEPOINT = (
    "A savepoint could not be taken, so this write could not be undone, and "
    "it was not made. Nothing was written. Tell the person; the household's "
    "own app shows whether savepoints are failing."
)
NOT_RECORDED = (
    "The turn could not be recorded, so this write would not be shown to the "
    "household, and it was not made. Nothing was written. Try again shortly."
)


class Refused(Exception):  # noqa: N818 - a refusal is an answer, not an error
    """Nothing was written, in words for the model that asked."""


@dataclass
class _Open:
    """The stretch of writes now holding the instance."""

    turn: Turn
    conversation_id: str
    email: str
    source: str
    account: str | None
    # Its message is held in `outside_turns`, so logging the reply writes it.
    held: bool
    # The logged turn this stretch carries on from, when that turn's first
    # stretch ended on the clock. Its reply ends this one too.
    follows: str = ""
    last_write: float = field(default_factory=time.time)
    lines: list[tuple[str, str]] = field(default_factory=list)
    watcher: asyncio.Task | None = None


_store: PostgresSessionStore | None = None
_open: _Open | None = None
_kept: dict[str, list[tuple[str, str]]] = {}
_settling: asyncio.Task | None = None


def attach_store(store: PostgresSessionStore | None) -> None:
    global _store  # noqa: PLW0603 - one store per process, as in outside.py
    _store = store
    outside.attach_writes(_close_for if store is not None else None)


def clean_path(path: str) -> str:
    """A page's path as the store has it, from the spellings in use for one."""
    cleaned = path.strip().strip("/")
    for prefix in (f"{str(kb.workspace_root()).strip('/')}/", "memory/"):
        cleaned = cleaned.removeprefix(prefix)
    return cleaned


def _target(path: str) -> Path:
    """Where a write may land, or Refused. Resolved before it is trusted."""
    name = clean_path(path)
    if not name:
        msg = "Say which page: a path such as wiki/recipes/soup.md."
        raise Refused(msg)
    if not name.endswith(".md"):
        msg = "A wiki page is a markdown file. Give a path ending in .md."
        raise Refused(msg)
    # `.delete/` is how the mount drops a table (docs/decisions/0024).
    if any(part.startswith(".") for part in Path(name).parts):
        msg = f"{name!r} is not a wiki page: no part of a path may start with a dot."
        raise Refused(msg)
    target = kb.resolve_kb_path(name)
    if target is None:
        msg = f"{name!r} is outside the wiki. Nothing was written."
        raise Refused(msg)
    return target


def _busy(running: Turn | None) -> str:
    """Who holds the instance, for a model to pass on."""
    if running is None:
        what = "Something else is using the wiki"
    elif running.reflection:
        what = "The household's agent is reviewing an earlier turn"
    elif running.scheduled:
        what = "A scheduled run is in progress"
    elif running.outside:
        who = display_name_for(running.actor_email or running.user_email)
        what = f"{who} is writing to the wiki from another Claude chat"
    elif running.conversation_id:
        who = display_name_for(running.actor_email or running.user_email)
        what = f"{who} has a turn running in the household's app"
    else:
        what = "Another task is using the wiki"
    return (
        f"{what}, and only one thing may write at a time so that each can be "
        "undone by itself. Nothing was written. Try again in a minute."
    )


def _line(name: str, page: str, *, ok: bool, detail: str = "") -> list[tuple[str, str]]:
    """One write as the two events a tool call is drawn from.

    `page` is the path from the wiki's root, which is what the page opens a
    file by. A write that failed names no target, so nothing opens it.
    """
    call = uuid.uuid4().hex
    target = {"kind": "kb", "path": page} if ok else {}
    return [
        (
            "tool_use",
            json_event(id=call, name=name, detail=page, target=target, agent=""),
        ),
        ("tool_result", json_event(id=call, name=name, ok=ok, detail=detail, agent="")),
    ]


async def _waiting(email: str, chat: str) -> dict[str, Any] | None:
    """The message this person's chat is answering, if it was logged."""
    assert _store is not None  # noqa: S101 - checked by the caller
    rows = await _store.outside_turns_waiting_from(
        email, within_seconds=MATCH_WINDOW_SECONDS
    )
    named = [r for r in rows if r["conversation_id"] == chat]
    return (named or rows or [None])[0]


async def _admit(email: str, chat: str, source: str) -> _Open:
    """The open stretch of writes this one joins, opening it if need be."""
    global _open  # noqa: PLW0603 - the one stretch the instance can hold
    if _store is None:
        raise Refused(NO_STORE)
    await _end_if_idle()
    if _open is not None and not _open.turn.finished:
        if _open.email == email:
            return _open
        raise Refused(_busy(_open.turn))
    store = _store
    row = await _waiting(email, chat)
    follows = ""
    if row is not None and not await store.outside_turn_wrote(row["turn_id"]):
        turn_id, conversation_id, held = row["turn_id"], row["conversation_id"], True
        source, account = row["source"], row["account"]
    elif row is not None:
        # This turn already wrote, and that stretch ended on the clock. A
        # second savepoint under the same name could not be told from the
        # first, so the rest is a turn of its own in the same chat.
        turn_id, conversation_id, held = uuid.uuid4().hex, row["conversation_id"], False
        source, account, follows = row["source"], row["account"], row["turn_id"]
    else:
        source = source if source in outside.SOURCES else next(iter(outside.SOURCES))
        turn_id, held, account = uuid.uuid4().hex, False, None
        conversation_id = outside.chat_id_for(email, source, UNLOGGED_CHAT)
    try:
        turn = registry.begin(
            email, interactive=False, actor_email=email, turn_id=turn_id
        )
    except TurnInProgressError:
        raise Refused(_busy(registry.running())) from None
    turn.outside = conversation_id
    # From here the turn must reach a terminal state whatever happens, a
    # cancelled request included: an unfinished turn is never evicted, and
    # would hold the instance for good.
    try:
        savepoint = f"turn-{turn.id}"
        if not await kb.create_savepoint(savepoint):
            # Nothing is written, so a revert has nothing of this to name.
            kb.forget_failed_savepoint(savepoint)
            raise Refused(NO_SAVEPOINT)
        turn.savepoint = savepoint
        try:
            await store.create_outside_conversation(
                conversation_id,
                email,
                title=UNLOGGED_TITLE.format(app=outside.source_name(source)),
                source=source,
                account=account,
            )
            await store.create_conversation_turn(
                turn.id, conversation_id, email, "outside"
            )
            await store.set_conversation_turn_savepoint(turn.id, savepoint)
        except Exception:
            log.exception("could not record a write turn for a chat held elsewhere")
            raise Refused(NOT_RECORDED) from None
        _open = _Open(turn, conversation_id, email, source, account, held, follows)
    finally:
        if _open is None or _open.turn is not turn:
            turn.finish(TurnState.ERROR, "not opened")
    _open.watcher = spawn(_watch(_open), name="outside-write-idle")
    return _open


def _write_page(target: Path, content: str, *, replace: bool, dry: bool) -> str:
    """The file write, off the event loop. Returns what to tell the model.

    `dry` checks and writes nothing. It is run before a turn is opened, so a
    write that was never going to happen does not hold the instance.
    """
    existed = target.is_file()
    if existed and not replace:
        msg = (
            "There is already a page there and it was left as it is. Read it "
            "with wiki_read; then change part of it with wiki_edit, or send "
            "the whole new page again with replace=true."
        )
        raise Refused(msg)
    if dry:
        return ""
    if kb.write_kb_file_safely(str(target), content) is None:
        msg = "That path is outside the wiki. Nothing was written."
        raise Refused(msg)
    return "Replaced" if existed else "Created"


def _edit_page(
    target: Path, old: str, new: str, *, replace_all: bool, dry: bool
) -> str:
    """Read, modify, write: the whole file every time, never an append."""
    if not target.is_file():
        msg = "There is no page there. wiki_list shows what there is."
        raise Refused(msg)
    current = target.read_text(encoding="utf-8")
    count = current.count(old)
    if not old or count == 0:
        msg = (
            "`old_string` is not in the page as it is now, so nothing was "
            "changed. Read the page again with wiki_read and copy the text "
            "exactly."
        )
        raise Refused(msg)
    if count > 1 and not replace_all:
        msg = (
            f"`old_string` is in the page {count} times, so nothing was "
            "changed. Include more of the text around it, or pass "
            "replace_all=true."
        )
        raise Refused(msg)
    changed = current.replace(old, new, -1 if replace_all else 1)
    if len(changed.encode()) > config.max_edit_bytes:
        msg = "The page would be too large after that change. Nothing was changed."
        raise Refused(msg)
    if dry:
        return ""
    target.write_text(changed, encoding="utf-8")
    return f"Changed {count if replace_all else 1} place(s) in"


async def _do(
    name: str, email: str, path: str, chat: str, source: str, work: Any
) -> str:
    """Run one write inside the turn it belongs to, and record its line."""
    # In threads, like the write itself: both ask the mount, and the first
    # thing to ask it after the machine has slept can wait on a connection
    # that died (tests/test_mount_off_loop.py).
    target = await asyncio.to_thread(_target, path)
    if not await asyncio.to_thread(kb.is_mounted):
        raise Refused(NO_MOUNT)
    shown = clean_path(path)
    async with outside.lock():
        try:
            await asyncio.to_thread(work, target, dry=True)
        except OSError as exc:
            log.warning("could not read a page for a chat held elsewhere: %s", exc)
            raise Refused(NO_MOUNT) from None
        held = await _admit(email.lower(), chat, source)
        try:
            did = await asyncio.to_thread(work, target, dry=False)
        except Refused as exc:
            held.lines += _line(name, shown, ok=False, detail=str(exc)[:200])
            raise
        except OSError as exc:
            log.warning("a write from a chat held elsewhere failed: %s", exc)
            held.lines += _line(name, shown, ok=False, detail="the write failed")
            msg = "The wiki refused that write. The page is as it was."
            raise Refused(msg) from None
        finally:
            held.last_write = time.time()
        held.lines += _line(name, shown, ok=True)
    return (
        f"{did} {shown}. The household can see this in its app and undo it "
        "there with Revert."
    )


async def write(
    email: str,
    path: str,
    content: str,
    *,
    replace: bool = False,
    chat: str = "",
    source: str = "",
) -> str:
    """Write one whole page. Raises Refused, having written nothing."""
    if len(content.encode()) > config.max_edit_bytes:
        msg = "That is too large for one page. Nothing was written."
        raise Refused(msg)
    return await _do(
        "Write",
        email,
        path,
        chat,
        source,
        lambda target, *, dry: _write_page(target, content, replace=replace, dry=dry),
    )


async def edit(
    email: str,
    path: str,
    old_string: str,
    new_string: str,
    *,
    replace_all: bool = False,
    chat: str = "",
    source: str = "",
) -> str:
    """Change part of one page. Raises Refused, having changed nothing."""
    return await _do(
        "Edit",
        email,
        path,
        chat,
        source,
        lambda target, *, dry: _edit_page(
            target, old_string, new_string, replace_all=replace_all, dry=dry
        ),
    )


# --- ending ------------------------------------------------------------------


async def _end(held: _Open) -> list[tuple[str, str]]:
    """Let the instance go. The caller holds the lock and logs the lines."""
    global _open  # noqa: PLW0603 - see _admit
    if _open is held:
        _open = None
    if held.watcher is not None and held.watcher is not asyncio.current_task():
        held.watcher.cancel()
    if not held.turn.finished:
        held.turn.finish(TurnState.DONE)
    if _store is not None:
        try:
            await _store.finish_conversation_turn(held.turn.id, "done")
        except Exception:
            log.exception("could not record the end of write turn %s", held.turn.id)
    # Detached, as after any turn: it is a round trip to a third party.
    spawn(search.reindex(), name="reindex")
    return held.lines


async def _close_for(turn_id: str, replied: bool) -> list[tuple[str, str]]:  # noqa: FBT001 - outside._written's shape
    """`outside._write`'s question: what did this turn write? Ends it if open.

    Called with the lock held, just before the turn goes into the log. A
    reply also ends a later stretch of the same turn (`follows`): the turn is
    over, and holding the instance until the clock ran out would keep the
    household waiting on nothing. That stretch is logged after this turn, so
    the chat reads in the order things happened.
    """
    if _open is not None and _open.turn.id == turn_id:
        return await _end(_open)
    if replied and _open is not None and _open.follows == turn_id:
        later = _open
        await _end(later)
        spawn(_log_after(later), name="outside-write-log")
    return _kept.pop(turn_id, [])


def _alone_message(held: _Open) -> str:
    """The stand-in for a message, for writes no logged turn carries."""
    text = CONTINUED_MESSAGE if held.follows else UNLOGGED_MESSAGE
    return text.format(app=outside.source_name(held.source))


async def _log_after(held: _Open) -> None:
    """Log a stretch once whoever holds the lock now has logged theirs."""
    async with outside.lock():
        await _log_alone(held, _alone_message(held))


async def _log_alone(held: _Open, message: str) -> None:
    """Log writes that no logged turn will carry, as a turn by themselves."""
    if _store is None:
        return
    row = {
        "turn_id": held.turn.id,
        "source": held.source,
        "account": held.account,
        "actor_email": held.email,
    }
    events = outside._events(  # noqa: SLF001 - one shape for a logged turn
        row, message, "", lines=held.lines, wrote=True, unlogged=True
    )
    try:
        await outside.append_turn(
            _store, held.conversation_id, held.turn.id, held.email, events
        )
    except Exception:
        log.exception("could not log the writes of turn %s", held.turn.id)


def _idle(held: _Open) -> bool:
    return time.time() - held.last_write >= config.outside_write_idle_seconds


async def _end_if_idle() -> bool:
    """End the open stretch if its time is up. The caller holds the lock."""
    held = _open
    if held is None or held.turn.finished or not _idle(held):
        return False
    lines = await _end(held)
    if held.held:
        # Its reply may still come, and is what logs it. Kept for that, and
        # only for so long: see `settle_written`.
        _kept[held.turn.id] = lines
        while len(_kept) > MAX_KEPT_TURNS:
            _kept.pop(next(iter(_kept)))
        _start_settling()
    else:
        await _log_alone(held, _alone_message(held))
    return True


async def end_if_idle() -> bool:
    """End the open stretch of writes if nothing has written for a while."""
    async with outside.lock():
        return await _end_if_idle()


async def _watch(held: _Open) -> None:
    """The clock behind rule 5. Sleeps in short steps and reads the wall
    clock, so a machine suspended mid-turn ends it on waking."""
    while not held.turn.finished:
        await asyncio.sleep(WATCH_STEP_SECONDS)
        try:
            if await end_if_idle():
                return
        except Exception:
            log.exception("could not end an idle write turn; trying again")


async def settle_written() -> bool:
    """Log the turns that wrote and whose reply is overdue, as unanswered.

    True while any is still within its time. A reply that never comes (the
    answer was interrupted, the app was closed, the hook that sends replies
    failed) otherwise left the page in the wiki with no chat showing it and
    no button to revert it, until that chat was answered again or a restart
    found the message a day old. Read from the store, so it also finds what
    an earlier process left. Raises what the log raises.
    """
    if _store is None:
        return False
    async with outside.lock():
        rows = await _store.outside_turns_written_unlogged(
            due_seconds=REPLY_WINDOW_SECONDS
        )
        for row in rows:
            if row["due"]:
                await outside.settle_unanswered(row)
    return any(not row["due"] for row in rows)


async def _settle_later() -> None:
    """Look until nothing that wrote is waiting for a reply any more."""
    while True:
        await asyncio.sleep(SETTLE_STEP_SECONDS)
        try:
            if not await settle_written():
                return
        except Exception:
            log.exception("could not log a write turn whose reply never came")


def _start_settling() -> None:
    global _settling  # noqa: PLW0603 - one looker per process
    if _settling is None or _settling.done():
        _settling = spawn(_settle_later(), name="outside-write-settle")


async def close_orphaned() -> int:
    """Startup: end write turns the last process was stopped in the middle of.

    Their tool lines went with that process. A turn whose message is still
    held will be logged when its reply comes, or written off as unanswered;
    one with nothing held is logged now, saying what is not known. Never
    raises.
    """
    if _store is None:
        return 0
    closed = 0
    try:
        async with outside.lock():
            for row in await _store.running_outside_turns():
                await _store.finish_conversation_turn(row["turn_id"], "done")
                closed += 1
                held = await _store.outside_turn(row["turn_id"])
                if held is not None and held["logged_at"] is None:
                    continue
                app = outside.source_name(row["source"])
                events = outside._events(  # noqa: SLF001 - as in _log_alone
                    row, CUT_OFF_MESSAGE.format(app=app), "", wrote=True, unlogged=True
                )
                await outside.append_turn(
                    _store,
                    row["conversation_id"],
                    row["turn_id"],
                    row["actor_email"],
                    events,
                    touch=False,
                )
    except Exception:
        log.exception("could not close write turns left open by a restart")
    # A turn the last process ended on the clock, or one closed just now,
    # may still be waiting for a reply that is not coming.
    _start_settling()
    return closed
