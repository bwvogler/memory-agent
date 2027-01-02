"""Chats that happened in another Claude app, logged into the household's.

A person signed in to `/mcp` as themselves (docs/decisions/0014) can log what
they said to Claude on claude.ai, or in Claude Code, beside the chats held
here. It is then found by chat search like anything else said, and is named
for what it is everywhere it is drawn. See docs/decisions/0033.

Five rules shape this file.

1. **A turn is written whole or not at all.** The message arrives when it is
   sent and the reply minutes later, from two calls. A `user_message` with no
   terminal event is a turn every client draws as still working, and startup
   would close it as interrupted. So the message is held in `outside_turns`
   until its reply comes, and then both go into the event log together.
2. **A turn that only talked is nobody's turn here.** No `Registry.begin`, no
   savepoint, no row in `conversation_turns` (a revert would list it as
   something it undoes) and none in `turn_outcomes` (the denominator for
   failure rates, and the cost ledger). Nothing here saw how it ended or what
   it cost. A turn that *wrote* to the wiki is the exception, and only for
   the first three: app/outside_writes.py takes the instance and a savepoint
   around its writes, and the turn is logged with them so Revert can name it
   (docs/decisions/0034).
3. **The author is the verified caller.** The email comes from the token, and
   there is no argument for it. It is also part of the chat's id, so one
   person cannot write into another's logged chat.
4. **The id says it is outside.** A chat held here has a random id (UUID
   version 4); one from outside is derived from its author, app and id there
   (version 5). So the same chat always lands in the same place with no
   lookup, it can never be a chat held here, and `is_outside` needs no query.
5. **`source` and `account` are labels.** They are what the caller said.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from . import chat_search, related
from .conversations import conversations
from .interact import json_event
from .turns import spawn

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .session_store import PostgresSessionStore

log = logging.getLogger(__name__)

# The apps a turn may be logged from, and how each is named on screen.
SOURCES = chat_search.SOURCE_NAMES

_NAMESPACE = uuid.UUID("7e0c2f0a-6b52-4b0e-9d0f-3a5c1e1f0032")
_OUTSIDE_VERSION = 5

# A pasted document is part of what was said, so the bound is generous. What
# is cut is counted in the text itself.
MAX_TEXT_CHARS = 100_000
MAX_LABEL_CHARS = 60
MAX_KEY_CHARS = 200
TITLE_CHARS = 60
# A message still waiting for its reply after this long at a startup never
# got one: the app was closed, or the hook that sends replies failed.
GIVE_UP_SECONDS = 24 * 3600.0

READ_ONLY = (
    "This chat happened in {where} and is a record here. The agent has none "
    "of its context, so continue it there, or start a new chat."
)

_store: PostgresSessionStore | None = None
# One writer at a time: "is it logged yet" and the write are two steps, and a
# client that times out sends the same turn again while the first is running.
_lock = asyncio.Lock()


# Set by app/outside_writes.py. Given a turn's id and whether its reply came,
# it ends the stretch of wiki writes that turn has open, if any, and returns
# their tool lines, so the turn goes into the log whole with what it wrote. A
# callback and not an import: that module is built on this one.
_written: Callable[[str, bool], Awaitable[list[tuple[str, str]]]] | None = None


class LogError(ValueError):
    """What was asked cannot be logged, in words for the caller."""


def lock() -> asyncio.Lock:
    """The one lock for logging and for wiki writes from outside.

    Shared on purpose: whether a write's turn is still waiting for its reply,
    and the reply arriving, are one question asked from two places.
    """
    return _lock


def attach_writes(
    written: Callable[[str, bool], Awaitable[list[tuple[str, str]]]] | None,
) -> None:
    global _written  # noqa: PLW0603 - one per process, as the store is
    _written = written


def attach_store(store: PostgresSessionStore | None) -> None:
    global _store  # noqa: PLW0603 - one store per process, as in signals.py
    _store = store


def chat_id_for(email: str, source: str, chat: str) -> str:
    return uuid.uuid5(_NAMESPACE, f"{email.lower()}\n{source}\n{chat}").hex


def turn_id_for(conversation_id: str, turn: str) -> str:
    return uuid.uuid5(_NAMESPACE, f"{conversation_id}\n{turn}").hex


def is_outside(conversation_id: str) -> bool:
    """Whether this is the id of a chat that happened somewhere else. Pure."""
    try:
        return uuid.UUID(hex=conversation_id).version == _OUTSIDE_VERSION
    except (ValueError, AttributeError, TypeError):
        return False


def source_name(source: str | None) -> str:
    return SOURCES.get(source or "", source or "another app")


def read_only_reason(source: str | None = None) -> str:
    return READ_ONLY.format(where=source_name(source))


def _text(value: str) -> str:
    """What was said, storable and bounded, saying so if it was cut."""
    text = chat_search.storable(value).strip()
    if len(text) <= MAX_TEXT_CHARS:
        return text
    cut = len(text) - MAX_TEXT_CHARS
    return f"{text[:MAX_TEXT_CHARS]}\n\n[{cut:,} more characters were not logged]"


def _label(value: str, limit: int = MAX_LABEL_CHARS) -> str:
    return " ".join(chat_search.storable(value).split())[:limit]


# A hook's `${field}` that names nothing may arrive as written. Stored, it
# would be a model called "${model}".
_UNFILLED = re.compile(r"\A\$\{[^}]*\}\Z")


def _reported(value: str) -> str | None:
    """A figure as reported, or None. Unknown is never a guess or a zero."""
    label = _label(value)
    return None if not label or _UNFILLED.match(label) else label


def _title(title: str, message: str) -> str:
    """The chat's name there, or the start of what was first said. No model
    call: a logged chat must cost this household nothing."""
    words = _reported(title) or _label(message, TITLE_CHARS + 1)
    return words if len(words) <= TITLE_CHARS else words[:TITLE_CHARS].rstrip() + "…"


def _events(
    row: dict[str, Any],
    message: str,
    reply: str,
    *,
    lines: list[tuple[str, str]] | None = None,
    wrote: bool = False,
    unlogged: bool = False,
    offered: str | None = None,
) -> list[tuple[str, str]]:
    """A whole turn as the event log holds one. Pure.

    `lines` are the tool lines of what it wrote to the wiki, between the
    message and the reply as they happened. `wrote` is what leaves the Revert
    button on the turn; `unlogged` says the message is a stand-in, for writes
    from a chat that logs nothing. `offered` is the `related` event of the
    pages put in front of the message, straight after it as in a turn of
    ours, and it is what stops those pages being offered to this chat again.
    """
    said = {
        "turn_id": row["turn_id"],
        "source": row["source"],
        "account": row["account"],
    }
    events = [
        ("user_message", json_event(text=message, actor=row["actor_email"], **said))
    ]
    if offered:
        events.append((related.EVENT, offered))
    events += lines or []
    if reply:
        events.append(("text", reply))
    done: dict[str, Any] = {"outside": True, "no_reply": not reply and not unlogged}
    if wrote or lines:
        done["wrote"] = True
    if unlogged:
        done["unlogged"] = True
    events.append(("turn_done", json_event(**done, **said)))
    return events


async def append_turn(
    store: PostgresSessionStore,
    conversation_id: str,
    turn_id: str,
    actor: str,
    events: list[tuple[str, str]],
    *,
    touch: bool = True,
) -> bool:
    """Put one whole turn into a chat's log unless it is already there.

    True if it is there afterwards and was not before. Through the live
    Conversation and never by SQL: it owns the numbering, and someone may
    have the chat open. Raises LogError if the log would not take it.
    """
    conv = await conversations.get_or_load(conversation_id)
    await conv.flush(store, touch=touch)
    if await store.read_turn_events(conv.id, turn_id):
        return False
    for kind, data in events:
        conv.append(kind, data, turn_id=turn_id, actor=actor)
    await conv.flush(store, touch=touch)
    # `flush` logs a failure and keeps the events to try again. Held until
    # they are really there, so nothing is dropped on its say-so.
    if await store.max_conversation_seq(conv.id) < conv.next_seq:
        msg = "The log could not be written just now. Send the same turn again."
        raise LogError(msg)
    return True


async def _write(
    store: PostgresSessionStore,
    row: dict[str, Any],
    reply: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    touch: bool = True,
) -> None:
    """Put one held turn into the event log, once, and let its copy go.

    The log is asked first (`append_turn`), because a write whose answer was
    lost looks like one that never happened.
    """
    turn_id, conversation_id = row["turn_id"], row["conversation_id"]
    # Its writes end with it: the stretch a reply closes is the one its own
    # turn opened, and a message written off unanswered keeps none open.
    lines = await _written(turn_id, bool(reply)) if _written else []
    wrote = bool(lines) or await store.outside_turn_wrote(turn_id)
    events = _events(
        row,
        row["message"] or "",
        reply,
        lines=lines,
        wrote=wrote,
        offered=row.get("related"),
    )
    added = await append_turn(
        store, conversation_id, turn_id, row["actor_email"], events, touch=touch
    )
    replied = bool(reply)
    if not added:
        logged = await store.read_turn_events(conversation_id, turn_id)
        replied = any(e["kind"] == "text" for e in logged)
    await store.finish_outside_turn(
        row["turn_id"], replied=replied, model=model, effort=effort
    )


async def _settle(
    store: PostgresSessionStore,
    conversation_id: str | None = None,
    *,
    before: str = "",
    older_than_seconds: float = 0,
    touch: bool = True,
) -> int:
    """Log messages whose reply is never coming, saying none was logged.

    With `before`, only those that arrived ahead of that turn. A message sent
    while Claude is still answering an earlier one waits alongside it, and
    must not be written off because the earlier reply came in.
    """
    settled = 0
    for row in await store.outside_turns_waiting(
        conversation_id, older_than_seconds=older_than_seconds
    ):
        if row["turn_id"] == before:
            break
        await _write(store, row, "", touch=touch)
        settled += 1
    return settled


async def settle_unanswered(row: dict[str, Any]) -> None:
    """Log one held message as having no reply, ahead of `GIVE_UP_SECONDS`.

    For a turn that wrote to the wiki (app/outside_writes.py). What was said
    can wait a day for its reply; a page that was written cannot, because
    until the turn is in the log no chat shows it and no button reverts it.
    The caller holds the lock. Whatever arrived in its chat before it goes in
    first, so the chat reads in order.
    """
    if _store is None:
        return
    await _settle(_store, row["conversation_id"], before=row["turn_id"])
    await _write(_store, row, "")
    spawn(chat_search.index(row["conversation_id"]), name="chat-search-index")


async def settle_stale() -> int:
    """Startup: the last message of a chat has no next message to settle it.
    Never raises."""
    if _store is None:
        return 0
    try:
        async with _lock:
            return await _settle(
                _store, older_than_seconds=GIVE_UP_SECONDS, touch=False
            )
    except Exception:
        log.exception("could not settle messages logged without a reply")
        return 0


async def offer_related(logged: dict[str, Any], message: str) -> str:
    """The related-pages note for a message just logged, or "".

    `logged` is `log_turn`'s answer. Only for a message heard for the first
    time: one sent twice already had its note, and a second lookup would find
    its own pages used up and say nothing in their place. The event is kept
    with the held message, so it is logged with the turn and the pages are
    not offered to this chat again. If it cannot be kept there is no note:
    a note with no event would be offered again with every message.
    Never raises, and a failure is no note (app/related.py, rule 4).
    """
    store = _store
    conversation_id, turn_id = logged.get("chat"), logged.get("turn")
    if store is None or not (logged.get("new") and conversation_id and turn_id):
        return ""

    async def waiting() -> list[str]:
        rows = await store.outside_turns_waiting(conversation_id)
        return [row["related"] for row in rows if row.get("related")]

    try:
        found = await related.find_outside(
            conversation_id, turn_id, _text(message), held=waiting
        )
        if found is None or not await store.keep_outside_related(turn_id, found.event):
            return ""
    except Exception:
        log.exception("could not offer related pages to a chat held elsewhere")
        return ""
    return found.note


def _key(value: str, name: str) -> str:
    key = _reported(value) if len(value) <= MAX_KEY_CHARS else None
    if key is None:
        msg = f"`{name}` must be that app's own id, at most {MAX_KEY_CHARS} characters."
        raise LogError(msg)
    return key


def chat_id_of(email: str, source: str, chat: str) -> str:
    """Our id for a chat named by that app's own id, or "" if it names none."""
    if source not in SOURCES:
        return ""
    try:
        return chat_id_for(email, source, _key(chat, "chat"))
    except LogError:
        return ""


async def _turn_id(
    store: PostgresSessionStore, conversation_id: str, turn: str, said: str, answer: str
) -> str:
    """Our id for the turn, from the app's own or from a stand-in for one.

    Not every app fills a turn id into its hooks. Without one, a reply
    belongs to the chat's newest message still waiting, a message sent twice
    is the one already waiting, and a turn sent whole is named by what it
    says. That keeps "sending it twice is safe" true; what it cannot do is
    tell apart two identical messages sent before either is answered.
    """
    if _reported(turn):
        return turn_id_for(conversation_id, _key(turn, "turn"))
    if said and answer:
        whole = hashlib.sha256(f"{said}\n\n{answer}".encode()).hexdigest()
        return turn_id_for(conversation_id, f"said\n{whole}")
    waiting = await store.outside_turns_waiting(conversation_id)
    newest = waiting[-1] if waiting else None
    if newest is not None and (not said or newest["message"] == said):
        return newest["turn_id"]
    if not said:
        msg = "No message is waiting in this chat, so its reply has no place."
        raise LogError(msg)
    return turn_id_for(conversation_id, f"new\n{uuid.uuid4().hex}")


async def log_turn(
    email: str,
    *,
    source: str,
    chat: str,
    turn: str = "",
    message: str = "",
    reply: str = "",
    account: str = "",
    title: str = "",
    model: str = "",
    effort: str = "",
) -> dict[str, Any]:
    """Log one turn, or the half of it that has happened so far.

    Safe to send twice. Raises LogError for anything the caller can act on.
    `first` in the answer says this chat had never been heard from before,
    which is when its session is told how to work with the wiki. `new` says
    this message had not, which is when it is searched for (`offer_related`),
    and `turn` is our id for it.
    """
    if _store is None:
        msg = "This household keeps no chat log, so there is nowhere to log to."
        raise LogError(msg)
    if source not in SOURCES:
        msg = f"`source` must be one of: {', '.join(SOURCES)}."
        raise LogError(msg)
    store = _store
    conversation_id = chat_id_for(email, source, _key(chat, "chat"))
    said, answer = _text(message), _text(reply)
    done: dict[str, Any] = {"ok": True, "chat": conversation_id, "status": "logged"}
    async with _lock:
        turn_id = await _turn_id(store, conversation_id, turn, said, answer)
        done["turn"] = turn_id
        row = await store.outside_turn(turn_id)
        if row is not None and row["logged_at"] is not None:
            if answer and not row["replied"]:
                msg = "This turn was already logged as having no reply."
                raise LogError(msg)
            return {**done, "status": "already logged"}
        if row is None:
            if not said:
                msg = "No message was logged for this turn, so its reply has no place."
                raise LogError(msg)
            label = _reported(account)
            done["new"] = True
            done["first"] = not await store.outside_chat_known(conversation_id)
            await store.create_outside_conversation(
                conversation_id,
                email,
                title=_title(title, said),
                source=source,
                account=label,
            )
            await store.hold_outside_message(
                turn_id,
                conversation_id,
                email,
                source=source,
                account=label,
                message=said,
            )
            row = await store.outside_turn(turn_id)
        if not answer:
            return {**done, "status": "waiting for the reply"}
        assert row is not None  # noqa: S101 - written just above, under the lock
        # Anything that arrived earlier and is still waiting was overtaken by
        # this turn, and goes in ahead of it so the chat reads in order.
        await _settle(store, conversation_id, before=turn_id)
        await _write(
            store, row, answer, model=_reported(model), effort=_reported(effort)
        )
    spawn(chat_search.index(conversation_id), name="chat-search-index")
    return done
