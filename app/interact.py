"""Round-trips to the human, and the observability the UI was missing.

Two separate things live here because they share one mechanism - a coroutine
inside a running turn that blocks on an `asyncio.Future` a browser resolves over
HTTP:

* `ask_server_for` gives the agent a way to ask a question mid-turn.
* `can_use_tool_for` turns a permission request into an Allow/Deny in the UI
  instead of a silent refusal.

Plus four hooks (`tool_result_for`, `tool_failure_for`, `subagent_start_for`,
`subagent_stop_for`) that report things the message stream never carried.

--- Why the agent cannot just use AskUserQuestion ---

Claude Code ships an `AskUserQuestion` tool, and under this SDK it is a trap.
With no TTY there is nowhere to draw its prompt, so it resolves immediately with
*empty answers* and the agent proceeds believing it consulted someone. See
anthropics/claude-code#50728. It is therefore in `disallowed_tools`, and this
module provides `mcp__ask__ask_user` in its place: an in-process SDK MCP tool,
which blocks properly because the thing it waits on is a future in this process.

--- Why the two timeouts resolve in opposite directions ---

An unanswered *question* returns text telling the agent to proceed on its own
judgement and say that it did. An unanswered *permission request* is denied.
That asymmetry is deliberate: the first failure mode is a turn that stalls
forever on someone who closed the tab, and the second is a tool call nobody
authorised. Neither timeout is an error - a turn that dies because a human went
to lunch is worse than either outcome.

--- Interactivity belongs to the caller ---

`turn.interactive` is False for a turn a machine started over /mcp. Such a turn
gets no permission callback at all (it falls back to the pre-existing
deny-what-is-not-preapproved behaviour), and `ask_user` still exists but answers
immediately that nobody is there. Removing the tool would be worse: an agent
whose tool vanished guesses, where an agent told it is alone says so in the page
it writes.

Every callable here fails open or fails safe and none of them raise, for the
reason documented at the top of app/guards.py: a broken observer must not take
down the turn it was observing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from claude_agent_sdk import create_sdk_mcp_server, tool
from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

from . import plans, questions
from .config import config
from .kb import WORKSPACE_NAME

if TYPE_CHECKING:
    from collections.abc import Mapping

    from claude_agent_sdk.types import (
        McpSdkServerConfig,
        PermissionResult,
        SyncHookJSONOutput,
        ToolPermissionContext,
    )

    from .turns import Turn

log = logging.getLogger(__name__)

# Longest tool detail we put on the event stream. The UI shows a one-line
# summary; anything longer is noise that pushes the reply off screen.
MAX_DETAIL_CHARS = 200

_NO_HUMAN = (
    "There is no human in this session - it was started by a machine caller, "
    "so nobody can answer. Proceed on your best judgement, and record the "
    "assumption you made in whatever you write."
)

_NO_ANSWER = (
    "No answer arrived within {seconds:.0f}s, so nobody is watching. Proceed on "
    "your best judgement, and say in your reply that you went ahead unanswered."
)

_DENIED_BY_TIMEOUT = (
    "Refused: nobody approved this within {seconds:.0f}s, so it is denied "
    "rather than left waiting. Carry on with the tools you already have. If "
    "this tool is genuinely necessary, say so plainly in your reply and file a "
    "bead for it rather than trying variations of the same call."
)


_NO_DEVICE = (
    "There is no human in this session - it was started by a machine caller, "
    "so there is no device to ask. Proceed without a location, and say that "
    "you did if it mattered."
)

_NO_LOCATION = (
    "No location arrived within {seconds:.0f}s - nobody has the app open, or "
    "the request went unseen. Proceed without it and do not call this again "
    "this turn. If the answer really depends on where they are, say so in "
    "your reply and let them tell you."
)

_LOCATION_DECLINED = (
    "{who} did not share a location - they declined, or their device blocks "
    "it. That is an answer, not an error: do "
    "not call this again this turn, and do not press them about it. Carry on "
    "without it, or ask them to name a place if the task cannot be done "
    "otherwise."
)

_LOCATION_UNAVAILABLE = (
    "{who}'s device could not produce a location ({error}). Do not call this "
    "again this turn. Carry on without it, or ask them to name a place."
)


def _json(payload: dict[str, Any]) -> str:
    """Serialise an event payload for the SSE stream.

    `json.dumps` never emits a literal newline, so `main._sse_escape` is a no-op
    on the result and the client can `JSON.parse` the frame's data directly.
    """
    return json.dumps(payload, default=str)


def json_event(**payload: Any) -> str:
    """`_json` for callers that find keyword arguments more readable."""
    return _json(payload)


def _clip(text: str, limit: int = MAX_DETAIL_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def describe_tool_input(name: str, tool_input: Mapping[str, Any] | None) -> str:
    """One line saying what this tool call is actually doing.

    The UI used to render a bare `-> read`, which says nothing: reading the KB
    index and reading a 90-page source document looked identical. Pure and
    keyed on the argument names each tool actually uses, with a last-resort
    scan so an unrecognised tool still shows something rather than nothing.
    """
    args = tool_input or {}

    def first(*keys: str) -> str:
        for key in keys:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    if name == "Bash":
        return _clip(first("command"))
    if name == "Task":
        agent = first("subagent_type", "agent_type")
        what = first("description", "prompt")
        return _clip(f"{agent}: {what}" if agent else what)
    if name == "TodoWrite":
        todos = args.get("todos")
        return f"{len(todos)} items" if isinstance(todos, list) else ""

    # A path, pattern or URL, in the order tools tend to name them. Paths are
    # shown relative to the mount: the prefix is the same on every line and
    # spends the whole width budget saying nothing.
    value = first("file_path", "path", "pattern", "url", "query", "notebook_path")
    if value.startswith(config.kb_mount):
        value = value[len(config.kb_mount) :].lstrip("/") or value
    if not value:
        value = first(*sorted(k for k, v in args.items() if isinstance(v, str)))
    return _clip(value)


# A permission card is where a person decides whether something leaves this
# system - an email draft, a calendar write - and `describe_tool_input` shows
# them one argument, clipped to a line: for a draft that was 200 characters of
# `body` and neither the recipient nor the subject. These bounds are generous
# on purpose; they exist so one pathological call cannot bloat the durable
# event log, not to keep the card short.
MAX_ARGUMENT_CHARS = 4000
MAX_ARGUMENTS = 40


def describe_tool_arguments(
    tool_input: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Every argument of a tool call, for a person about to approve it.

    Each entry is `{name, value}`, plus `omitted` - how many characters were
    cut - when a value ran past `MAX_ARGUMENT_CHARS`. A cut is always counted,
    never silent: approving text you were shown part of is the failure this
    exists to end. Returns `[]` when the one-line detail already shows the
    whole call (a single short string argument), so a `Bash` prompt does not
    print its command twice.
    """
    args = tool_input or {}
    rows: list[dict[str, Any]] = []
    for name, raw in list(args.items())[:MAX_ARGUMENTS]:
        if raw is None or raw == "":
            continue
        if isinstance(raw, str):
            value = raw
        else:
            try:
                value = json.dumps(raw, ensure_ascii=False, indent=2, default=str)
            except (TypeError, ValueError):
                value = str(raw)
        row: dict[str, Any] = {"name": str(name), "value": value[:MAX_ARGUMENT_CHARS]}
        if len(value) > MAX_ARGUMENT_CHARS:
            row["omitted"] = len(value) - MAX_ARGUMENT_CHARS
        rows.append(row)
    if len(args) > MAX_ARGUMENTS:
        rows.append(
            {"name": "...", "value": f"{len(args) - MAX_ARGUMENTS} more arguments"}
        )
    if len(rows) == 1 and "omitted" not in rows[0]:
        # Only a string: describe_tool_input reads nothing else, so a lone
        # number or flag would otherwise leave the card with no argument.
        only = args.get(rows[0]["name"])
        if isinstance(only, str) and "\n" not in only and len(only) <= MAX_DETAIL_CHARS:
            return []
    return rows


# Read is deliberately absent: following every Read would flicker the centre
# pane through the whole corpus while the agent researches, for a call that
# changed nothing.
KB_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
# The tools that change a public site's draft (app/sites.py, which a test
# holds this to). Named here rather than imported: that module imports this.
SITE_DRAFT_TOOLS = frozenset(
    f"mcp__sites__{tool}" for tool in ("create", "write", "edit", "set_statements")
)
SITE_NAME = re.compile(r"[a-z][a-z0-9-]{1,39}")


def describe_tool_target(
    name: str, tool_input: Mapping[str, Any] | None
) -> dict[str, str]:
    """Where this call landed, as something the UI can open. Pure.

    Not the same value as `describe_tool_input`: that one is a display
    string, clipped to `MAX_DETAIL_CHARS` and only mount-stripped, so a write
    to `$KB_MOUNT/memory/x.md` shows as `memory/x.md` there. This one is an
    identifier, and it has to be byte-identical to what `/api/kb/file?path=`
    accepts - which is rooted at `$KB_MOUNT/memory`, not `$KB_MOUNT` (see
    `kb.workspace_root`, against which the guide is `AGENT_GUIDE.md`, not
    `memory/AGENT_GUIDE.md`). Stripping only the mount, the way
    `describe_tool_input` does, would 404 every path this function is meant to produce.

    Empty dict for anything outside the KB workspace, or for a tool that does
    not write files at all - most calls have nothing openable, and the caller
    treats `{}` as "do not move the pane".
    """
    if name in SITE_DRAFT_TOOLS:
        # A site's draft just changed: the pane shows its preview, so someone
        # saying "make the title bigger" watches it happen (app/sites.py).
        site = (tool_input or {}).get("name")
        if isinstance(site, str) and SITE_NAME.fullmatch(site):
            return {"kind": "site", "name": site}
        return {}
    if name not in KB_WRITE_TOOLS:
        return {}
    args = tool_input or {}
    raw = ""
    for key in ("file_path", "path", "notebook_path"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            raw = value.strip()
            break
    workspace_prefix = f"{config.kb_mount.rstrip('/')}/{WORKSPACE_NAME}/"
    if not raw.startswith(workspace_prefix):
        return {}
    return {"kind": "kb", "path": raw[len(workspace_prefix) :]}


def denial_detail(name: str, tool_input: Mapping[str, Any] | None) -> str:
    """Where a DENIED call was aimed, for a signals.py bead body. Pure.

    Reuses describe_tool_target rather than re-deriving a path, because the
    distinction it already draws is exactly the one a denial needs: a KB
    write it can name is a documented-invariant violation (acceptEdits was
    supposed to admit this without a prompt), and one it can't name is either
    correctly-scoped acceptEdits behaviour (a write outside the workspace) or
    a tool this function has no opinion about at all (Bash, WebFetch, ...).
    Those two empty-target cases are told apart by KB_WRITE_TOOLS membership
    so a bead never implies "this Write left the KB" about a Bash call.
    """
    target = describe_tool_target(name, tool_input)
    if target:
        return f"kb:{target['path']}"
    detail = describe_tool_input(name, tool_input)
    if name in KB_WRITE_TOOLS:
        if detail:
            return f"{detail} (outside the KB workspace)"
        return "outside the KB workspace, no path recorded"
    return detail or "no target recorded"


def _record_denial(turn: Turn, name: str, tool_input: Mapping[str, Any] | None) -> None:
    """File this denial's target on the turn, for signals.py to render."""
    turn.denial_details.setdefault(name, []).append(denial_detail(name, tool_input))


# ---------------------------------------------------------------------------
# Asking a question
# ---------------------------------------------------------------------------


def ask_server_for(turn: Turn) -> McpSdkServerConfig:
    """Build the in-process MCP server carrying this turn's `ask_user` tool.

    Built per turn rather than once at import, because the tool has to close
    over the turn it is asking about - that is what lets it put an event on the
    right SSE stream and wait on the right future.
    """

    @tool(
        "ask_user",
        "Ask the human a question and wait for their answer. Use this when the "
        "answer would change what you write and you cannot find it in the wiki "
        "- not for permission to proceed, and not for anything you could "
        "reasonably decide yourself. Their attention is the expensive part.",
        {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The question, as one clear sentence.",
                },
                "header": {
                    "type": "string",
                    "description": "A 1-3 word label for the choice being made.",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Suggested answers. The human can always "
                    "write their own instead, so offering none is fine.",
                },
                "multi_select": {
                    "type": "boolean",
                    "description": "True if several options may be chosen at once.",
                },
            },
            "required": ["question"],
        },
    )
    async def ask_user(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": await _ask(turn, args)}]}

    @tool(
        "locate_user",
        "Find out where the person you are talking to is right now, read from "
        "the device they have this app open on. Use it when their location "
        "would change your answer - what is nearby, the weather, how long a "
        "trip takes, which of two shops to send them to - instead of asking "
        "them to type an address. They see the request and may decline. "
        "Returns coordinates and a time zone, not a place name.",
        {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Why you want it, in a few words. Shown to "
                    "the person beside the Share button.",
                },
            },
            "required": ["reason"],
        },
    )
    async def locate_user(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": await _locate(turn, args)}]}

    @tool(
        "propose_plan",
        "Show the person a plan for their approval before changing anything. "
        "Required in plan mode; otherwise use it on your own judgement before "
        "a change that is large, touches many pages, or would be tedious to "
        "review after the fact. They can comment on any part of it, approve "
        "it, or discard it. Calling this makes the rest of the turn "
        "read-only: end the turn afterwards, and their decision arrives as "
        "the next message.",
        {
            "type": "object",
            "properties": {
                "plan": {
                    "type": "string",
                    "description": "The whole plan, as markdown: what you "
                    "would create or change, page by page with paths, in "
                    "order, plus anything you are unsure of. Lists and short "
                    "paragraphs - each block can be commented on separately.",
                },
                "title": {
                    "type": "string",
                    "description": "A few words naming the plan.",
                },
            },
            "required": ["plan"],
        },
    )
    async def propose_plan(args: dict[str, Any]) -> dict[str, Any]:
        try:
            text = plans.propose(turn, args)
        except Exception:
            # Said plainly rather than raised: a plan that silently failed to
            # appear reads, to the agent, as one awaiting an answer.
            log.exception("could not show a plan for turn %s", turn.id)
            text = (
                "The plan could not be shown. Say so in your reply, include "
                "the plan there instead, and change nothing."
            )
            turn.plan_mode = True
        return {"content": [{"type": "text", "text": text}]}

    @tool(
        "question_card",
        "Show the person several short questions at once, to answer at their "
        "own pace - for the weekly 1:1's factual gaps (who someone is, a "
        "date, which school). Not for one question this turn cannot continue "
        "without: that is ask_user. Each question may offer options to tap; "
        "they can always type instead, skip one, or say not to ask about it. "
        "This returns at once. End the turn afterwards: their answers arrive "
        "as the next message.",
        {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "A few words naming the card.",
                },
                "questions": {
                    "type": "array",
                    "description": "At most ten, the most useful first.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "One short, direct question.",
                            },
                            "context": {
                                "type": "string",
                                "description": "Where it came up, in a "
                                "sentence, so the question makes sense.",
                            },
                            "options": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Likely answers to tap, if "
                                "there are any. Omit for a name or a date.",
                            },
                            "page": {
                                "type": "string",
                                "description": "Path of the question's page "
                                "in wiki/questions/, so its answer can be "
                                "filed and the page deleted.",
                            },
                        },
                        "required": ["question"],
                    },
                },
            },
            "required": ["questions"],
        },
    )
    async def question_card(args: dict[str, Any]) -> dict[str, Any]:
        try:
            text = questions.propose(turn, args)
        except Exception:
            # Said plainly rather than raised, as for a plan: a card that
            # silently failed to appear reads as one awaiting answers.
            log.exception("could not show a question card for turn %s", turn.id)
            text = (
                "The card could not be shown. Say so in your reply and ask "
                "the two or three most useful questions there instead."
            )
        return {"content": [{"type": "text", "text": text}]}

    @tool(
        "close_question",
        "Remove one answered question page from wiki/questions/. Call it "
        "after the answer has been written onto the page it belongs to - "
        "never before, and never for a question that was skipped or "
        "declined, whose page stays with a new status. It removes nothing "
        "outside that folder.",
        {
            "type": "object",
            "properties": {
                "page": {
                    "type": "string",
                    "description": "Path of the question page, e.g. "
                    "wiki/questions/who-is-maya.md.",
                },
            },
            "required": ["page"],
        },
    )
    async def close_question(args: dict[str, Any]) -> dict[str, Any]:
        try:
            # The mount is FUSE: an unlink is a database round trip.
            text, removed = await asyncio.to_thread(questions.close, turn, args)
            if removed:
                # So a client showing the folder redraws it: a deletion has
                # no `target`, and the tree is otherwise loaded once.
                turn.append(
                    questions.REMOVED_KIND,
                    json_event(
                        path=removed, dir=questions.QUESTIONS_DIR, turn_id=turn.id
                    ),
                )
        except Exception:
            log.exception("could not close a question for turn %s", turn.id)
            text = "The page could not be removed. Say so in your reply."
        return {"content": [{"type": "text", "text": text}]}

    return create_sdk_mcp_server(
        "ask",
        tools=[ask_user, locate_user, propose_plan, question_card, close_question],
    )


async def _ask(turn: Turn, args: Mapping[str, Any]) -> str:
    """Put a question on the stream and wait for it. Never raises on timeout."""
    if not turn.interactive:
        return _NO_HUMAN

    question = str(args.get("question") or "").strip()
    if not question:
        return "That call carried no question, so there was nothing to ask."

    options = [str(o) for o in (args.get("options") or []) if str(o).strip()]
    request_id = uuid.uuid4().hex
    payload = {
        "request_id": request_id,
        "question": question,
        "header": str(args.get("header") or "").strip(),
        "options": options,
        "multi_select": bool(args.get("multi_select")),
    }

    future = turn.open_request(request_id)
    turn.append("ask", _json(payload))
    timeout = config.ask_timeout_seconds

    try:
        async with asyncio.timeout(timeout):
            answer = await future
    except TimeoutError:
        turn.pending.pop(request_id, None)
        turn.append("answered", _json({"request_id": request_id, "timeout": True}))
        log.info("turn %s: question went unanswered for %ss", turn.id, timeout)
        return _NO_ANSWER.format(seconds=timeout)

    turn.append(
        "answered",
        _json(
            {
                "request_id": request_id,
                "answers": answer.get("answers") or [],
                "actor": answer.get("actor") or "",
            }
        ),
    )
    return _format_answer(answer, turn.actor_email)


def _format_answer(answer: Mapping[str, Any], asker: str | None = None) -> str:
    """The text handed back to the agent as the tool result.

    In a shared household conversation the person answering is not
    necessarily the person who was asked - see docs/decisions/0017's
    attribution section. Naming them when they differ is what stops the agent
    reading a second person's answer as the asker changing their mind.
    """
    chosen = [str(a) for a in (answer.get("answers") or []) if str(a).strip()]
    notes = str(answer.get("notes") or "").strip()
    actor = str(answer.get("actor") or "").strip()
    who = f"{actor} answered" if actor and actor != asker else "The human answered"
    parts = []
    if chosen:
        parts.append(f"{who}: " + "; ".join(chosen))
    if notes:
        parts.append(f"They added: {notes}")
    if not parts:
        # An empty submit is a real answer - "I have no preference" - and must
        # not look like the empty-answer failure AskUserQuestion has.
        return (
            f"{who.replace('answered', 'submitted the form')} without choosing "
            "anything, which means they have no preference. Decide it "
            "yourself and move on."
        )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Asking where they are
# ---------------------------------------------------------------------------
#
# The same round-trip as a question, answered by a device rather than by
# typing: the browser reads `navigator.geolocation` and posts the fix to
# `POST /api/turns/{id}/location`. Nothing here leaves the deployment - there
# is no geocoder, so the agent gets coordinates and matches them against the
# places the wiki already knows.
#
# Consent is the person's, twice: a Share button on the card (or an "always on
# this device" they chose earlier), and the browser's own permission prompt
# underneath it. That is why the tool is in `allowed_tools` and never raises
# an Allow/Deny of its own - a third prompt would be asking the same question.
#
# The coordinates go to the agent as the tool result and are deliberately NOT
# on the `located` or `tool_result` events: those land in the durable,
# household-shared conversation log, which only needs to say that a location
# was shared. That is a narrower promise than "never stored": the result is in
# the CLI's own transcript on the volume like any tool result, and whatever
# the agent then says or searches for with it is logged like anything else.


def parse_location(body: Mapping[str, Any]) -> dict[str, Any]:
    """Validate what a browser posted. Pure; raises ValueError on nonsense.

    A decline or a device error is a legitimate answer and carries no
    coordinates. Anything else must be a real point on the globe: the values
    arrive from a client, and `nan` or a latitude of 400 handed to the model
    as fact is worse than a 400 handed back to the browser.
    """
    if body.get("declined"):
        return {"declined": True}
    error = _clip(str(body.get("error") or ""), 80)
    if error:
        return {"error": error}

    def number(key: str, low: float, high: float) -> float:
        value = body.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number")  # noqa: TRY004
        # Range first: an integer too large for a float makes `isfinite`
        # raise OverflowError, which the route would turn into a 500.
        if not low <= value <= high or not math.isfinite(value):
            raise ValueError(f"{key} is out of range")
        return float(value)

    fix: dict[str, Any] = {
        "latitude": number("latitude", -90, 90),
        "longitude": number("longitude", -180, 180),
    }
    if body.get("accuracy") is not None:
        fix["accuracy"] = number("accuracy", 0, 50_000_000)
    timezone = body.get("timezone")
    if isinstance(timezone, str) and timezone.strip():
        fix["timezone"] = _clip(timezone, 64)
    return fix


async def _locate(turn: Turn, args: Mapping[str, Any]) -> str:
    """Ask the person's device where it is. Never raises on timeout."""
    if not turn.interactive:
        return _NO_DEVICE

    shared = bool(turn.injected_by - {turn.actor_email})
    request_id = uuid.uuid4().hex
    payload = {
        "request_id": request_id,
        "reason": _clip(str(args.get("reason") or "")),
        # Who a device may answer for without a click, if it opted in - see
        # static/app.js. Empty once a second person has spoken in this turn:
        # the turn is still the first person's, but the question may be the
        # second's, and answering it with the first's position would hand one
        # person's whereabouts to the other unasked. Everyone gets the card.
        "for": "" if shared else (turn.actor_email or ""),
    }
    future = turn.open_request(request_id)
    turn.append("locate", _json(payload))
    timeout = config.locate_timeout_seconds

    try:
        async with asyncio.timeout(timeout):
            answer = await future
    except TimeoutError:
        turn.pending.pop(request_id, None)
        turn.append("located", _json({"request_id": request_id, "timeout": True}))
        log.info("turn %s: no location arrived within %ss", turn.id, timeout)
        return _NO_LOCATION.format(seconds=timeout)
    except asyncio.CancelledError:
        # Stop, a turn timeout, or `finish()` cancelling the future. Without a
        # closing event the card stays open in the durable log, and a device
        # set to "always" would answer it again on every reload.
        turn.pending.pop(request_id, None)
        turn.append("located", _json({"request_id": request_id, "cancelled": True}))
        raise

    turn.append(
        "located",
        _json(
            {
                "request_id": request_id,
                "shared": "latitude" in answer,
                "actor": answer.get("actor") or "",
            }
        ),
    )
    return _format_location(answer, turn.actor_email, shared=shared)


def _format_location(
    answer: Mapping[str, Any],
    asker: str | None = None,
    now: datetime | None = None,
    *,
    shared: bool = False,
) -> str:
    """The text handed back to the agent as the tool result. Pure.

    Names whose device answered when it was not the person whose turn this
    is, for the reason `_format_answer` does: in a shared conversation either
    person can press Share, and one person's position read as the other's is a
    wrong fact stated confidently.
    """
    actor = str(answer.get("actor") or "").strip()
    # `shared`: more than one person has spoken in this turn, so even the
    # starter's own device has to be named - "the person" is ambiguous.
    other = bool(actor and (shared or (asker and actor != asker)))
    who = actor if other else "The person"
    if answer.get("declined"):
        return _LOCATION_DECLINED.format(who=who)
    if "latitude" not in answer:
        return _LOCATION_UNAVAILABLE.format(
            who=who, error=answer.get("error") or "no reason given"
        )

    lines = [
        f"{who}'s device reports latitude {answer['latitude']:.5f}, "
        f"longitude {answer['longitude']:.5f}"
    ]
    accuracy = answer.get("accuracy")
    if accuracy is not None:
        lines[0] += f", accurate to about {accuracy:,.0f} m"
        if accuracy > 5000:  # noqa: PLR2004 - a network guess, not a GPS fix
            lines.append(
                "That is a coarse, network-based estimate: good for a town, "
                "not for a street."
            )
    lines[0] += "."
    timezone = str(answer.get("timezone") or "")
    if timezone:
        try:
            local = (now or datetime.now(UTC)).astimezone(ZoneInfo(timezone))
            lines.append(f"Device time zone: {timezone} (now {local:%A %H:%M}).")
        except Exception:  # noqa: BLE001 - an unknown zone name is still worth quoting
            lines.append(f"Device time zone: {timezone}.")
    if other:
        lines.append(
            f"This is {actor}'s position, not necessarily that of whoever asked."
        )
    lines.append(
        "These are coordinates, not a place name. Match them against places "
        "the wiki already knows (home, work, a saved address) before naming "
        "one, and do not state a street address you have only inferred. This "
        "is where they are now - do not write it into the wiki unless asked, "
        "and do not repeat the raw coordinates in your reply or in a search "
        "query when a town or neighbourhood would do."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Asking permission
# ---------------------------------------------------------------------------


def can_use_tool_for(turn: Turn):
    """Build the permission callback for one turn.

    Only installed on an interactive turn. `agent.py` omits it entirely
    otherwise, which restores the previous behaviour exactly: anything outside
    `allowed_tools` is refused by the CLI without anyone being asked.
    """

    async def can_use_tool(
        tool_name: str,
        tool_input: dict[str, Any],
        context: ToolPermissionContext,
    ) -> PermissionResult:
        try:
            return await _request_permission(turn, tool_name, tool_input, context)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Fail CLOSED here, unlike the hooks. A guard that breaks should not
            # block legitimate work, but a *permission* callback that breaks
            # must not hand out an approval nobody granted.
            log.exception("permission callback failed for %s; denying", tool_name)
            _record_denial(turn, tool_name, tool_input)
            return PermissionResultDeny(
                message=(
                    "Refused: the approval prompt could not be delivered. "
                    "Continue with the tools you already have."
                )
            )

    return can_use_tool


async def _request_permission(
    turn: Turn,
    tool_name: str,
    tool_input: dict[str, Any],
    context: ToolPermissionContext,
) -> PermissionResult:
    request_id = uuid.uuid4().hex
    payload = {
        "request_id": request_id,
        "tool": tool_name,
        # The SDK composes these for us - "Claude wants to read foo.txt" and a
        # short button label. Reconstructing them from the tool name and input
        # would drift from what the CLI says everywhere else.
        "title": context.title or f"Allow {tool_name}?",
        "display_name": context.display_name or tool_name,
        "description": context.description or "",
        "detail": describe_tool_input(tool_name, tool_input),
        # The whole call, not the one-line summary above: the person is
        # approving all of it. Empty when the summary is already complete.
        "arguments": describe_tool_arguments(tool_input),
        "blocked_path": context.blocked_path or "",
        "reason": context.decision_reason or "",
        "agent": context.agent_id or "",
    }

    future = turn.open_request(request_id)
    turn.append("permission", _json(payload))
    timeout = config.permission_timeout_seconds

    try:
        async with asyncio.timeout(timeout):
            answer = await future
    except TimeoutError:
        turn.pending.pop(request_id, None)
        turn.human_denials.append(tool_name)
        _record_denial(turn, tool_name, tool_input)
        turn.append(
            "permission_resolved",
            _json({"request_id": request_id, "decision": "deny", "timeout": True}),
        )
        log.info("turn %s: %s not approved within %ss", turn.id, tool_name, timeout)
        return PermissionResultDeny(message=_DENIED_BY_TIMEOUT.format(seconds=timeout))

    allowed = answer.get("decision") == "allow"
    note = str(answer.get("note") or "").strip()
    actor = str(answer.get("actor") or "").strip()
    turn.append(
        "permission_resolved",
        _json(
            {
                "request_id": request_id,
                "decision": "allow" if allowed else "deny",
                "actor": actor,
            }
        ),
    )
    who = f"{actor}" if actor and actor != turn.actor_email else "The human"
    if allowed:
        return PermissionResultAllow()

    # Recorded so signals does not file a P1 "check allowed_tools in _options"
    # bead against a person who simply said no. See app/signals.py.
    turn.human_denials.append(tool_name)
    _record_denial(turn, tool_name, tool_input)
    return PermissionResultDeny(
        message=f"{who} refused this tool." + (f" They said: {note}" if note else "")
    )


# ---------------------------------------------------------------------------
# Observability hooks
# ---------------------------------------------------------------------------
#
# These report what the message stream does not. A tool_result arrives on a
# UserMessage, which `_render` drops wholesale, so before this a failed Write
# and a successful one produced byte-identical output in the UI - in a system
# whose documented failure mode is silence.


def _hook(turn: Turn, handler, what: str):
    """Wrap a hook body so a broken observer cannot break the turn."""

    async def hook(
        input_data: Mapping[str, Any],
        _tool_use_id: str | None,
        _context: Any,
    ) -> SyncHookJSONOutput:
        try:
            note_effort(turn, input_data)
            handler(turn, input_data)
        except Exception:
            log.exception("%s hook failed for turn %s; continuing", what, turn.id)
        return {}

    return hook


def note_effort(turn: Turn, data: Mapping[str, Any]) -> None:
    """Keep the effort level the CLI says this turn's model is running at.

    The app asks for AGENT_EFFORT, or the level a conversation was raised
    to; this is what the CLI says it applied, which is the record of it.
    Every hook input within a tool-use context carries it, "after any
    downgrade for the selected model". A hook fired inside a subagent reports
    that subagent's level - the consultant is another model - so it is left
    out; the turn's row is about the main model.
    """
    if data.get("agent_id"):
        return
    effort = data.get("effort")
    level = effort.get("level") if isinstance(effort, dict) else None
    if isinstance(level, str) and level:
        turn.effort = level


def effort_for(turn: Turn):
    """A Stop hook that only notes the effort level.

    The other observers fire on tool calls, and a turn that answers without
    one would otherwise record nothing.
    """
    return _hook(turn, lambda _turn, _data: None, "Stop")


LOCATE_TOOL = "mcp__ask__locate_user"


def _on_tool_result(turn: Turn, data: Mapping[str, Any]) -> None:
    response = data.get("tool_response")
    # This event lands in the durable, household-shared log, and the first
    # 200 characters of a location result are the coordinates. The CLI hands
    # MCP results back as a list today, which the `str` test below drops -
    # but that is its choice, so the exclusion is by name and not by luck.
    if data.get("tool_name") == LOCATE_TOOL:
        response = ""
    turn.append(
        "tool_result",
        _json(
            {
                "id": data.get("tool_use_id") or "",
                "name": data.get("tool_name") or "",
                "ok": True,
                "detail": _clip(response if isinstance(response, str) else ""),
                "agent": data.get("agent_id") or "",
            }
        ),
    )


def _on_tool_failure(turn: Turn, data: Mapping[str, Any]) -> None:
    name = str(data.get("tool_name") or "")
    error = _clip(str(data.get("error") or ""))
    # An interrupted call (the person hit Stop mid-tool-call) is not a
    # deployment defect, the same distinction this codebase already draws
    # between OUTCOME_STOPPED and OUTCOME_ERROR, and between human_denials
    # and an unexplained permission denial. Still shown as failed in the UI
    # below - it did fail - just not counted as signals.py evidence.
    if not data.get("is_interrupt"):
        turn.tool_failures.append(name)
        turn.tool_failure_details.setdefault(name, []).append(error)
    turn.append(
        "tool_result",
        _json(
            {
                "id": data.get("tool_use_id") or "",
                "name": name,
                "ok": False,
                "detail": error,
                "agent": data.get("agent_id") or "",
            }
        ),
    )


def _on_subagent_start(turn: Turn, data: Mapping[str, Any]) -> None:
    entry = {
        "agent_id": str(data.get("agent_id") or ""),
        "agent_type": str(data.get("agent_type") or ""),
    }
    turn.subagents.append(entry)
    turn.append("agent_start", _json(entry))


def _on_subagent_stop(turn: Turn, data: Mapping[str, Any]) -> None:
    turn.append(
        "agent_stop",
        _json(
            {
                "agent_id": str(data.get("agent_id") or ""),
                "agent_type": str(data.get("agent_type") or ""),
            }
        ),
    )


def tool_result_for(turn: Turn):
    return _hook(turn, _on_tool_result, "PostToolUse")


def tool_failure_for(turn: Turn):
    return _hook(turn, _on_tool_failure, "PostToolUseFailure")


def subagent_start_for(turn: Turn):
    return _hook(turn, _on_subagent_start, "SubagentStart")


def subagent_stop_for(turn: Turn):
    return _hook(turn, _on_subagent_stop, "SubagentStop")
