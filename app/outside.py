"""Chats that happened in another Claude app, logged into the household's.

A person signed in to `/mcp` as themselves (docs/decisions/0014) can log what
they said to Claude on claude.ai, or in Claude Code, beside the chats held
here. It is then found by chat search like anything else said, and is named
for what it is everywhere it is drawn. See docs/decisions/0032.

Five rules shape this file.

1. **A turn is written whole or not at all.** The message arrives when it is
   sent and the reply minutes later, from two calls. A `user_message` with no
   terminal event is a turn every client draws as still working, and startup
   would close it as interrupted. So the message is held in `outside_turns`
   until its reply comes, and then both go into the event log together.
2. **It is nobody's turn here.** No `Registry.begin`, no savepoint, no row in
   `conversation_turns` (a revert would list it as something it undoes) and
   none in `turn_outcomes` (the denominator for failure rates, and the cost
   ledger). Nothing here saw how it ended or what it cost.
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
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from . import chat_search
from .conversations import conversations
from .interact import json_event
from .turns import spawn

if TYPE_CHECKING:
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


class LogError(ValueError):
    """What was asked cannot be logged, in words for the caller."""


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


def _events(row: dict[str, Any], message: str, reply: str) -> list[tuple[str, str]]:
    """A whole turn as the event log holds one. Pure."""
    said = {
        "turn_id": row["turn_id"],
        "source": row["source"],
        "account": row["account"],
    }
    events = [
        ("user_message", json_event(text=message, actor=row["actor_email"], **said))
    ]
    if reply:
        events.append(("text", reply))
    events.append(("turn_done", json_event(outside=True, no_reply=not reply, **said)))
    return events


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

    The log is asked first, because a write whose answer was lost looks like
    one that never happened. Through the live Conversation and never by SQL:
    it owns the numbering, and someone may have the chat open.
    """
    conv = await conversations.get_or_load(row["conversation_id"])
    await conv.flush(store, touch=touch)
    logged = await store.read_turn_events(conv.id, row["turn_id"])
    if not logged:
        for kind, data in _events(row, row["message"] or "", reply):
            conv.append(kind, data, turn_id=row["turn_id"], actor=row["actor_email"])
        await conv.flush(store, touch=touch)
        # `flush` logs a failure and keeps the events to try again. Held until
        # they are really there, so nothing is dropped on its say-so.
        if await store.max_conversation_seq(conv.id) < conv.next_seq:
            msg = "The log could not be written just now. Send the same turn again."
            raise LogError(msg)
    replied = bool(reply) if not logged else any(e["kind"] == "text" for e in logged)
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


def _key(value: str, name: str) -> str:
    key = _reported(value) if len(value) <= MAX_KEY_CHARS else None
    if key is None:
        msg = f"`{name}` must be that app's own id, at most {MAX_KEY_CHARS} characters."
        raise LogError(msg)
    return key


async def log_turn(
    email: str,
    *,
    source: str,
    chat: str,
    turn: str,
    message: str = "",
    reply: str = "",
    account: str = "",
    title: str = "",
    model: str = "",
    effort: str = "",
) -> dict[str, Any]:
    """Log one turn, or the half of it that has happened so far.

    Safe to send twice. Raises LogError for anything the caller can act on.
    """
    if _store is None:
        msg = "This household keeps no chat log, so there is nowhere to log to."
        raise LogError(msg)
    if source not in SOURCES:
        msg = f"`source` must be one of: {', '.join(SOURCES)}."
        raise LogError(msg)
    store = _store
    conversation_id = chat_id_for(email, source, _key(chat, "chat"))
    turn_id = turn_id_for(conversation_id, _key(turn, "turn"))
    said, answer = _text(message), _text(reply)
    done = {"ok": True, "chat": conversation_id, "status": "logged"}
    async with _lock:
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
