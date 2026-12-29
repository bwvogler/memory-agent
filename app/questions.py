"""A card of questions a person fills in at their own pace.

`mcp__ask__ask_user` asks one thing and holds the turn on a future until it
is answered or times out. That is right for a question the turn cannot go on
without, and wrong for the weekly 1:1's batch of small factual gaps ("who is
Maya?", "which school does the club meet at?"): reading and answering ten of
those takes minutes, a waiting turn holds the whole instance, and a timeout
resolves a half-filled card.

So this is a sibling of the plan card (app/plans.py), built the same way for
the same reason. `question_card` appends a `questions` event and returns at
once; the answers are posted to the conversation and become its next MESSAGE,
carrying the questions as a model-only note, so it works after the proposing
turn ended and after a restart.

Two things differ from a plan, both deliberately:

- **It freezes nothing.** A plan makes the rest of its turn read-only because
  a plan carried out anyway is decoration. A card of questions is not a
  promise about what the turn will do.
- **An older card is not superseded by a newer one.** Approving the older of
  two plans starts the wrong work; answering an older question is still an
  answer.

A question left blank is not answered and not skipped: its page stays open.
`skip` and `never` are things a person chose, and map onto the statuses in
`wiki/questions/GUIDE.md`.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app import kb
from app.conversations import conversations

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.turns import Turn

log = logging.getLogger(__name__)

CARD_KIND = "questions"
RESOLVED_KIND = "questions_resolved"
# The turn carrying a card's answers ended without finishing, so the card is
# open again - see `reopen`.
REOPENED_KIND = "questions_reopened"
# A question page was removed, so a client showing the folder can redraw it.
REMOVED_KIND = "kb_removed"

ANSWER = "answer"
SKIP = "skip"
NEVER = "never"
STATUSES = (ANSWER, SKIP, NEVER)

# Bounds on what lands in the durable, household-shared log. A card is for
# short factual gaps; anything open-ended belongs in the conversation.
MAX_QUESTIONS = 10
MAX_QUESTION_CHARS = 300
MAX_CONTEXT_CHARS = 300
MAX_OPTIONS = 6
MAX_OPTION_CHARS = 80
MAX_PAGE_CHARS = 300
MAX_TITLE_CHARS = 120
MAX_ANSWER_CHARS = 2000

CARD_ID = re.compile(r"^[0-9a-f]{32}$")

_NO_HUMAN = (
    "There is no human in this session to answer a card of questions - it was "
    "started by a machine caller or runs in the background. Leave the "
    "question pages as they are, for the next 1:1."
)

_SHOWN = (
    "The card is on screen with {count} question{s}. End this turn with one "
    "short sentence saying so - do not repeat the questions and do not ask "
    "them again in chat. Their answers arrive as the next message, which may "
    "be some time from now."
)

_TOO_MANY = (
    "That card has {count} questions and the limit is {limit}, so it was not "
    "shown. Keep the ones the wiki is most lacking and call this again."
)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _line(value: Any) -> str:
    """One line of text from whatever the model sent."""
    return " ".join(str(value or "").split())


def _items(raw: Any) -> list[dict[str, Any]]:
    """The questions worth showing, each with an id the answers refer to."""
    items: list[dict[str, Any]] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        text = _clip(_line(entry.get("question")), MAX_QUESTION_CHARS)
        if not text:
            continue
        options = entry.get("options")
        choices = [
            _clip(_line(o), MAX_OPTION_CHARS)
            for o in (options if isinstance(options, list) else [])
            if _line(o)
        ][:MAX_OPTIONS]
        items.append(
            {
                "id": f"q{len(items) + 1}",
                "question": text,
                "context": _clip(_line(entry.get("context")), MAX_CONTEXT_CHARS),
                "options": choices,
                "page": _clip(_line(entry.get("page")), MAX_PAGE_CHARS),
            }
        )
    return items


def propose(turn: Turn, args: Mapping[str, Any]) -> str:
    """Put a card of questions in the conversation. Never waits, never raises."""
    items = _items(args.get("questions"))
    if not items:
        return "That call carried no questions, so there was nothing to show."
    conv = conversations.get(turn.conversation_id) if turn.conversation_id else None
    if not turn.interactive or conv is None:
        return _NO_HUMAN
    if len(items) > MAX_QUESTIONS:
        return _TOO_MANY.format(count=len(items), limit=MAX_QUESTIONS)

    turn.append(
        CARD_KIND,
        json.dumps(
            {
                "card_id": uuid.uuid4().hex,
                "title": _clip(_line(args.get("title")), MAX_TITLE_CHARS),
                "questions": items,
                "turn_id": turn.id,
            }
        ),
    )
    return _SHOWN.format(count=len(items), s="" if len(items) == 1 else "s")


def parse_answers(body: Mapping[str, Any], card: Mapping[str, Any]) -> list[dict]:
    """Validate what a browser posted against the card it answers.

    Pure; raises ValueError on nonsense. Returns one entry per question the
    person did something about, in the card's order - a question left blank
    is simply absent.
    """
    raw = body.get("answers")
    if not isinstance(raw, list):
        msg = "answers must be a list"
        raise ValueError(msg)  # noqa: TRY004 - one error type for the route
    known = {q["id"]: q for q in card.get("questions") or []}
    given: dict[str, dict] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        qid = str(entry.get("id") or "")
        if qid not in known:
            msg = "that answer is for a question this card does not have"
            raise ValueError(msg)
        status = str(entry.get("status") or ANSWER)
        if status not in STATUSES:
            msg = "status must be 'answer', 'skip' or 'never'"
            raise ValueError(msg)
        text = str(entry.get("text") or "").strip()
        if len(text) > MAX_ANSWER_CHARS:
            msg = f"an answer is limited to {MAX_ANSWER_CHARS} characters"
            raise ValueError(msg)
        if status == ANSWER and not text:
            continue
        given[qid] = {"id": qid, "status": status, "text": text}
    if not given:
        msg = "answer, skip or decline at least one question"
        raise ValueError(msg)
    return [given[qid] for qid in known if qid in given]


def find(
    events: Iterable[tuple[str, str]], card_id: str
) -> tuple[dict | None, dict | None]:
    """(the card, how it was resolved) from a conversation's events. Pure."""
    card: dict | None = None
    resolution: dict | None = None
    for kind, data in events:
        if kind not in (CARD_KIND, RESOLVED_KIND, REOPENED_KIND):
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if not isinstance(payload, dict) or payload.get("card_id") != card_id:
            continue
        if kind == CARD_KIND:
            card = payload
        elif kind == RESOLVED_KIND:
            resolution = payload
        else:
            resolution = None
    return card, resolution


async def state(conversation_id: str, card_id: str) -> tuple[dict | None, dict | None]:
    """`find`, over the durable log - so it works after a restart."""
    events = await conversations.events_of_kinds(
        conversation_id,
        (CARD_KIND, RESOLVED_KIND, REOPENED_KIND),
        mentioning=card_id,
    )
    return find(events, card_id)


# A turn can end DONE without having finished: stopped by a person, out of
# model turns partway through ten answers, timed out, paused, or ended on an
# error result. Each leaves question pages open, so the card is handed back
# unless the turn ended one of these ways - an allowlist, because the CLI's
# list of other endings is not ours to keep up with. A card sent again after
# some answers landed is harmless: those pages are gone, and the agent is
# told to check before writing.
_FINISHED = frozenset({None, "completed"})


def finished(turn: Turn) -> bool:
    """Whether a turn that has ended got to the end of its work."""
    return (
        turn.state.value == "done"
        and turn.terminal_reason in _FINISHED
        and not turn.run_failed
    )


def reopen(turn: Turn) -> None:
    """Hand a card back if the turn carrying its answers did not finish.

    A card closes when its message *starts*, which is right for a queue
    (app/plans.py) and wrong for what follows: a turn that fails in setup,
    times out or is stopped has usually written nothing down, and a card
    that still said "answered" would refuse the resend. Called from every
    place a conversation turn is closed, beside `turn_done`/`turn_failed`.
    Synchronous and never raises.
    """
    if not turn.card_ref or not turn.conversation_id:
        return
    if finished(turn):
        return
    card_id, turn.card_ref = turn.card_ref, ""
    conv = conversations.get(turn.conversation_id)
    if conv is not None:
        conv.decided_plans.discard(card_id)
    turn.append(REOPENED_KIND, json.dumps({"card_id": card_id, "turn_id": turn.id}))


# --- closing an answered question --------------------------------------------
#
# An answered question's page is deleted (wiki/questions/GUIDE.md), and the
# agent has no way to delete a file: it has no pre-approved shell, so
# an `rm` is a permission card at best and a denial when nobody is looking -
# after which the page stays `open` and the same thing is asked next week.
# This is that one deletion and nothing wider: a markdown page directly inside
# wiki/questions/, never the folder's GUIDE.md or VIEW.md. It is inside the
# turn's savepoint, so Revert brings the page back.

QUESTIONS_DIR = "wiki/questions"
_KEPT = {"GUIDE.md", "VIEW.md"}

_KEEP_STATUS = re.compile(r"^status:\s*[\"']?(skipped|never)\b", re.MULTILINE)
_SKIPPED_ON = re.compile(r"^skipped:\s*[\"']?(\d{4}-\d{2}-\d{2})", re.MULTILINE)
# A skipped question may be asked again after a month (the folder's GUIDE),
# and one that was then answered has to be removable. Before that it cannot
# have been asked again, so it is a record.
SKIP_REST_DAYS = 28


def _record_kept(frontmatter: str) -> str:
    """Why this page is a record to keep, or "" if it may be removed."""
    kept = _KEEP_STATUS.search(frontmatter)
    if not kept:
        return ""
    if kept.group(1) == "never":
        return "is marked never, which only a person lifts"
    on = _SKIPPED_ON.search(frontmatter)
    try:
        day = date.fromisoformat(on.group(1)) if on else None
    except ValueError:
        day = None
    if day is not None and (datetime.now(UTC).date() - day).days >= SKIP_REST_DAYS:
        return ""
    return (
        "was skipped less than a month ago (or carries no `skipped` date) and "
        "reads as a record to keep. If the person has since answered it, "
        "rewrite the page with `status: open` and call this again"
    )


_CLOSE_REFUSED = (
    "Not removed: {why}. This tool removes one answered question page, a "
    ".md file directly inside wiki/questions/, and nothing else."
)


async def reopen_after_revert(conversation_id: str, turn_id: str) -> str:
    """Hand back the card a reverted turn answered. Returns its id, or "".

    A revert puts the question pages back as `open` and takes the answers
    away, so a card still reading "answered" would refuse the corrected
    ones. Only if that turn is the *latest* to answer the card and the card
    is still closed: a card answered again since by a turn that stands is
    left alone. Never raises - the revert has already happened.
    """
    try:
        card_id = await conversations.card_answered_by(conversation_id, turn_id)
        if not card_id:
            return ""
        events = await conversations.events_of_kinds(
            conversation_id,
            ("user_message", RESOLVED_KIND, REOPENED_KIND),
            mentioning=card_id,
        )
        answered_by = ""
        for kind, data in events:
            payload = json.loads(data) if kind == "user_message" else {}
            if payload.get("card_ref") == card_id:
                answered_by = str(payload.get("turn_id") or "")
        if answered_by != turn_id or find(events, card_id)[1] is None:
            return ""
        conv = await conversations.get_or_load(conversation_id)
        conv.decided_plans.discard(card_id)
        conv.append(
            REOPENED_KIND,
            json.dumps({"card_id": card_id, "turn_id": turn_id, "reverted": True}),
        )
        await conversations.flush_one(conversation_id)
    except Exception:
        log.exception("could not reopen the card turn %s answered", turn_id)
        return ""
    return card_id


def close(turn: Turn, args: Mapping[str, Any]) -> tuple[str, str]:
    """Delete one question page: (what to tell the agent, the path removed).

    The path is workspace-relative and empty when nothing was removed. Never
    raises.
    """
    if turn.plan_mode or turn.reflection:
        return _CLOSE_REFUSED.format(why="this turn may not change the wiki"), ""
    if not turn.savepoint:
        # Pre-approved because Revert brings the page back. A turn whose
        # savepoint failed has no Revert, so it deletes nothing.
        why = "this turn has no savepoint, so a removal could not be undone"
        return _CLOSE_REFUSED.format(why=why) + " Leave the page and say so.", ""
    raw = str(args.get("page") or "").strip()
    root = kb.workspace_root().resolve()
    folder = root / QUESTIONS_DIR
    # Absolute, as the agent's file tools take it, or relative to the
    # workspace, as a card's `page` usually is. Resolved before it is
    # trusted, the same posture as kb.resolve_kb_path.
    candidate = (Path(raw) if raw.startswith("/") else root / raw).resolve()
    if not raw or candidate.parent != folder.resolve():
        why = "that path is not a page in wiki/questions/"
        return _CLOSE_REFUSED.format(why=why), ""
    if candidate.suffix != ".md" or candidate.name in _KEPT:
        return _CLOSE_REFUSED.format(why=f"{candidate.name} is not a question page"), ""
    try:
        head = candidate.read_text(encoding="utf-8", errors="replace")[:2000]
        # A skipped or declined question is a record the household left, and
        # `never` is lifted only by a person. Only its status may change.
        kept = _record_kept(head.split("\n---", 1)[0])
        if kept:
            why = f"{candidate.name} {kept}; only an answered question is removed"
            return _CLOSE_REFUSED.format(why=why), ""
        candidate.unlink()
    except FileNotFoundError:
        return f"{candidate.name} is already gone.", ""
    except OSError as exc:
        return _CLOSE_REFUSED.format(why=f"the store refused ({exc})"), ""
    removed = f"{QUESTIONS_DIR}/{candidate.name}"
    return f"Removed {removed}.", removed


_SHOWN_AS = {SKIP: "(skip for now)", NEVER: "(please do not ask about this)"}
_MEANS = {
    ANSWER: "answered",
    SKIP: "skipped - set the page's status to skipped and `skipped` to today",
    NEVER: "declined - set the page's status to never, and do not raise it again",
}
# A skip or a refusal is only remembered as a page. With none, write one.
_NO_PAGE = {
    ANSWER: "no question page",
    SKIP: "no page yet - write one in wiki/questions/ to hold this status",
    NEVER: "no page yet - write one in wiki/questions/ to hold this status",
}


def answers_message(
    card: Mapping[str, Any], answers: Iterable[Mapping[str, Any]]
) -> tuple[str, str]:
    """(the message the conversation shows, the model-only note behind it).

    The first is each question with the person's answer in their own words,
    and is what the chat bubble and `turn.prompt` record. The second says
    which wiki page each question came from and what to do with each kind of
    answer, so the turn this starts does not depend on the SDK session having
    resumed.
    """
    by_id = {q["id"]: q for q in card.get("questions") or []}
    answers = list(answers)
    shown = ["My answers:"]
    pages = []
    for answer in answers:
        question = by_id[answer["id"]]
        said = answer["text"] if answer["status"] == ANSWER else ""
        extra = _SHOWN_AS.get(answer["status"], "")
        reply = " ".join(part for part in (extra, said) if part)
        shown.append(f"**{question['question']}**\n{reply}")
        where = question.get("page") or _NO_PAGE[answer["status"]]
        pages.append(
            f"- {question['question']} [{_MEANS[answer['status']]}] page: {where}"
        )
    untouched = [q for qid, q in by_id.items() if qid not in {a["id"] for a in answers}]
    left = "".join(
        f"- {q['question']} page: {q.get('page') or 'none named'}\n" for q in untouched
    )
    note = (
        "[Question card answered] The message answers a card of questions "
        "you showed. For each answered question, write the answer onto the "
        "wiki page it belongs to, link that page to what it mentions, and "
        "then remove the question page with mcp__ask__close_question. "
        "If a question's page is already gone, read the page it is about: "
        "where the answer is already there, do not write it twice; where it "
        "is not, write it down all the same. "
        "Follow wiki/questions/GUIDE.md and the "
        "one-on-one skill. Do not ask any of these again in this "
        "conversation. If you were running a 1:1, carry on with the "
        "open-ended part in chat once the answers are written down.\n\n"
        "--- What each answer is about ---\n"
        + "\n".join(pages)
        + (
            f"\n\n--- Left blank: still open, change nothing ---\n{left}"
            if left
            else "\n"
        )
        + "--- end ---"
    )
    return "\n\n".join(shown), note
