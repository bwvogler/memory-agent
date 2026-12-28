"""Plan mode: a turn that may look but not touch, and ends by proposing.

A person can send a message "in plan mode". The turn it starts is read-only
(`guards.plan_guard_for` refuses every file-editing tool), and the agent ends
it by calling `mcp__ask__propose_plan`, which puts the plan in the
conversation as a card. The person reads it, comments on any part of it, and
approves, asks for changes, or discards it.

--- Why the decision is the next message, not a future ---

`ask_user` and a permission prompt block the running turn on a future. A plan
deliberately does not, for three reasons that all come from this deployment:

* Reading a plan takes as long as it takes. A turn waiting on that holds the
  whole instance (one turn at a time, ADR 0009) and would have to time out
  some way - and neither direction is right for a plan somebody is halfway
  through reading.
* A decision that arrives as a message is durable for free. The plan is an
  event in the conversation log, so it can be approved after a restart, from
  another device, or by the other person in the household, days later.
* The work the plan describes then runs as a turn of its own, with its own
  savepoint. Reverting it undoes the execution and nothing else.

So `propose` returns at once and tells the agent to stop. `POST
/api/conversations/{id}/plans/{plan_id}` turns the decision into a message:
an ordinary turn for an approval, another plan-mode turn for comments. The
plan text rides along as a model-only note, so the approval does not depend
on the SDK session having resumed.

--- Why not the CLI's own plan mode ---

`permission_mode="plan"` and `ExitPlanMode` exist, and how they behave with no
terminal could not be measured where this was written (no key, no container).
The one comparable built-in this project did measure, `AskUserQuestion`,
resolves with empty answers and nobody asked. An in-process tool and a hook
are code this repository owns and its fast tier exercises, so that is what
this is, and the two built-ins are in `disallowed_tools` so there is one path.
See docs/decisions/0027.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from .conversations import conversations

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from .turns import Turn

log = logging.getLogger(__name__)

PLAN_KIND = "plan"
RESOLVED_KIND = "plan_resolved"

APPROVE = "approve"
REVISE = "revise"
REJECT = "reject"
# Not a person's decision: a newer plan in the same conversation replaced it.
SUPERSEDED = "superseded"
DECISIONS = (APPROVE, REVISE, REJECT)

# Bounds on what lands in the durable, household-shared log. Generous: a plan
# cut short is a plan approved unread, so an over-long one is refused back to
# the agent rather than clipped.
MAX_PLAN_CHARS = 20_000
MAX_TITLE_CHARS = 120
MAX_COMMENTS = 50
MAX_COMMENT_CHARS = 2000
MAX_QUOTE_CHARS = 400

PLAN_ID = re.compile(r"^[0-9a-f]{32}$")

# Goes in front of a plan-mode message, for the model only.
PLAN_MODE_NOTE = (
    "[Plan mode] This message was sent in plan mode, which applies to this "
    "turn only. Do not change anything: no Write or Edit anywhere (they are "
    "refused), no new or updated pages, nothing sent to an outside service. "
    "Read whatever you need - the wiki, its GUIDE.md files, search - and ask "
    "with mcp__ask__ask_user if an answer would change the plan. Then call "
    "mcp__ask__propose_plan with the whole plan as markdown: what you would "
    "create or change, page by page with paths, in the order you would do "
    "it, and anything you are unsure of. Then stop. If the message turns out "
    "to need no changes at all, just answer it."
)

_NO_HUMAN = (
    "There is no human in this session to review a plan - it was started by a "
    "machine caller or runs in the background. Proceed on your best "
    "judgement, and record the plan you followed in whatever you write."
)

_SHOWN = (
    "The plan is on screen with Approve and comment controls. This turn is "
    "now read-only. End it with one short sentence saying the plan is ready "
    "for review - do not repeat the plan and do not start on it. Their "
    "decision arrives as the next message, which may be some time from now."
)

_TOO_LONG = (
    "That plan is {size:,} characters and the limit is {limit:,}, so it was "
    "not shown - a plan cut short would be approved unread. Tighten it and "
    "call this again with the whole plan."
)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def propose(turn: Turn, args: Mapping[str, Any]) -> str:
    """Put a plan in the conversation and make the rest of the turn read-only.

    Synchronous on purpose - nothing here waits on anyone. Never raises.
    """
    plan = str(args.get("plan") or "").strip()
    if not plan:
        return "That call carried no plan, so there was nothing to show."
    conv = conversations.get(turn.conversation_id) if turn.conversation_id else None
    if not turn.interactive or conv is None:
        return _NO_HUMAN
    if len(plan) > MAX_PLAN_CHARS:
        return _TOO_LONG.format(size=len(plan), limit=MAX_PLAN_CHARS)

    # A plan nobody decided is replaced, not left beside the new one with
    # live buttons: approving the older of two would start the wrong work.
    for old in conv.open_plans:
        turn.append(RESOLVED_KIND, json.dumps({"plan_id": old, "decision": SUPERSEDED}))
    plan_id = uuid.uuid4().hex
    title = _clip(" ".join(str(args.get("title") or "").split()), MAX_TITLE_CHARS)
    turn.append(
        PLAN_KIND,
        json.dumps(
            {"plan_id": plan_id, "title": title, "plan": plan, "turn_id": turn.id}
        ),
    )
    conv.open_plans = [plan_id]
    # From here the turn cannot write, whether or not it began in plan mode:
    # a plan volunteered mid-turn and then carried out anyway would make the
    # card decoration.
    turn.plan_mode = True
    return _SHOWN


def parse_decision(body: Mapping[str, Any]) -> dict[str, Any]:
    """Validate what a browser posted. Pure; raises ValueError on nonsense."""
    decision = str(body.get("decision") or "")
    if decision not in DECISIONS:
        msg = "decision must be 'approve', 'revise' or 'reject'"
        raise ValueError(msg)
    raw = body.get("comments") or []
    if not isinstance(raw, list):
        msg = "comments must be a list"
        raise ValueError(msg)  # noqa: TRY004 - one error type for the route
    if len(raw) > MAX_COMMENTS:
        msg = f"at most {MAX_COMMENTS} comments"
        raise ValueError(msg)
    comments = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        if len(text) > MAX_COMMENT_CHARS:
            msg = f"a comment is limited to {MAX_COMMENT_CHARS} characters"
            raise ValueError(msg)
        quote = " ".join(str(entry.get("quote") or "").split())
        comments.append({"quote": _clip(quote, MAX_QUOTE_CHARS), "text": text})
    note = str(body.get("note") or "").strip()
    if len(note) > MAX_COMMENT_CHARS:
        msg = f"the note is limited to {MAX_COMMENT_CHARS} characters"
        raise ValueError(msg)
    if decision == REVISE and not comments and not note:
        msg = "say what should change: add a comment or a note"
        raise ValueError(msg)
    return {"decision": decision, "comments": comments, "note": note}


def find(
    events: Iterable[tuple[str, str]], plan_id: str
) -> tuple[dict | None, dict | None]:
    """(the plan, how it was resolved) from a conversation's events. Pure."""
    plan: dict | None = None
    resolution: dict | None = None
    for kind, data in events:
        if kind not in (PLAN_KIND, RESOLVED_KIND):
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if not isinstance(payload, dict) or payload.get("plan_id") != plan_id:
            continue
        if kind == PLAN_KIND:
            plan = payload
        else:
            resolution = payload
    return plan, resolution


async def state(conversation_id: str, plan_id: str) -> tuple[dict | None, dict | None]:
    """`find`, over the durable log - so it works after a restart."""
    events = await conversations.events_of_kinds(
        conversation_id, (PLAN_KIND, RESOLVED_KIND), mentioning=plan_id
    )
    return find(events, plan_id)


def _feedback(decision: Mapping[str, Any]) -> str:
    """A person's comments as markdown: each quoted passage, then the remark."""
    parts = []
    for comment in decision.get("comments") or []:
        if comment.get("quote"):
            parts.append(f"> {comment['quote']}\n\n{comment['text']}")
        else:
            parts.append(comment["text"])
    if decision.get("note"):
        parts.append(decision["note"])
    return "\n\n".join(parts)


def decision_message(
    plan: Mapping[str, Any], decision: Mapping[str, Any]
) -> tuple[str, str]:
    """(the message the conversation shows, the model-only note behind it).

    The first is the person's decision in their own words and is what the
    chat bubble and `turn.prompt` record. The second carries the plan itself,
    so the turn this starts does not depend on the SDK session having
    resumed - and so "the plan" is unambiguous when several were proposed.
    """
    title = str(plan.get("title") or "").strip()
    name = f"the plan “{title}”" if title else "the plan"
    feedback = _feedback(decision)
    text = str(plan.get("plan") or "")
    if decision["decision"] == APPROVE:
        shown = f"Approved {name}."
        if feedback:
            shown += f" Notes for carrying it out:\n\n{feedback}"
        note = (
            "[Plan approved] Plan mode is over for this turn: carry the plan "
            "below out now, in full, taking any notes in the message into "
            "account. Where a note and the plan disagree, the note wins. If "
            "something in it turns out to be wrong or impossible, say so "
            "rather than quietly doing something else.\n\n"
            f"--- The plan as approved ---\n{text}\n--- end of plan ---"
        )
        return shown, note
    shown = f"Changes requested to {name}:\n\n{feedback}"
    note = (
        "[Plan review] The plan below was not approved; the message says "
        "what should change. Each quoted passage is the part of the plan a "
        "comment is about. Revise the plan and call mcp__ask__propose_plan "
        "again with the whole revised plan, not a list of differences.\n\n"
        f"--- The plan being revised ---\n{text}\n--- end of plan ---"
    )
    return shown, note
