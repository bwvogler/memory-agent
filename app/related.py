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
   `conversations.unseen_edits`.
3. **A ranking, not a listing, and it says so** - ADR 0020's rule for the
   search tool, for the same reason. At most `RELATED_MAX_PAGES` pages, two
   to a folder so one busy directory cannot crowd out the rest.
4. **`None` means "do what you did before".** No search state, a timeout, a
   store that cannot say what was offered, an exception: no note, and the
   turn runs exactly as it did before this existed. Nothing here may delay a
   turn by more than `TIMEOUT_SECONDS` or stop one.

What is offered is decided by `select`, which is pure. The fused score cannot
gate anything - it is built from ranks, so the best hit for "thanks, go
ahead" scores the same as the best hit for a real question. So the rule is
agreement: a chunk both halves of the search put in their own top
`AGREE_WITHIN`. With no embedding key there is one half, and the bar is
higher instead (`needed`). A chunk only the dense half found is offered only
under `RELATED_MAX_DISTANCE`, which ships unset: no cosine distance has been
fitted for this model on this wiki, and each `related` event records the
distances it saw so that one can be.

Every message that produced candidates appends a `related` event, including
one that offered nothing - the candidates passed over are the evidence for
changing the rule. Nothing draws it yet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from . import interact, kb, search
from .config import config
from .conversations import conversations

if TYPE_CHECKING:
    from collections.abc import Iterable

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
PER_DIRECTORY = 2
MAX_GUIDES = 3
# Candidates passed over that the event keeps, for fitting the rule.
PASSED_OVER_KEPT = 5
HEADING_CHARS = 120
# The whole of it: embedding call, candidates, what was offered before, guides.
TIMEOUT_SECONDS = 2.0

GUIDE_NAME = "GUIDE.md"
# A display spec, not something to read before answering.
_NEVER_OFFERED_NAMES = frozenset({"VIEW.md"})
# Skills are already listed in the system prompt, by name and path.
_NEVER_OFFERED_ROOTS = frozenset({"skills", "retired-skills"})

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
    """How many distinct words of the message a chunk must hold to be
    offered on wording alone: half of them, at least two, at most four."""
    return min(terms, max(2, min(4, math.ceil(terms / 2))))


def _offerable(path: str) -> bool:
    parts = PurePosixPath(path).parts
    # A file at the workspace root is AGENT_GUIDE.md, the memory file, the
    # backlog or the evolution log: in the prompt already, or not a page.
    return (
        len(parts) > 1
        and parts[0] not in _NEVER_OFFERED_ROOTS
        and parts[-1] not in _NEVER_OFFERED_NAMES
        and not any(part.startswith(".") for part in parts)
    )


def _why(c: Candidate, *, dense: bool, max_distance: float | None) -> str | None:
    """Why this chunk is offered, or None. The whole rule; see the docstring."""
    worded = c.lexical_rank is not None and c.lexical_rank <= AGREE_WITHIN
    if not dense:
        return "wording" if worded and c.matched >= needed(c.terms) else None
    near = c.dense_rank is not None and c.dense_rank <= AGREE_WITHIN
    if worded and near:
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


def offered_before(events: Iterable[tuple[str, str]]) -> frozenset[str]:
    """Every path earlier `related` events in a conversation offered."""
    seen: set[str] = set()
    for kind, data in events:
        if kind != EVENT:
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if not isinstance(payload, dict):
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


def render_note(pages: Iterable[Page], guides: Iterable[str]) -> str:
    """The model-only text. Absolute paths, since no tool call precedes it."""
    pages, guides = list(pages), list(guides)
    if not pages and not guides:
        return ""
    root = kb.workspace_root()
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
        "offered twice in a conversation: `mcp__wiki__search`, Glob and Grep "
        "find what it left out."
    )
    return "\n".join(lines)


def _figures(c: Candidate) -> dict[str, Any]:
    return {
        "dense": c.dense_rank,
        "lexical": c.lexical_rank,
        "distance": None if c.distance is None else round(c.distance, 4),
        "matched": c.matched,
    }


def event_payload(turn_id: str, offer: Offer, guides: list[str], terms: int) -> str:
    """The `related` event: what was offered, and what the rule passed over."""
    return interact.json_event(
        turn_id=turn_id,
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


async def _note_for(turn: Turn, text: str, open_path: str) -> str:
    conversation_id = turn.conversation_id
    if conversation_id is None:
        return ""
    candidates = await search.candidates(text[:QUERY_CHARS])
    if not candidates:
        return ""
    seen = offered_before(
        await conversations.events_of_kinds(conversation_id, (EVENT,), mentioning="")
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
        return ""
    # No await from here to the return: a timeout must not land between the
    # event that says a path was offered and the note that offers it.
    turn.append(EVENT, event_payload(turn.id, offer, guides, candidates[0].terms))
    return render_note(offer.pages, guides)


async def note_for(
    turn: Turn, text: str, viewer_context: dict[str, str] | None = None
) -> str:
    """The note to put in front of one message, or "".

    Never raises and never waits long: see rule 4 in the module docstring. A
    turn that is stopped while this runs is still stopped - cancellation is
    the one thing let through.
    """
    if config.related_max_pages <= 0 or not worth_asking(text):
        return ""
    open_path = str((viewer_context or {}).get("path") or "")
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            return await _note_for(turn, text, open_path)
    except TimeoutError:
        log.warning("related pages timed out; the message goes without them")
    except Exception:
        log.exception("could not look up related pages")
    return ""
