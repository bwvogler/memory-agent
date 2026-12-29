"""Household-shared, durable chat conversations.

The unit of state this module adds is the conversation, not the turn (see
docs/decisions/0017). A `turns.Turn` still exists and still savepoints, but
its event stream now lives here when it belongs to a conversation, so that:

* A reload replays the WHOLE conversation, not just the in-flight turn.
* Two household members watch the same live stream (app/main.py drops the
  per-turn ownership check that used to make this impossible).
* A message sent while a turn is running can be injected into it instead of
  refused, because the running turn and the new message share one seq space.

Durability and liveness are split deliberately. `Conversation.append` assigns
a seq and wakes subscribers immediately - a client tailing the stream must not
wait on a database round trip for every token of `text_delta`. A background
flusher batches writes to Postgres at ~100ms, matching the SDK's own
transcript-mirror cadence. `Conversation.flush` can be awaited directly by a
caller that needs a guarantee before it does something the client will trust
(the terminal SSE frame), which is the one place "batched" is not good enough.

Not every turn goes through here. Reflection and `/mcp` turns were never part
of a household conversation - they keep `turns.Turn`'s own private event
buffer unchanged, which is also what keeps every existing caller of that class
working without modification. Only a turn created with a `conversation_id`
(the browser path, `app/main.py`) uses this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .session_store import PostgresSessionStore

log = logging.getLogger(__name__)

FLUSH_INTERVAL_SECONDS = 0.1

# Generous in-memory tail. A reconnect within this many events of the head
# never touches Postgres; a cold process (restart, or a conversation nobody
# has touched this process's lifetime) reads its replay from the durable
# store instead - see Conversation.since's docstring.
EVENT_BUFFER_MAX = 5000


@dataclass
class ConvEvent:
    seq: int
    kind: str
    data: str
    turn_id: str | None = None
    actor: str | None = None


@dataclass
class Conversation:
    id: str
    next_seq: int = 0
    events: deque[ConvEvent] = field(
        default_factory=lambda: deque(maxlen=EVENT_BUFFER_MAX)
    )
    # Plans proposed here that nobody has decided yet, and plans a decision
    # is being recorded for - app/plans.py. In memory only: both are derived
    # caches of the event log, which is what a restart reads instead.
    # `decided_plans` also holds question cards whose answers are on their
    # way (app/questions.py): the same "a message deciding this exists".
    open_plans: list[str] = field(default_factory=list, repr=False)
    # The effort level this conversation was raised to (agent._effort_for),
    # kept so later turns stay there: changing effort between turns can
    # invalidate the prompt cache, so a raise happens once. In memory only -
    # a restart returns the conversation to AGENT_EFFORT.
    effort: str | None = None
    decided_plans: set[str] = field(default_factory=set, repr=False)
    _pending: list[ConvEvent] = field(default_factory=list, repr=False)
    _flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _waiters: list[asyncio.Event] = field(default_factory=list, repr=False)

    def append(
        self,
        kind: str,
        data: str,
        *,
        turn_id: str | None = None,
        actor: str | None = None,
    ) -> ConvEvent:
        self.next_seq += 1
        event = ConvEvent(
            seq=self.next_seq, kind=kind, data=data, turn_id=turn_id, actor=actor
        )
        self.events.append(event)
        self._pending.append(event)
        self._wake()
        return event

    def _wake(self) -> None:
        for waiter in self._waiters:
            waiter.set()
        self._waiters.clear()

    async def wait_for_change(self, timeout: float) -> None:  # noqa: ASYNC109 - see turns.Turn
        waiter = asyncio.Event()
        self._waiters.append(waiter)
        try:
            await asyncio.wait_for(waiter.wait(), timeout=timeout)
        except TimeoutError:
            pass
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)

    def since_buffered(self, seq: int) -> list[ConvEvent]:
        """Events after `seq` that are still in the in-memory tail.

        Not the whole answer for a caller replaying from further back than
        `EVENT_BUFFER_MAX` events ago - that caller must also read
        `store.read_conversation_events(id, after_seq=seq)` for anything
        older than `earliest_buffered_seq`. See app/main.py's SSE route.
        """
        return [e for e in self.events if e.seq > seq]

    @property
    def earliest_buffered_seq(self) -> int:
        """The seq before the oldest event still held in memory.

        Equals `next_seq` (i.e. "nothing buffered, ask Postgres for
        everything") when the buffer is empty - a fresh Conversation object
        after a restart, before anything has been appended in this process.
        """
        return self.events[0].seq - 1 if self.events else self.next_seq

    async def flush(
        self, store: PostgresSessionStore | None, *, touch: bool = True
    ) -> None:
        """Drain pending events to Postgres.

        Await this directly when a caller needs durability guaranteed before
        it does something the client will trust - the terminal SSE frame, in
        particular, must never claim `done` over events that are not yet
        safely stored (see turns.Turn.finish and app/main.py).
        """
        async with self._flush_lock:
            if not self._pending or store is None:
                return
            batch, self._pending = self._pending, []
            written = False
            try:
                await store.append_conversation_events(
                    self.id,
                    [
                        {
                            "seq": e.seq,
                            "turn_id": e.turn_id,
                            "kind": e.kind,
                            "data": e.data,
                            "actor": e.actor,
                        }
                        for e in batch
                    ],
                    touch=touch,
                )
                written = True
            except Exception:
                log.exception(
                    "failed to flush %d event(s) for conversation %s; will retry",
                    len(batch),
                    self.id,
                )
            finally:
                if not written:
                    # In `finally`, not `except Exception`: a flush can be
                    # CANCELLED mid-write - a caller's timeout, or Stop - and
                    # a batch put back only on an error was then in neither
                    # this list nor Postgres, for good. The write is
                    # idempotent on (conversation_id, seq), so a batch whose
                    # commit did land is safe to send again.
                    #
                    # At the FRONT: a later flush must not reorder these
                    # ahead of events appended since, which would write seq
                    # out of order (harmless to the unique key, but confusing
                    # to read).
                    self._pending = batch + self._pending


EDIT_KIND = "kb_edit"
# A startup that could not read an orphaned turn's events retries the one
# thing that depended on them, for about five minutes.
CARD_RETRY_ATTEMPTS = 10
CARD_RETRY_SECONDS = 30.0
EDIT_UNDONE_KIND = "kb_edit_undone"


def _card_ref(events: Iterable[dict]) -> str:
    """The question card a turn's `user_message` events name, or ""."""
    for event in events:
        if event.get("kind") != "user_message":
            continue
        try:
            card_id = json.loads(event.get("data") or "{}").get("card_ref")
        except ValueError:
            continue
        if card_id:
            return str(card_id)
    return ""


def pending_edits(events: Iterable[tuple[str, str]]) -> list[dict]:
    """Hand edits and undos the agent has not been told about, in order.

    "Not told" is defined by the log itself: everything after the last
    `user_message`, because the note about them rides on the next message
    (`agent.edit_note`). An edit undone before that message is dropped
    outright - telling the agent about a change that is no longer in the file
    would be worse than saying nothing. An undo whose edit is NOT pending is
    the opposite case: the agent was already told about that edit, so the
    undo is reported as one of its own (`"undone": True`), or the agent keeps
    believing in text the page no longer holds.
    """
    edits: dict[str, dict] = {}
    for kind, data in events:
        if kind == "user_message":
            edits.clear()
            continue
        if kind not in (EDIT_KIND, EDIT_UNDONE_KIND):
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        edit_id = str(payload.get("edit_id") or "")
        if kind == EDIT_KIND:
            edits[edit_id] = payload
        elif edits.pop(edit_id, None) is None:
            edits["undo:" + edit_id] = {**payload, "undone": True}
    return list(edits.values())


class ConversationRegistry:
    """In-process cache of live Conversations, backed by Postgres.

    Deliberately unbounded (unlike turns.Registry, which evicts): a household
    has few enough conversations that holding them all costs nothing, and
    unlike a Turn a Conversation is never "finished" - there is no eviction
    rule that would not eventually forget one still in the sidebar.
    """

    def __init__(self) -> None:
        self._conversations: dict[str, Conversation] = {}
        self._store: PostgresSessionStore | None = None
        self._flusher_task: asyncio.Task[None] | None = None
        # Held so a retry is not garbage-collected mid-sleep.
        self._retries: set[asyncio.Task[None]] = set()

    def attach_store(self, store: PostgresSessionStore | None) -> None:
        self._store = store

    async def get_or_load(self, conversation_id: str) -> Conversation:
        """The live Conversation, creating it and seeding `next_seq` on first
        touch this process (e.g. after a restart, or the first message since
        boot). Idempotent: a second call for an already-loaded id is free."""
        conv = self._conversations.get(conversation_id)
        if conv is not None:
            return conv
        conv = Conversation(id=conversation_id)
        if self._store is not None:
            try:
                conv.next_seq = await self._store.max_conversation_seq(conversation_id)
            except Exception:
                log.exception(
                    "could not seed seq counter for conversation %s from the store; "
                    "starting at 0, which is only safe for a conversation that has "
                    "never been flushed",
                    conversation_id,
                )
        self._conversations[conversation_id] = conv
        return conv

    def get(self, conversation_id: str) -> Conversation | None:
        return self._conversations.get(conversation_id)

    async def unseen_edits(
        self, conversation_id: str, *, before_seq: int | None = None
    ) -> list[dict]:
        """Hand edits made in this conversation since its last message.

        With `before_seq`, "its last message" is the last `user_message` before
        that seq - the caller has already appended the message the note rides
        on, which is how a message that waited in the queue still hears about
        edits made while it waited.

        Derived from the event log rather than kept in a list beside it, so a
        restart between an edit and the next message loses nothing. The
        in-memory tail answers when it reaches back to a `user_message` (or to
        the conversation's first event); otherwise the store does, after a
        flush so it has seen what the tail has. Never raises: a message must
        still send if this cannot be answered.
        """
        conv = await self.get_or_load(conversation_id)
        limit = before_seq if before_seq is not None else conv.next_seq + 1
        buffered = [(e.kind, e.data) for e in conv.events if e.seq < limit]
        reaches_back = conv.earliest_buffered_seq == 0 or any(
            kind == "user_message" for kind, _ in buffered
        )
        if reaches_back or self._store is None:
            return pending_edits(buffered)
        try:
            await conv.flush(self._store, touch=False)
            rows = await self._store.read_edit_events_since_last_message(
                conversation_id, before_seq=limit
            )
        except Exception:
            log.exception("could not read hand edits for %s", conversation_id)
            return pending_edits(buffered)
        return pending_edits((r["kind"], r["data"]) for r in rows)

    async def events_of_kinds(
        self, conversation_id: str, kinds: tuple[str, ...], *, mentioning: str
    ) -> list[tuple[str, str]]:
        """This conversation's events of `kinds` whose data mentions a string.

        The in-memory tail answers only when it holds the conversation's
        whole history; otherwise the store does, after a flush so it has seen
        what the tail has. "The tail already has a match" used to answer too,
        on the reasoning that a plan's resolution always follows the plan, so
        a tail holding the plan holds everything about it. That is true of
        the plan and false of the resolution: after a restart the tail holds
        a plan's `plan_resolved` and not the plan, so a caller asking once
        the plan was decided (`agent._decided_plans`) was told there was no
        plan, without the store being read. Never raises - an unreadable
        store reads as whatever the tail holds.
        """
        conv = await self.get_or_load(conversation_id)
        buffered = [
            (e.kind, e.data)
            for e in conv.events
            if e.kind in kinds and mentioning in e.data
        ]
        if conv.earliest_buffered_seq == 0 or self._store is None:
            return buffered
        try:
            await conv.flush(self._store, touch=False)
            rows = await self._store.read_events_of_kinds(
                conversation_id, list(kinds), mentioning=mentioning
            )
        except Exception:
            log.exception("could not read %s events for %s", kinds, conversation_id)
            return buffered
        return [(r["kind"], r["data"]) for r in rows]

    async def flush_all(self) -> None:
        for conv in list(self._conversations.values()):
            await conv.flush(self._store)

    async def flush_one(self, conversation_id: str) -> None:
        """Await durability for one conversation - see turns.Turn.finish's
        caller in app/agent.py, which needs this before a client is told the
        turn is `done`."""
        conv = self._conversations.get(conversation_id)
        if conv is not None:
            await conv.flush(self._store)

    # -- thin delegation to the store, so agent.py need not import it directly --
    #
    # Every method here logs-and-continues on failure rather than raising: a
    # turn that cannot reach the durable store should still run, the same
    # call app/kb.py makes about beads. What matters is that the turn's
    # events themselves are still flushed (they retry - see Conversation.flush)
    # even if this bookkeeping row is not.

    async def record_turn_start(
        self, turn_id: str, conversation_id: str, actor_email: str, kind: str = "chat"
    ) -> None:
        if self._store is None:
            return
        try:
            await self._store.create_conversation_turn(
                turn_id, conversation_id, actor_email, kind
            )
        except Exception:
            log.exception("could not record the start of turn %s", turn_id)

    async def record_turn_savepoint(self, turn_id: str, savepoint: str) -> None:
        if self._store is None:
            return
        try:
            await self._store.set_conversation_turn_savepoint(turn_id, savepoint)
        except Exception:
            log.exception("could not record the savepoint for turn %s", turn_id)

    # -- reading a finished turn back, for Flag and Revert after a restart --
    #
    # These return None / [] on any failure, like the writers above: a route
    # that cannot reach the store answers 404 or quotes no reply, which is the
    # behaviour before these existed, never a 500.

    async def turn_facts(self, turn_id: str) -> dict | None:
        if self._store is None:
            return None
        try:
            return await self._store.conversation_turn_facts(turn_id)
        except Exception:
            log.exception("could not read turn %s back from the store", turn_id)
            return None

    async def turns_by_id(self, turn_ids: list[str]) -> list[dict]:
        if self._store is None or not turn_ids:
            return []
        try:
            return await self._store.conversation_turns_by_id(turn_ids)
        except Exception:
            log.exception("could not read %d turn(s) from the store", len(turn_ids))
            return []

    async def turns_without_savepoint(
        self, since: float, exclude: str
    ) -> list[dict] | None:
        """Conversation turns since `since` with no savepoint; None if unknown.

        None, unlike the readers above, because a revert has to tell "none"
        from "could not look": the second must not be read as permission to
        undo turns nobody was shown.
        """
        if self._store is None:
            return []
        try:
            return await self._store.conversation_turns_without_savepoint(
                datetime.fromtimestamp(since, UTC), exclude
            )
        except Exception:
            log.exception("could not read turns without a savepoint")
            return None

    async def turn_events(self, conversation_id: str, turn_id: str) -> list[dict]:
        """One turn's events from Postgres, after flushing what is pending.

        The in-memory tail holds only what this process appended, so after a
        restart it has none of an old turn's events; the store has all of them.
        """
        if self._store is None:
            return []
        await self.flush_one(conversation_id)
        try:
            return await self._store.read_turn_events(conversation_id, turn_id)
        except Exception:
            log.exception("could not read events for turn %s", turn_id)
            return []

    async def record_turn_end(self, turn_id: str, state: str) -> None:
        if self._store is None:
            return
        try:
            await self._store.finish_conversation_turn(turn_id, state)
        except Exception:
            log.exception("could not record the end of turn %s", turn_id)

    async def close_orphaned_turns(self) -> list[str]:
        """Append `turn_failed` to every turn the log shows as never ending.

        Call at startup only, before any turn can begin: the registry is
        in-process, so at that moment nothing is running, and any turn the
        durable log leaves open died with the previous process (a deploy, a
        crash, a machine restart mid-turn). Without this every client replays
        such a turn as still working, on every load, forever - the client
        clears its indicator only on a terminal event (static/app.js
        finishTurn), and nothing would ever send one.

        The event lands at the end of the log, so it reaches the client after
        any later turns; finishTurn ignores a terminal event for a turn that
        is no longer current. That case - an orphan earlier in a
        conversation's history - is closed client-side instead: static/app.js
        retires an unfinished bubble when the next turn starts, since turns run
        one at a time and a newer turn means the older one is over.
        """
        if self._store is None:
            return []
        try:
            orphans = await self._store.unfinished_conversation_turns()
        except Exception:
            log.exception("could not look for turns orphaned by a restart")
            return []
        closed = []
        for conversation_id, turn_id in orphans:
            conv = await self.get_or_load(conversation_id)
            # A question card closes when its message starts. This turn never
            # finished, so the card is open again - the fourth place a
            # conversation turn is closed, and the one with no Turn object.
            try:
                card_id = await self.card_answered_by(conversation_id, turn_id)
            except Exception:
                # The turn is closed regardless: left open, every client
                # shows it working until the next restart. Only the card is
                # retried, since once the turn is closed it is no longer an
                # orphan and no later startup would look again.
                log.exception("could not read turn %s; retrying its card", turn_id)
                card_id = ""
                task = asyncio.create_task(
                    self._reopen_card_later(conversation_id, turn_id),
                    name=f"reopen-card-{turn_id}",
                )
                self._retries.add(task)
                task.add_done_callback(self._retries.discard)
            if card_id:
                conv.append(
                    "questions_reopened",
                    json.dumps({"card_id": card_id, "turn_id": turn_id}),
                    turn_id=turn_id,
                )
            conv.append(
                "turn_failed",
                json.dumps(
                    {
                        "turn_id": turn_id,
                        "error": "this turn was interrupted when the server "
                        "restarted - send your message again",
                    }
                ),
                turn_id=turn_id,
            )
            await self.record_turn_end(turn_id, "error")
            await conv.flush(self._store, touch=False)
            closed.append(turn_id)
        return closed

    async def _reopen_card_later(self, conversation_id: str, turn_id: str) -> None:
        """Keep trying to hand back the card an orphaned turn was answering."""
        for _ in range(CARD_RETRY_ATTEMPTS):
            await asyncio.sleep(CARD_RETRY_SECONDS)
            try:
                card_id = await self.card_answered_by(conversation_id, turn_id)
            except Exception:
                log.exception("still cannot read turn %s", turn_id)
                continue
            if card_id:
                conv = await self.get_or_load(conversation_id)
                conv.append(
                    "questions_reopened",
                    json.dumps({"card_id": card_id, "turn_id": turn_id}),
                    turn_id=turn_id,
                )
                await self.flush_one(conversation_id)
            return
        log.error("gave up reopening the card turn %s was answering", turn_id)

    async def card_answered_by(self, conversation_id: str, turn_id: str) -> str:
        """The question card whose answers this turn's message carried, or "".

        Raises if the store cannot be read: "no card" and "could not tell"
        lead to different things, and the caller decides which.
        """
        conv = await self.get_or_load(conversation_id)
        # The tail first: it is all there is without a store.
        found = _card_ref(
            {"kind": e.kind, "data": e.data}
            for e in conv.events
            if e.turn_id == turn_id
        )
        # "Not in the tail" is an answer only when the tail is the whole
        # conversation. It keeps the last EVENT_BUFFER_MAX events, so it can
        # hold a message injected into this turn and not the first one,
        # which is the one that names the card.
        if found or self._store is None or conv.earliest_buffered_seq == 0:
            return found
        await conv.flush(self._store, touch=False)
        return _card_ref(await self._store.read_turn_events(conversation_id, turn_id))

    async def close_orphaned_queued(self) -> list[str]:
        """Append `queue_dropped` to every message still queued at a restart.

        Startup only, like `close_orphaned_turns`. The queue (app/outbox.py)
        is in memory on purpose - images and attachments are never persisted
        until a turn stages them - so a message queued before a restart can
        no longer be sent. Saying so leaves its text on screen to resend; not
        saying so leaves a "Queued" bubble that waits forever.
        """
        if self._store is None:
            return []
        try:
            orphans = await self._store.unfinished_queued_messages()
        except Exception:
            log.exception("could not look for messages queued before a restart")
            return []
        dropped = []
        for conversation_id, queue_id in orphans:
            conv = await self.get_or_load(conversation_id)
            conv.append(
                "queue_dropped",
                json.dumps(
                    {
                        "queue_id": queue_id,
                        "reason": "the server restarted before it was sent",
                    }
                ),
            )
            await conv.flush(self._store, touch=False)
            dropped.append(queue_id)
        return dropped

    async def delete_empty(self) -> int:
        """Delete conversations that were opened and never used.

        Rows from when "New chat" saved one on the click. Startup only: a row
        is written just before its first event, so mid-run a conversation in
        use can look empty for a moment.
        """
        if self._store is None:
            return 0
        try:
            return await self._store.delete_empty_conversations()
        except Exception:
            log.exception("could not delete empty conversations")
            return 0

    async def needs_title(self, conversation_id: str) -> bool:
        """Whether this conversation has no title yet - the gate agent.py
        checks before spending a model call on generating one. False (not
        True) if the store is unreachable or the row is missing, since a
        turn that cannot even confirm a title is needed should not guess."""
        if self._store is None:
            return False
        try:
            row = await self._store.get_conversation(conversation_id)
        except Exception:
            log.exception(
                "could not check whether conversation %s needs a title",
                conversation_id,
            )
            return False
        return bool(row) and not row.get("title")

    async def set_title_if_unset(self, conversation_id: str, title: str) -> bool:
        if self._store is None:
            return False
        try:
            return await self._store.set_conversation_title_if_unset(
                conversation_id, title
            )
        except Exception:
            log.exception("could not set title for conversation %s", conversation_id)
            return False

    async def ensure_row(
        self, conversation_id: str, created_by: str, title: str
    ) -> None:
        """Write a conversation's row before the first event in it, for one the
        app opens itself. A no-op if it exists. Raises if the store does."""
        if self._store is not None:
            await self._store.create_conversation(conversation_id, created_by, title)

    async def mark_news(self, conversation_id: str) -> None:
        if self._store is None:
            return
        try:
            await self._store.set_conversation_news(conversation_id)
        except Exception:
            log.exception("could not mark news in conversation %s", conversation_id)

    async def record_session(self, conversation_id: str, session_id: str) -> None:
        """Remember the SDK session to `resume=` next time - see run_turn."""
        if self._store is None:
            return
        try:
            await self._store.set_conversation_session(conversation_id, session_id)
        except Exception:
            log.exception(
                "could not record session %s for conversation %s",
                session_id,
                conversation_id,
            )

    def start_flusher(self) -> None:
        if self._flusher_task is not None:
            return
        self._flusher_task = asyncio.create_task(
            self._flush_loop(), name="conversation-flusher"
        )

    async def stop_flusher(self) -> None:
        if self._flusher_task is None:
            return
        self._flusher_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._flusher_task
        self._flusher_task = None
        # A final flush so nothing appended just before shutdown is lost.
        await self.flush_all()

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL_SECONDS)
            try:
                await self.flush_all()
            except Exception:
                log.exception("conversation flush loop failed; will retry")


conversations = ConversationRegistry()
