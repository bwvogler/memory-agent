"""Pages the wiki already holds about what someone just said, offered unasked.

The agent has `mcp__wiki__search` and is told to use it before it writes. A
person thinking aloud about an idea is not asking it to write, so it does not
search, and it answers without the three pages the wiki already has on the
subject. This module runs that search for it, on the words of each message,
and puts the result in front of the message as a short note: paths and
headings of pages that may bear on it, and the `GUIDE.md` of the folders they
are in. The note costs no model round and does not depend on the agent
remembering an instruction (docs/decisions/0020, last amendment).

Four rules, each of which a simpler version got wrong on paper:

1. **Pointers, never content.** A path and a heading. The prompt already says
   "never answer from a snippet", and a note that carried passages would be
   the least-trusted text in the wiki arriving unasked on every message.
2. **Once per conversation.** The note rides on a message, so it stays in the
   transcript across `resume=`. A path already offered is never offered
   again, and that is derived from this conversation's `related` events
   rather than kept in memory, so a restart loses nothing - the same move as
   `conversations.unseen_edits`. The event is therefore written when the
   message is handed to the model (`record`), not when the pages were found
   (`find`): a turn that is stopped or fails in between never showed anyone
   the note, and must not use the pages up. A message sent into a running
   turn waits longer, for the CLI to report reading it (`hold`).
3. **A ranking, not a listing, and it says so** - ADR 0020's rule for the
   search tool, for the same reason. At most `RELATED_MAX_PAGES` pages, two
   to a folder so one busy directory cannot crowd out the rest.
4. **A failure is no note.** No search state, a timeout, a store that cannot
   say what was offered, an exception: no note, and the model is sent what it
   was sent before this existed. Nothing here may delay a turn by more than
   `TIMEOUT_SECONDS` or stop one. A timeout and an exception still leave an
   event, with no page in it - see the last paragraph.

What is offered is decided by `select`, which is pure. The fused score cannot
gate anything - it is built from ranks, so the best hit for "thanks, go
ahead" scores the same as the best hit for a real question. So the rule is
agreement: a chunk both halves of the search put in their own top
`AGREE_WITHIN`, which also shares `AGREE_WORDS` words with the message. The
second part is not optional: the lexical half is an OR, so its top ten exists
for any message sharing one word with the wiki, and two top tens overlapping
is a rank test too. With no embedding key there is one half and nothing to
agree with, so the bar on words is higher: half the message's (`needed`).
In neither mode is one shared word enough, so a message with one word left
after stop words is offered nothing on wording.

A chunk only the dense half found - a paraphrase - is offered under
`RELATED_MAX_DISTANCE`. That is unset in the code and set in `fly.toml`,
because it is a number about one embedding model: measured with
voyage-4-lite on invented pages, the right page for a paraphrase sat at
0.40-0.58 and the nearest page to chit-chat never under 0.68
(docs/decisions/0020). Each `related` event records the distances it saw, so
it can be fitted on a real wiki.

"Top ten" means the top ten of what can be offered. `NEVER_OFFERED` is given
to the search, which leaves those files out before it ranks anything.

Every message that produced candidates appends a `related` event, including
one that offered nothing - the candidates passed over are the evidence for
changing the rule. So does a lookup that timed out or raised (`status`), so
a slow day is in the durable log and not only in a log line that is gone by
the time anyone asks. Each event says how long the lookup took (`ms`) and
whether a deployment with embeddings on got no dense half (`fallback`).
`summarise` reads them back for `GET /api/related`, with which offered pages
the agent went on to `Read` in the same turn. A message with no candidates
leaves no event, so the summary counts lookups that found something or
failed, not messages. Nothing draws the event yet.

A chat held in another Claude app gets the same note (`find_outside`,
docs/decisions/0034): its plugin's prompt hook sends each message here to be
logged, and the answer to a hook can carry text to the model. Three things
differ. Paths are the ones that server's `wiki_read` takes, not absolute
ones. The event is kept with the held message and logged with the turn
(app/outside.py), so it is written when the hook is answered: nothing tells
this app whether that model was then shown the answer. And nothing reports
what that model read, so `summarise` counts those pages as offered and
leaves them out of every figure about reading (`unwatched`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import statistics
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from . import interact, kb, search
from .config import config
from .conversations import conversations

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from .search import Candidate
    from .turns import Turn

log = logging.getLogger(__name__)

EVENT = "related"

# A message shorter than this is "yes", "thanks" or "do the second one": not
# worth an embedding call, and nothing it matched would be about it.
MIN_WORDS = 4
# Of the message. A pasted document is not a query.
QUERY_CHARS = 2000
# How near the top of EACH half's ranking a chunk must be to count as agreed.
AGREE_WITHIN = 10
# And how many of the message's words it must share for that agreement to
# count. Half the message was tried first and measured against real
# embeddings: it passed over a page both halves ranked first, for a question
# about the ragu that shared three of its seven words. One is never enough.
AGREE_WORDS = 2
PER_DIRECTORY = 2
MAX_GUIDES = 3
# Candidates passed over that the event keeps, for fitting the rule.
PASSED_OVER_KEPT = 5
HEADING_CHARS = 120
# The whole of it: embedding call, candidates, what was offered before, guides.
TIMEOUT_SECONDS = 2.0
# How a lookup ended, on its event. `ok` includes one that offered nothing.
OK, TIMED_OUT, FAILED = "ok", "timeout", "error"
# How many of the latest lookups `GET /api/related` summarises.
SUMMARY_LOOKUPS = 2000

GUIDE_NAME = "GUIDE.md"
# Paths never offered, as ONE regular expression, because it is used twice:
# by Postgres, so these files hold no rank in `search.candidates`, and here,
# so `select` holds the same line whatever it is handed. Keep it to syntax
# both read alike. In order:
# - a file at the workspace root: AGENT_GUIDE.md, the memory file, the
#   backlog, the evolution log - in the prompt already, or not a page;
# - skills, which the system prompt already lists by name and path;
# - VIEW.md, a display spec and not something to read before answering;
# - anything under a dot-directory.
NEVER_OFFERED = r"^[^/]*$|^(skills|retired-skills)/|(^|/)VIEW\.md$|(^|/)\."
_NEVER = re.compile(NEVER_OFFERED)

# Zero-width and bidirectional controls, as app/evolve.py strips them: a
# heading is wiki text, and it is about to sit in a prompt.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")

_EXISTING_SQL = (
    kb.PATHS_CTE
    + """
SELECT path
FROM   paths
WHERE  filetype = 'file' AND path = ANY($1::text[])
"""
)


@dataclass(frozen=True)
class Page:
    """One page offered, and what the search said about it."""

    path: str
    heading: str
    why: str  # "both" | "wording" | "near"
    candidate: Candidate


@dataclass(frozen=True)
class Offer:
    pages: tuple[Page, ...]
    # GUIDE.md files that were themselves hits. Guides for the offered
    # pages' folders are found afterwards, by `_guides_for`.
    guides: tuple[str, ...]
    # (candidate, reason) for what was not offered: "rule" or "cap".
    passed_over: tuple[tuple[Candidate, str], ...]
    dense: bool


def worth_asking(text: str) -> bool:
    """Whether a message is long enough to be about anything."""
    return len(re.findall(r"\w+", text or "")) >= MIN_WORDS


def needed(terms: int) -> int:
    """How many distinct words of the message a chunk must hold when wording
    is the only evidence: half of them, at least two, at most four. A message
    with one word left after stop words therefore cannot be met, on purpose:
    "what do you think about it" keeps `think`, and every page says that."""
    return max(AGREE_WORDS, min(4, math.ceil(terms / 2)))


def _offerable(path: str) -> bool:
    return not _NEVER.search(path)


def _why(c: Candidate, *, dense: bool, max_distance: float | None) -> str | None:
    """Why this chunk is offered, or None. The whole rule; see the docstring."""
    worded = c.lexical_rank is not None and c.lexical_rank <= AGREE_WITHIN
    if not dense:
        return "wording" if worded and c.matched >= needed(c.terms) else None
    near = c.dense_rank is not None and c.dense_rank <= AGREE_WITHIN
    if worded and near and c.matched >= AGREE_WORDS:
        return "both"
    if (
        near
        and max_distance is not None
        and c.distance is not None
        and c.distance <= max_distance
    ):
        return "near"
    return None


def select(
    candidates: Iterable[Candidate],
    *,
    seen: frozenset[str] = frozenset(),
    max_pages: int,
    max_distance: float | None = None,
) -> Offer:
    """Decide what to offer from candidates in best-first order. Pure.

    `seen` is every path this conversation was already offered, plus the page
    the person has open. Those are skipped without a word - they are not
    evidence about the rule.
    """
    ranked = list(candidates)
    dense = any(c.dense_rank is not None for c in ranked)
    # One entry per page: its first chunk that qualifies, else its first.
    chosen: dict[str, tuple[Candidate, str | None]] = {}
    for c in ranked:
        path = c.path.lstrip("/")
        if not _offerable(path):
            continue
        why = _why(c, dense=dense, max_distance=max_distance)
        held = chosen.get(path)
        if held is None or (held[1] is None and why is not None):
            chosen[path] = (c, why)

    pages: list[Page] = []
    guides: list[str] = []
    passed: list[tuple[Candidate, str]] = []
    per_directory: Counter[str] = Counter()
    for path, (c, why) in chosen.items():
        if why is None:
            passed.append((c, "rule"))
            continue
        if path in seen:
            continue
        if PurePosixPath(path).name == GUIDE_NAME:
            if len(guides) < MAX_GUIDES:
                guides.append(path)
            continue
        directory = str(PurePosixPath(path).parent)
        if len(pages) >= max_pages or per_directory[directory] >= PER_DIRECTORY:
            passed.append((c, "cap"))
            continue
        per_directory[directory] += 1
        pages.append(Page(path=path, heading=c.heading, why=why, candidate=c))
    return Offer(tuple(pages), tuple(guides), tuple(passed), dense)


def guide_candidates(path: str) -> list[str]:
    """Where the guide for a page's folder could be, nearest first.

    Never the workspace root: the guide there is AGENT_GUIDE.md, which is in
    the system prompt.
    """
    parents = PurePosixPath(path).parents
    return [str(parent / GUIDE_NAME) for parent in parents if str(parent) != "."]


async def _guides_for(pages: Iterable[Page], skip: frozenset[str]) -> list[str]:
    """The nearest existing GUIDE.md above each offered page, in page order."""
    wanted = {path for page in pages for path in guide_candidates(page.path)}
    if not wanted:
        return []
    rows = await kb.fetch(_EXISTING_SQL, sorted(wanted))
    existing = {str(r["path"]).lstrip("/") for r in rows}
    guides: list[str] = []
    for page in pages:
        nearest = next((g for g in guide_candidates(page.path) if g in existing), None)
        if nearest and nearest not in skip and nearest not in guides:
            guides.append(nearest)
    return guides


# What `offered_before` reads: the offers, and the messages because one a
# schedule sent starts the chat's session afresh.
_SPOKEN = "user_message"
_OFFER_KINDS = (EVENT, _SPOKEN)


def offered_before(events: Iterable[tuple[str, str]]) -> frozenset[str]:
    """Every path a conversation's `related` events have offered, in order.

    Forgotten at a scheduled run's `user_message`: a run starts without
    `resume` and its session becomes the chat's (app/schedule.py), so the
    notes before it are not in the transcript the next reply resumes.
    """
    seen: set[str] = set()
    for kind, data in events:
        if kind not in _OFFER_KINDS:
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if kind == _SPOKEN:
            if payload.get("scheduled"):
                seen.clear()
            continue
        for page in payload.get("pages") or []:
            if isinstance(page, dict) and page.get("path"):
                seen.add(str(page["path"]))
        seen.update(str(g) for g in payload.get("guides") or [] if g)
    return frozenset(seen)


def _clean(text: str, limit: int) -> str:
    """One bounded line of wiki text, safe to put in a prompt."""
    text = " ".join(_INVISIBLE.sub("", text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


# What finds the pages a note left out, by who is reading it.
_OUR_TOOLS = "`mcp__wiki__search`, Glob and Grep"
_OUTSIDE_TOOLS = "`wiki_search`, `wiki_list` and `wiki_grep`"


def render_note(
    pages: Iterable[Page], guides: Iterable[str], *, outside: bool = False
) -> str:
    """The model-only text. Absolute paths, since no tool call precedes it.

    For a chat held in another Claude app (`outside`) the paths are relative
    to the wiki's root, which is what that server's `wiki_read` takes, and
    the closing line names its tools.
    """
    pages, guides = list(pages), list(guides)
    if not pages and not guides:
        return ""
    root = PurePosixPath() if outside else kb.workspace_root()
    lines: list[str] = []
    if pages:
        lines.append(
            "[Related pages] The wiki already holds these. They were found by "
            "searching for the words of the message below; nobody chose them "
            "and you have not read them. Read the ones that bear on it before "
            "you answer or write, and ignore the rest."
        )
        for page in pages:
            heading = _clean(page.heading, HEADING_CHARS)
            path = _clean(str(root / page.path), 400)
            lines.append(f"- {path} · {heading}" if heading else f"- {path}")
        if guides:
            lines.append("How pages in those folders are laid out:")
    else:
        lines.append(
            "[Related pages] These guides say how pages are laid out in "
            "folders the message below may be about. Read one before writing "
            "there; ignore them otherwise."
        )
    lines.extend(f"- {_clean(str(root / guide), 400)}" for guide in guides)
    lines.append(
        "This is a ranking of a few pages, not a listing, and no page is "
        f"offered twice in a conversation: "
        f"{_OUTSIDE_TOOLS if outside else _OUR_TOOLS} find what it left out."
    )
    return "\n".join(lines)


def _figures(c: Candidate) -> dict[str, Any]:
    return {
        "dense": c.dense_rank,
        "lexical": c.lexical_rank,
        "distance": None if c.distance is None else round(c.distance, 4),
        "matched": c.matched,
    }


def event_payload(
    turn_id: str,
    offer: Offer,
    guides: list[str],
    terms: int,
    *,
    ms: int,
    fallback: bool,
    outside: bool = False,
) -> str:
    """The `related` event: what was offered, and what the rule passed over.

    `ms` is how long the lookup took. `fallback` is a lookup with embeddings
    on that got no dense half - the embedding call was slow or refused - so
    `mode` alone need not be read against how the deployment is configured.
    `outside` marks a lookup for a chat held in another Claude app, whose
    reads nobody here sees.
    """
    return interact.json_event(
        turn_id=turn_id,
        **_where(outside),
        status=OK,
        ms=ms,
        fallback=fallback,
        mode="hybrid" if offer.dense else "lexical",
        terms=terms,
        pages=[
            {
                "path": page.path,
                "heading": _clean(page.heading, HEADING_CHARS),
                "why": page.why,
                **_figures(page.candidate),
            }
            for page in offer.pages
        ],
        guides=guides,
        passed_over=[
            {"path": c.path.lstrip("/"), "reason": reason, **_figures(c)}
            for c, reason in offer.passed_over[:PASSED_OVER_KEPT]
        ],
    )


def _where(outside: bool) -> dict[str, bool]:  # noqa: FBT001 - one flag, one key
    """The key an event for a chat held elsewhere carries, and no other does."""
    return {"outside": True} if outside else {}


def failure_payload(
    turn_id: str, status: str, ms: int, *, outside: bool = False
) -> str:
    """The `related` event for a lookup that gave up: no page, so it uses
    none up, and the same keys as any other so nothing reading one trips."""
    return interact.json_event(
        turn_id=turn_id,
        **_where(outside),
        status=status,
        ms=ms,
        pages=[],
        guides=[],
        passed_over=[],
    )


@dataclass(frozen=True)
class Found:
    """One lookup's result: the note for the model, and the event that says
    what it offered. `note` is "" when the rule passed everything over, and
    when the lookup timed out or raised."""

    note: str
    event: str


def _ms_since(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


async def _lookup(
    conversation_id: str,
    turn_id: str,
    text: str,
    *,
    held: Callable[[], Awaitable[Iterable[str]]],
    open_path: str,
    started: float,
    outside: bool = False,
) -> Found | None:
    """One lookup, for a turn of ours or for a chat held elsewhere.

    `held` answers with the `related` events that are in no log yet: notes
    sent and not yet recorded, whose pages a second message must not be
    offered again. Asked after the search and before the log is read: one
    that is recorded during that read leaves there for a log already
    answered, and asked afterwards it would be in neither.
    """
    candidates = await search.candidates(text[:QUERY_CHARS], never=NEVER_OFFERED)
    if not candidates:
        return None
    unlogged = offered_before((EVENT, event) for event in await held())
    seen = unlogged | offered_before(
        await conversations.events_of_kinds(
            conversation_id, _OFFER_KINDS, mentioning=""
        )
    )
    if open_path:
        seen |= {open_path.lstrip("/")}
    offer = select(
        candidates,
        seen=seen,
        max_pages=config.related_max_pages,
        max_distance=config.related_max_distance,
    )
    found = await _guides_for(offer.pages, seen | set(offer.guides))
    guides = [*offer.guides, *found][:MAX_GUIDES]
    if not (offer.pages or guides or offer.passed_over):
        return None
    return Found(
        note=render_note(offer.pages, guides, outside=outside),
        event=event_payload(
            turn_id,
            offer,
            guides,
            candidates[0].terms,
            ms=_ms_since(started),
            fallback=search.status().get("state") == "hybrid" and not offer.dense,
            outside=outside,
        ),
    )


async def _bounded(
    lookup: Awaitable[Found | None], turn_id: str, started: float, *, outside: bool
) -> Found | None:
    """Rule 4: a lookup that is slow or raises is an event and no note."""
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            return await lookup
    except TimeoutError:
        log.warning("related pages timed out; the message goes without them")
        status = TIMED_OUT
    except Exception:
        log.exception("could not look up related pages")
        status = FAILED
    return Found(
        note="",
        event=failure_payload(turn_id, status, _ms_since(started), outside=outside),
    )


async def find(
    turn: Turn, text: str, viewer_context: dict[str, str] | None = None
) -> Found | None:
    """What to put in front of one message, or None. Writes nothing.

    Never raises and never waits long: see rule 4 in the module docstring. A
    turn that is stopped while this runs is still stopped - cancellation is
    the one thing let through. The caller puts `note` in front of the message
    and calls `record` at the moment it hands that message to the model.

    A lookup that timed out or raised comes back as a `Found` with no note,
    so the message is sent as it was and `record` still leaves the event
    that says so. Nothing else would: the log line is gone within days.
    """
    conversation_id = turn.conversation_id
    if (
        conversation_id is None
        or config.related_max_pages <= 0
        or not worth_asking(text)
    ):
        return None
    open_path = str((viewer_context or {}).get("path") or "")
    started = time.monotonic()

    async def unread() -> list[str]:
        # Notes this turn has sent and the agent has not read yet are in no
        # event (`hold`), and a second message sent before the first is read
        # would be offered the same pages.
        return [h.event for h in turn.related_unread.values()]

    return await _bounded(
        _lookup(
            conversation_id,
            turn.id,
            text,
            held=unread,
            open_path=open_path,
            started=started,
        ),
        turn.id,
        started,
        outside=False,
    )


async def find_outside(
    conversation_id: str,
    turn_id: str,
    text: str,
    *,
    held: Callable[[], Awaitable[Iterable[str]]],
) -> Found | None:
    """What to put in front of a message sent in another Claude app, or None.

    `find`'s rules, for a chat whose turn is not one of ours: no `Turn`, no
    page open in a pane, and paths as that server's `wiki_read` takes them.
    `held` is the events of this chat's messages still waiting for their
    reply, which are in no log until the reply is. The caller keeps `event`
    with the message (`outside.keep_related`). Never raises.
    """
    if config.related_max_pages <= 0 or not worth_asking(text):
        return None
    started = time.monotonic()
    return await _bounded(
        _lookup(
            conversation_id,
            turn_id,
            text,
            held=held,
            open_path="",
            started=started,
            outside=True,
        ),
        turn_id,
        started,
        outside=True,
    )


def record(turn: Turn, found: Found | None) -> None:
    """Append the `related` event for a note that is now being sent.

    Separate from `find` because the event is what makes a path "already
    offered" for the rest of the conversation. Appended when the pages were
    found, a turn stopped or failed during setup left the event in the log
    and the note in no transcript, and the person asking again got nothing.
    Synchronous, so nothing can land between this and the send beside it.
    """
    if found is not None:
        turn.append(EVENT, found.event)


def hold(turn: Turn, found: Found | None, message_uuid: str | None) -> None:
    """Record a note sent into a running turn when the agent reads it.

    The CLI holds a message sent mid-turn until its current step ends, and a
    turn stopped first never showed the model the note: recorded at the send,
    its pages were used up for the rest of the conversation. The send is also
    whenever the person typed, which can be the middle of a streamed reply,
    and an event of the turn's own there made the chat index break that reply
    in two mid-word. So the event waits for `agent._mark_read`, which appends
    it beside `user_message_read` (`record_read`). A lookup still held when
    the turn ends is dropped, and the next message may offer its pages.

    A message with no uuid, or one nobody is waiting to see read, has no
    marker to wait for and is recorded now.
    """
    if found is None:
        return
    if message_uuid and message_uuid in turn.awaiting_read:
        turn.related_unread[message_uuid] = found
    else:
        record(turn, found)


def record_read(turn: Turn, message_uuids: list[str]) -> None:
    """Append the held events for messages the CLI has just taken in."""
    for uuid in message_uuids:
        record(turn, turn.related_unread.pop(uuid, None))


# --- reading the events back ---------------------------------------------------


def _spread(values: list[float]) -> dict[str, Any]:
    """How many, and where they sit. Just the count when there are none."""
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "min": round(min(values), 4),
        "median": round(statistics.median(values), 4),
        "max": round(max(values), 4),
    }


def _timing(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    # Nearest rank: with ten lookups the 90th percentile is the ninth.
    p90 = ordered[max(0, math.ceil(len(ordered) * 0.9) - 1)]
    return {
        "n": len(ordered),
        "median": round(statistics.median(ordered)),
        "p90": round(p90),
        "max": round(ordered[-1]),
    }


def as_read(path: str) -> str:
    """How a `Read` of an offered path looks on that call's `tool_use` event.

    The note gives the path under the workspace root and the event keeps
    `describe_tool_input`'s line for it, so the same function makes both
    sides of the comparison rather than a second copy of its trimming.
    """
    return interact.describe_tool_input(
        "Read", {"file_path": str(kb.workspace_root() / path)}
    )


def _reads(tool_events: Iterable[str]) -> frozenset[str]:
    """The `detail` of every Read among a turn's later `tool_use` events."""
    out: set[str] = set()
    for data in tool_events:
        try:
            payload = json.loads(data)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("name") == "Read":
            detail = payload.get("detail")
            if isinstance(detail, str) and detail:
                out.add(detail)
    return frozenset(out)


def _distance(entry: Mapping[str, Any]) -> float | None:
    value = entry.get("distance")
    return float(value) if isinstance(value, (int, float)) else None


def summarise(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """What the `related` events say, for `GET /api/related`. Pure.

    Each row is one event: `data`, the event's JSON; `created_at`; and
    `tools`, the `tool_use` events that came after it in the same turn.

    Three questions, one block each. Is it slow: `ms` is over lookups that
    finished, and `outcomes` counts the ones that did not, which all took
    the whole budget and would only flatten a median. Is the distance
    ceiling right: `offered.by_why.near` are the pages only the ceiling let
    in, with how many were read, and `passed_over.rule.reachable_distance`
    are the ones a higher ceiling would add - in the dense top ten and
    turned down. Is it used: `read` is a `Read` of the offered path later in
    the same turn, which misses a page read in a later turn of the same
    conversation, where the note still is.

    Two limits on what it can say. A message with no candidates left no
    event, so `lookups` is not messages. And an event keeps the first
    `PASSED_OVER_KEPT` candidates it passed over, not all of them.

    A lookup for a chat held in another Claude app is counted everywhere but
    in reading: nothing reports what that model read, so its pages and guides
    are `unwatched`, and a rate of use is `read` over `pages - unwatched`.
    """
    outcomes: Counter[str] = Counter()
    modes: Counter[str] = Counter()
    times: list[float] = []
    fell_back = with_offer = guides = guides_read = guides_unwatched = 0
    by_why: dict[str, dict[str, Any]] = {}
    passed: dict[str, dict[str, Any]] = {}
    stamps: list[Any] = []
    for row in rows:
        try:
            event = json.loads(row.get("data") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        if row.get("created_at") is not None:
            stamps.append(row["created_at"])
        status = str(event.get("status") or OK)
        outcomes[status] += 1
        if status != OK:
            continue
        if isinstance(event.get("ms"), (int, float)):
            times.append(float(event["ms"]))
        if event.get("mode"):
            modes[str(event["mode"])] += 1
        fell_back += bool(event.get("fallback"))
        watched = not event.get("outside")
        read = _reads(row.get("tools") or ()) if watched else frozenset()
        pages = [p for p in event.get("pages") or [] if isinstance(p, dict)]
        offered_guides = [str(g) for g in event.get("guides") or [] if g]
        with_offer += bool(pages or offered_guides)
        guides += len(offered_guides)
        guides_read += sum(as_read(g) in read for g in offered_guides)
        guides_unwatched += 0 if watched else len(offered_guides)
        for page in pages:
            held = by_why.setdefault(
                str(page.get("why") or "unknown"),
                {
                    "pages": 0,
                    "read": 0,
                    "unwatched": 0,
                    "distances": [],
                    "read_distances": [],
                },
            )
            was_read = as_read(str(page.get("path") or "")) in read
            held["pages"] += 1
            held["read"] += was_read
            held["unwatched"] += not watched
            distance = _distance(page)
            if distance is not None:
                held["distances"].append(distance)
                if was_read:
                    held["read_distances"].append(distance)
        for entry in event.get("passed_over") or []:
            if not isinstance(entry, dict):
                continue
            held = passed.setdefault(
                str(entry.get("reason") or "unknown"),
                {"candidates": 0, "distances": [], "reachable": []},
            )
            held["candidates"] += 1
            distance = _distance(entry)
            if distance is not None:
                held["distances"].append(distance)
                rank = entry.get("dense")
                if isinstance(rank, int) and rank <= AGREE_WITHIN:
                    held["reachable"].append(distance)
    return {
        "lookups": sum(outcomes.values()),
        "first": min(stamps).isoformat() if stamps else None,
        "last": max(stamps).isoformat() if stamps else None,
        "outcomes": {key: outcomes.get(key, 0) for key in (OK, TIMED_OUT, FAILED)},
        "modes": dict(sorted(modes.items())),
        "fell_back": fell_back,
        "ms": _timing(times),
        "offered": {
            "lookups": with_offer,
            "pages": sum(h["pages"] for h in by_why.values()),
            "read": sum(h["read"] for h in by_why.values()),
            "unwatched": sum(h["unwatched"] for h in by_why.values()),
            "guides": guides,
            "guides_read": guides_read,
            "guides_unwatched": guides_unwatched,
            "by_why": {
                why: {
                    "pages": h["pages"],
                    "read": h["read"],
                    "unwatched": h["unwatched"],
                    "distance": _spread(h["distances"]),
                    "read_distance": _spread(h["read_distances"]),
                }
                for why, h in sorted(by_why.items())
            },
        },
        "passed_over": {
            reason: {
                "candidates": h["candidates"],
                "distance": _spread(h["distances"]),
                "reachable_distance": _spread(h["reachable"]),
            }
            for reason, h in sorted(passed.items())
        },
    }
