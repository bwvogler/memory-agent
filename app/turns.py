"""In-memory turn registry with replayable event buffers.

Why turns are detached from the HTTP request:

An agent turn can take minutes. If one HTTP request spans the whole turn, then
a dropped connection, a closed laptop, an expiring Cloudflare Access session,
or a proxy hiccup all destroy work that was nearly finished. So:

    POST /turns              -> 202 + {turn_id}, agent runs detached
    GET  /turns/{id}/events  -> SSE, replays from Last-Event-ID
    GET  /turns/{id}         -> plain polling fallback

Because turn state lives server-side, a reconnect costs nothing: the client
replays from where it left off.

This implementation is deliberately in-process, which means turns are lost if
the container restarts mid-turn. That is an accepted tradeoff for a
single-container deployment - see the "Scaling past one container" section of
docs/architecture.md for what to change first (move this registry into Redis or
Postgres and pin sessions by consistent hash).
"""

from __future__ import annotations

import asyncio
import enum
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .conversations import conversations

if TYPE_CHECKING:
    from collections.abc import Coroutine

# The event loop keeps only a WEAK reference to a running task. A turn detached
# with a bare asyncio.create_task() and no other reference can therefore be
# garbage-collected mid-flight: the turn stops, no exception surfaces, and the
# SSE stream simply never reaches a terminal event. That is precisely the silent
# failure this codebase keeps having to design against, so every detached task
# goes through spawn() and is held until it finishes.
_background: set[asyncio.Task] = set()


def spawn(coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task:
    """Run a coroutine detached from its caller, keeping it alive until done."""
    task = asyncio.create_task(coro, name=name)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


# Woken whenever a turn finishes or a message is queued, so main._drain_outbox
# starts the next queued message the moment the instance frees rather than on
# a poll. Module-level rather than on the Registry because Turn.finish is what
# frees the instance, and a Turn does not know which registry holds it.
_instance_waiters: list[asyncio.Event] = []


def notify_instance_change() -> None:
    """Wake everything waiting in `wait_for_instance_change`."""
    for waiter in _instance_waiters:
        waiter.set()
    _instance_waiters.clear()


# ASYNC109: the timeout is the feature - it is the dispatcher's backstop poll.
async def wait_for_instance_change(timeout: float) -> None:  # noqa: ASYNC109
    """Block until a turn finishes, a message is queued, or `timeout`."""
    waiter = asyncio.Event()
    _instance_waiters.append(waiter)
    try:
        await asyncio.wait_for(waiter.wait(), timeout=timeout)
    except TimeoutError:
        pass
    finally:
        if waiter in _instance_waiters:
            _instance_waiters.remove(waiter)


class TurnState(enum.StrEnum):
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"


BUSY = (
    "a turn is already running, and only one runs at a time because savepoints "
    "cover the whole workspace. Try again in a moment."
)


class TurnInProgressError(RuntimeError):
    """Raised by Registry.begin when a turn is already in flight.

    This is a correctness constraint wearing the costume of a throttle.
    `kb.create_savepoint` is a `git add -A` and a commit over the single shared
    workspace at $KB_MOUNT/memory: the savepoint NAME is per turn, the content
    is global. So two turns at once do not merely compete for CPU - one turn's
    half-written files are swept into the other's savepoint, and reverting
    either rolls back both. Revert is what makes writing to the wiki reviewable
    (ADR 0003) and bounded self-modification defensible (ADR 0008); overlapping
    turns leave the button in place and quietly hollow it out.

    Refusing is the interim answer, not the final one. Scoping savepoints per
    user would let concurrent turns actually run - see img-lsp and ADR 0009,
    which names this as the ceiling that has to go before a second machine
    could ever help.
    """

    def __init__(self, running: Turn) -> None:
        self.running = running
        super().__init__(BUSY)


@dataclass
class Event:
    seq: int
    kind: str
    data: str


@dataclass
class Turn:
    id: str
    user_email: str
    # Wall clock, for `kb.edits_since`: a hand edit saved after this is one a
    # revert of this turn rolls back. Just before the savepoint, so the window
    # errs towards naming an edit the savepoint already holds, never towards
    # missing one it does not.
    started_at: float = field(default_factory=time.time)
    # Set only for a turn started from the browser (app/main.py). When set,
    # this turn's events live on the shared app/conversations.Conversation
    # instead of the local `events` list below, so a reload and a second
    # household member both see them. Reflection and /mcp turns leave this
    # None and keep using `events` exactly as before - see the module
    # docstring in app/conversations.py for why that split is deliberate.
    conversation_id: str | None = None
    # Who to attribute this turn's `user_message` event to. None for
    # reflection/mcp turns, which are not a person speaking in a household
    # conversation. See docs/decisions/0017.
    actor_email: str | None = None
    # Everyone whose message was injected into this turn after it started.
    # `interact._locate` reads it: once a second person has spoken, "whose
    # location did the agent just ask for" has no safe automatic answer.
    injected_by: set[str] = field(default_factory=set, repr=False)
    # uuids of injected messages the CLI has not started reading yet, oldest
    # first. agent._mark_read empties it as the CLI reports taking each one in,
    # appending `user_message_read` so the client can place the message where
    # the agent actually saw it rather than where it arrived.
    awaiting_read: list[str] = field(default_factory=list, repr=False)
    # Related-pages lookups for injected messages the CLI has not read yet,
    # by message uuid. Their `related` events are appended with the read
    # marker (`related.record_read`), not at the send: see `related.hold`.
    related_unread: dict[str, Any] = field(default_factory=dict, repr=False)
    session_id: str | None = None
    savepoint: str | None = None
    state: TurnState = TurnState.RUNNING
    error: str | None = None
    events: list[Event] = field(default_factory=list)
    # Held so POST /api/turns/{id}/stop can cancel it. None until spawn() sets
    # it. A reflection holds one too, but only so a message can pause it
    # (agent.preempt_reflection); the stop route refuses reflections.
    task: asyncio.Task | None = field(default=None, repr=False)
    # Messages sent while this turn is already running, for the same
    # conversation - injected rather than starting a second turn. None for a
    # turn that does not support injection (conversation_id is None).
    inbox: asyncio.Queue | None = field(default=None, repr=False)
    # Set once _run_turn has queued the None that closes the input stream.
    # The turn is still RUNNING for a few seconds after (the CLI exits, the
    # reindex is spawned), and a message injected in that window would be shown
    # in the conversation and never answered - app/main.py refuses it instead.
    inbox_closed: bool = False
    # Counted so agent._after_result can tell "the last result answered every
    # prompt" from "a prompt the CLI already took is still owed a run".
    prompts_sent: int = 0
    results_seen: int = 0
    sdk_messages: int = 0

    # Whether a human is watching this turn and can answer it. True for a turn
    # started from the browser, False for one started by a machine caller over
    # /mcp - which decides whether the agent gets a permission callback at all,
    # since a prompt nobody can answer only wastes the timeout. Interactivity is
    # a property of the CALLER, not of the deployment.
    interactive: bool = True

    # Plan mode (app/plans.py): this turn may read but not write. Set when
    # its message was sent in plan mode, and by `plans.propose` the moment a
    # plan is shown - `guards.plan_guard_for` is the reader. It is never
    # cleared: an approval starts a turn of its own.
    plan_mode: bool = False
    # The question card this turn carries the answers to, if any. If the
    # turn does not finish, the card is handed back (app/questions.py).
    card_ref: str = ""
    # The schedule run this turn is, if it is one (app/schedule.py): nobody
    # typed it, nobody is present, and nobody's message may join it.
    scheduled: str = ""
    # Set for the stretch of wiki writes a chat held in another Claude app
    # makes over /mcp/chat (app/outside_writes.py): that chat's id here. Not
    # `conversation_id`, which would have a message sent to that chat joined
    # to this turn and this turn's events streamed into it one by one; a
    # logged chat is written a whole turn at a time (docs/decisions/0034).
    outside: str = ""
    # Some run of this turn ended on an error result or short of
    # "completed". Sticky: a turn with an injected message has several runs,
    # and a clean last one says nothing about the first. Such a turn still
    # ends DONE.
    run_failed: bool = False

    # Signal capture (app/signals.py). The prompt is kept because the revert
    # handler needs it long after run_turn has returned, and skills because
    # attributing a revert to anything requires knowing what the turn read.
    prompt: str = ""
    skills: set[str] = field(default_factory=set)
    terminal_reason: str | None = None
    permission_denials: list[str] = field(default_factory=list)
    # What the turn cost, built from each ResultMessage by signals.add_usage.
    # Empty for a turn that ended before a result arrived, which is recorded
    # as "no figure" rather than as zero.
    usage: dict[str, Any] = field(default_factory=dict)
    # Tools the HUMAN refused, as opposed to ones a guard or the permission
    # system refused. Same reason guard_denials exists below: signals files a P1
    # "check allowed_tools" bead for an unexplained denial, and a person
    # clicking Deny is not a deployment defect.
    human_denials: list[str] = field(default_factory=list)
    # Where each denied call was aimed, keyed by tool name - a list because a
    # bead is filed once per tool name even if it was denied on several
    # distinct targets in one turn. A dict rather than folding this into
    # human_denials/permission_denials themselves: those are compared as SETS
    # OF NAMES to compute signals.py's `unexpected`, and giving their elements
    # a richer shape would silently break that arithmetic.
    denial_details: dict[str, list[str]] = field(default_factory=dict)

    # Observability captured from hooks rather than from the message stream:
    # which subagents ran, and which tool calls failed. Both are things the UI
    # showed no trace of before.
    subagents: list[dict] = field(default_factory=list)
    tool_failures: list[str] = field(default_factory=list)
    # Where each failed call went wrong, keyed by tool name - mirrors
    # denial_details, and for the same reason: a bead needs to say *what*
    # happened, not just which tool.
    tool_failure_details: dict[str, list[str]] = field(default_factory=dict)

    # Self-evolution (app/evolve.py). `evolved` holds the bounded skill edits
    # this turn was allowed to make - empty for every ordinary turn, and the
    # thing a later Revert consults to mark a proposal rejected.
    reflection: bool = False
    evolved: list = field(default_factory=list)
    # A reflection started to look at a turn that went well, rather than by
    # a signal or a person (agent.review_turn).
    review: bool = False
    # How many tool calls the turn's own model made; a subagent's are left
    # out. Read by signals.worth_reviewing: a long turn is where a procedure
    # was worked out.
    tool_calls: int = 0
    # The reasoning effort the CLI says the turn's own model ran at ("medium",
    # "high", ...), as its hooks report it: the level applied, after any
    # downgrade for the model or a raise. None until a hook says.
    effort: str | None = None
    # This turn's message is a decision on a plan or a question card's
    # answers (set in main._launch). Its text is one line that says nothing
    # of the work it starts, so the effort question is not asked about it.
    decides: bool = False
    # The question put to Jev about this turn's effort (agent._effort_for):
    # the task asking it, which in shadow outlives the turn's start, and the
    # logged decision's id, which the turn's ending settles.
    effort_ask: asyncio.Task | None = field(default=None, repr=False)
    effort_decision: str | None = None
    # The one skill this reflection has changed. The evolution guard sets it
    # at the first accepted write and refuses a write to any other skill.
    evolving_skill: str | None = None
    # Whether this reflection's changes have a conversation to be shown in.
    # Set by agent.run_reflection; without one it keeps the narrow remit
    # (evolve.wide_remit).
    wide_remit: bool = False
    # (skill, reason) once this reflection has asked to retire a skill. The
    # move happens when it finishes (evolve.finalise_changes), never sooner.
    retire: tuple[str, str] | None = None
    # Each skill file as it was before this reflection first wrote it (None
    # for one that did not exist), keyed by absolute path. The evolution
    # guard fills it; `evolve.finalise_changes` turns it into change records,
    # which is what lets one self-edit be undone without a workspace revert.
    skill_before: dict[str, str | None] = field(default_factory=dict, repr=False)
    # The last text the guard approved for each of those files, so a pause can
    # tell a write that landed whole from one cut off halfway.
    skill_proposed: dict[str, str] = field(default_factory=dict, repr=False)
    # The change records this reflection saved, announced to the conversation
    # it reports to once it has finished.
    skill_changes: list[dict] = field(default_factory=list, repr=False)
    # Set when the evolution guard filed a `guide-gap` bead on this turn's
    # behalf - a finding that is real but not skill-shaped. The Stop guard
    # reads it so a turn that already reported one is not asked to report it
    # again: the filing happened in a subprocess, not as a tool call, so the
    # transcript alone cannot show it.
    guide_gap_filed: bool = False
    # Set on a reflection turn that a Jev decision let through, so the turn
    # can report back whether it changed anything - see agent._reflection_gate.
    gate_decision: str | None = None
    # A reflection started by a signal from a conversation turn reports back to
    # that conversation: (conversation_id, turn_id of the turn it is about).
    # Deliberately NOT conversation_id - that would make post_message treat
    # the reflection as the conversation's running turn and inject the next
    # message someone sends into it.
    origin: tuple[str, str] | None = None
    # More conversations to report back to, when one reflection carries the
    # signals or flags of several turns (agent.defer_reflection folds them).
    extra_origins: list[tuple[str, str]] = field(default_factory=list)
    # Set when a message arrived while this reflection held the instance and
    # cancelled it to go first - agent.preempt_reflection. Distinguishes a
    # pause, whose work is kept and resumed, from any other cancellation.
    preempted: bool = False
    # Cleared once a reflection has logged its changes: past that point it is
    # finishing, and pausing it would only cut off its consolidation bead and
    # queue a resumed reflection for work that is already done.
    pausable: bool = True
    # Gate decisions of reflections folded into this one while it waited
    # (agent.defer_reflection). Settled with the same result as gate_decision.
    merged_decisions: list[str] = field(default_factory=list)
    # The last label a person put on this turn after it finished - reverted or
    # flagged - so a flag does not overwrite the stronger revert outcome.
    human_label: str | None = None
    # Tools OUR OWN hooks refused, as opposed to ones the permission system
    # refused. Without the distinction a guard doing its job files a P1 bead
    # reporting itself as a deployment defect.
    guard_denials: list[str] = field(default_factory=list)
    # Wiki links this turn's own table changes left pointing at nothing, as
    # "page -> address". The tables Stop hook reads it: see app/tables.py.
    table_links_broken: set[str] = field(default_factory=set, repr=False)

    # Questions and permission requests this turn is blocked on, keyed by
    # request id. `resolved` keeps the answers so a client replaying the event
    # stream from Last-Event-ID can tell an answered question from a live one
    # and does not draw a second form for it.
    pending: dict[str, asyncio.Future] = field(default_factory=dict, repr=False)
    resolved: dict[str, dict] = field(default_factory=dict)

    _waiters: list[asyncio.Event] = field(default_factory=list, repr=False)

    @property
    def kind(self) -> str:
        """Which way this turn started, for the cost ledger.

        A review is a reflection in every other respect (`reflection` is True
        for it too) and its own kind here: its spend is a choice with a cap of
        its own, and the Jev backstop counts `reflection` rows to decide when
        a reflection on failures last ran.
        """
        if self.review:
            return "review"
        if self.reflection:
            return "reflection"
        if self.scheduled:
            return "scheduled"
        if self.outside:
            return "outside"
        return "chat" if self.conversation_id else "mcp"

    def append(self, kind: str, data: str, *, actor: str | None = None) -> Event:
        """Record one event.

        Routed to the shared Conversation when this turn belongs to one -
        that is what makes it visible to a reload and to a second household
        member. `actor` is only meaningful there (it becomes
        `conversation_events.actor`); a reflection/mcp turn's local buffer has
        no such column and ignores it.
        """
        if self.conversation_id is not None:
            conv = conversations.get(self.conversation_id)
            if conv is not None:
                conv_event = conv.append(
                    kind, data, turn_id=self.id, actor=actor or self.actor_email
                )
                return Event(
                    seq=conv_event.seq, kind=conv_event.kind, data=conv_event.data
                )
        event = Event(seq=len(self.events) + 1, kind=kind, data=data)
        self.events.append(event)
        self._wake()
        return event

    def open_request(self, request_id: str) -> asyncio.Future:
        """Register a question or permission request and return its future."""
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        return future

    def resolve(self, request_id: str, answer: dict) -> bool:
        """Answer a pending request. False if it is unknown or already answered.

        Returning a bool rather than raising is what lets the HTTP route reply
        409 for a double submit - two clicks on the same form, or a form
        submitted from a tab that reconnected - instead of turning it into a 500.
        """
        future = self.pending.pop(request_id, None)
        if future is None or future.done():
            return False
        self.resolved[request_id] = answer
        future.set_result(answer)
        return True

    def finish(self, state: TurnState, error: str | None = None) -> None:
        # Cancel before waking: a turn that errored while something was blocked
        # on a human leaves that coroutine awaiting a future nobody will ever
        # resolve, and the browser form waits on a turn that is already gone.
        for future in self.pending.values():
            if not future.done():
                future.cancel()
        self.pending.clear()
        self.state = state
        self.error = error
        self._wake()
        notify_instance_change()

    def _wake(self) -> None:
        for waiter in self._waiters:
            waiter.set()
        self._waiters.clear()

    # ASYNC109 wants the caller to own the timeout via asyncio.timeout. Here
    # the timeout IS the feature - it is the SSE heartbeat interval, and the
    # method returning on it is how a keepalive frame gets sent.
    async def wait_for_change(self, timeout: float) -> None:  # noqa: ASYNC109
        """Block until a new event arrives, the turn ends, or timeout."""
        waiter = asyncio.Event()
        self._waiters.append(waiter)
        try:
            await asyncio.wait_for(waiter.wait(), timeout=timeout)
        except TimeoutError:
            pass
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)

    def since(self, seq: int) -> list[Event]:
        return [e for e in self.events if e.seq > seq]

    @property
    def finished(self) -> bool:
        return self.state in (TurnState.DONE, TurnState.ERROR)

    def summary(self) -> dict:
        return {
            "turn_id": self.id,
            "state": self.state.value,
            "error": self.error,
            "session_id": self.session_id,
            "savepoint": self.savepoint,
            "event_count": len(self.events),
            "skills": sorted(self.skills),
            "reflection": self.reflection,
            "evolved": [c.summary() for c in self.evolved],
            "interactive": self.interactive,
            "subagents": self.subagents,
            "pending": sorted(self.pending),
        }


class Registry:
    """Bounded store of recent turns, oldest evicted first."""

    def __init__(self, max_turns: int = 200) -> None:
        self._turns: dict[str, Turn] = {}
        self._max = max_turns

    def begin(
        self,
        user_email: str,
        session_id: str | None = None,
        *,
        interactive: bool = True,
        conversation_id: str | None = None,
        actor_email: str | None = None,
        turn_id: str | None = None,
    ) -> Turn:
        """Admit one turn, or raise TurnInProgressError. The only way to start one.

        The check and the insert live in one method with no `await` between
        them, which is what makes admission atomic on a single-threaded event
        loop. A caller writing `if any_running(): refuse` and then `create()`
        is atomic only by accident, and stops being so the first time someone
        adds an await between the two lines.

        That accident had already happened four different ways: /mcp held its
        own asyncio.Lock, POST /api/reflect and maybe_reflect each rolled their
        own check, and POST /api/turns - the browser path, which carries very
        nearly all of the traffic - had no check at all. Two tabs was enough.

        Still exactly one turn at a time, instance-wide (docs/decisions/0009):
        this does not change with conversations. What changes is at the
        caller - app/main.py checks whether the turn already running belongs
        to the SAME conversation before calling this, and injects into it
        instead of calling begin() a second time. See docs/decisions/0017.
        """
        in_flight = self.running()
        if in_flight is not None:
            raise TurnInProgressError(in_flight)
        return self._create(
            user_email,
            session_id=session_id,
            interactive=interactive,
            conversation_id=conversation_id,
            actor_email=actor_email,
            turn_id=turn_id,
        )

    def _create(
        self,
        user_email: str,
        session_id: str | None = None,
        *,
        interactive: bool = True,
        conversation_id: str | None = None,
        actor_email: str | None = None,
        turn_id: str | None = None,
    ) -> Turn:
        turn = Turn(
            # Given only by app/outside_writes.py, whose turn takes the id its
            # chat's message was already logged under.
            id=turn_id or uuid.uuid4().hex,
            user_email=user_email,
            session_id=session_id,
            interactive=interactive,
            conversation_id=conversation_id,
            actor_email=actor_email,
            # Only a conversation turn can be steered mid-flight - see
            # agent._input_stream, which is the only reader.
            inbox=asyncio.Queue() if conversation_id is not None else None,
        )
        self._turns[turn.id] = turn
        self._evict()
        return turn

    def get(self, turn_id: str) -> Turn | None:
        return self._turns.get(turn_id)

    def running(self) -> Turn | None:
        """The turn currently in flight, if there is one."""
        return next((t for t in self._turns.values() if not t.finished), None)

    def any_running(self) -> bool:
        """Used by the keepalive loop to stop the host suspending mid-turn."""
        return self.running() is not None

    def _evict(self) -> None:
        if len(self._turns) <= self._max:
            return
        finished = [t for t in self._turns.values() if t.finished]
        for turn in finished[: len(self._turns) - self._max]:
            self._turns.pop(turn.id, None)


registry = Registry()
