"""Messages accepted while the instance was busy, waiting for their turn.

One turn runs at a time, instance-wide (`turns.Registry.begin`, ADR 0009), and
that does not change here. What changes is the answer a person gets when they
send a message while some OTHER conversation's turn - or a reflection - holds
the instance: it used to be a 409 that bounced the text back into the composer,
and now the message is accepted, shown in its conversation as queued with a
Cancel button, and started by `main._drain_outbox` the moment the instance is
free.

The reason this was once "a refusal, not a queue" was that a queued turn
handed the browser a turn id that streamed nothing until the turn ahead
finished - it looked hung. A conversation is a durable, shared event log now
(ADR 0017), so a queued message is *drawn*: a `queued` event with the reason
it is waiting, then `queue_started`, `queue_cancelled` or `queue_dropped`.

Held in memory, deliberately. Images and attachments arrive as base64 and are
not persisted anywhere until a turn stages them, so a restart cannot honestly
resume a queued message - it is marked dropped instead
(`conversations.close_orphaned_queued`), with its text still on screen, and
`/healthz` reports `busy` while anything is queued so a pipeline deploy waits
for the queue to drain rather than dropping it.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

# A bound on memory as much as on patience: each entry may hold up to
# MAX_UPLOAD_TOTAL_BYTES of decoded attachments until it is dispatched.
MAX_QUEUED = 10


class OutboxFullError(RuntimeError):
    """Raised by `Outbox.add` when MAX_QUEUED messages are already waiting."""


@dataclass
class Pending:
    """One message waiting for the instance."""

    conversation_id: str
    actor_email: str
    user_slug: str
    prompt: str
    images: list[dict] = field(default_factory=list, repr=False)
    # (safe name, bytes) pairs from main._decode_attachments; staged to disk
    # only when the message becomes a turn, since staging needs a turn id.
    decoded: list[tuple[str, bytes]] = field(default_factory=list, repr=False)
    viewer_context: dict[str, str] | None = None
    # Sent in plan mode: the turn this starts is read-only (app/plans.py).
    plan: bool = False
    # Text for the model only, in front of the prompt - a plan decision
    # carries the plan it is about here. Never drawn, and behind the prompt
    # in `turn.prompt` (agent.with_edit_note).
    note: str = ""
    # The plan this message decides, if it is a decision - or the question
    # card it answers (app/questions.py), which travels the same way.
    plan_ref: str = ""
    # The `plan_resolved` payload a decision appends when its turn actually
    # starts - not when it is queued, or a cancelled or dropped decision
    # would leave a plan that says approved and did nothing.
    resolution: str = ""
    # The event kind `resolution` is appended as. A question card's answers
    # close the card with `questions_resolved` instead.
    resolution_kind: str = "plan_resolved"
    # The claimed run this is, if a schedule started it (app/schedule.py). It
    # never waits in the outbox - a due schedule waits in its table - but it is
    # launched like a message, so it travels as one.
    scheduled: dict[str, Any] | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    queued_at: float = field(default_factory=time.time)

    @property
    def injectable(self) -> bool:
        """Whether this can join a running turn. Attachments need a turn id
        of their own to be staged under - the same rule as live injection.
        A plan-mode message or a plan decision needs a turn of its own too:
        plan mode is a property of the whole turn, and an approval's work
        gets its own savepoint."""
        return not (self.decoded or self.plan or self.note)

    def joins(self, running: Any) -> bool:
        """Whether this may be injected into `running`. The one case
        `injectable` is too strict for: a further plan-mode message while a
        plan-mode turn is already at work is more of the same turn."""
        if self.injectable:
            # The other direction of the same rule: an ordinary message does
            # not join a turn that may not write, where it would be silently
            # read-only. It waits for a turn of its own.
            # And never a scheduled run, where nobody can be asked for
            # permission: the reply to it gets a watched turn of its own.
            return not (
                getattr(running, "plan_mode", False)
                or getattr(running, "scheduled", "")
            )
        return bool(
            self.plan
            and not self.decoded
            and not self.note
            and getattr(running, "plan_mode", False)
        )

    def file_names(self) -> list[str]:
        return [name for name, _ in self.decoded]


class Outbox:
    """FIFO of `Pending` messages. Every method is synchronous, so a caller
    checking and then mutating cannot be interleaved on the event loop."""

    def __init__(self, max_items: int = MAX_QUEUED) -> None:
        self._items: list[Pending] = []
        self._max = max_items

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Any:
        return iter(list(self._items))

    def add(self, item: Pending) -> int:
        """Append; return the 1-based position. Raises OutboxFullError."""
        if len(self._items) >= self._max:
            msg = (
                f"{self._max} messages are already waiting for the agent - "
                "wait for some of them to start, or cancel one"
            )
            raise OutboxFullError(msg)
        self._items.append(item)
        return len(self._items)

    def get(self, item_id: str) -> Pending | None:
        return next((i for i in self._items if i.id == item_id), None)

    def cancel(self, item_id: str) -> Pending | None:
        """Remove and return an item, or None if it has already left."""
        item = self.get(item_id)
        if item is not None:
            self._items.remove(item)
        return item

    def pop_front(self) -> Pending | None:
        return self._items.pop(0) if self._items else None

    def push_front(self, item: Pending) -> None:
        """Put back an item whose dispatch lost a race for the instance."""
        self._items.insert(0, item)

    def take_injectable(
        self, conversation_id: str, running: Any = None
    ) -> list[Pending]:
        """Remove and return, in order, the leading run of this conversation's
        queued messages that can join a turn already started for it.

        Stops at the first one that cannot (it has attachments), so a
        message never overtakes an earlier one from the same conversation.
        Other conversations' messages are skipped over, not reordered.
        """
        taken: list[Pending] = []
        for item in list(self._items):
            if item.conversation_id != conversation_id:
                continue
            if not (item.joins(running) if running is not None else item.injectable):
                break
            self._items.remove(item)
            taken.append(item)
        return taken

    def clear(self) -> None:
        self._items.clear()


outbox = Outbox()
