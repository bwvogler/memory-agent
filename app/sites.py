"""Public sites as `mcp__sites__*` tools (docs/decisions/0032).

The agent designs a site by conversation: it writes one HTML document and a
short list of named SQL statements, and every change is a new draft version.
A draft is seen only through a preview a household member's own page asks
for. Nothing here publishes. `propose_publish` records a request and shows a
card; the route a person's click reaches does the publish
(`sitestore.approve`). That is the one rule the feature rests on: only a
person's click changes what the public can see or do.

All eight tools are allowlisted, because none of them changes anything
outside the household's own view: a draft is not public, and a proposal is a
question. Writes are refused in a plan-mode turn; `propose_publish` is
refused in a turn with nobody present, where a card would be shown to no one.
A reflection gets none of these tools at all.

Each tool that changes a draft returns what `app/sitecheck.py` finds in it,
and the publish card shows the same list, so a person approving sees what
the agent was told.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from . import interact, sitecheck, sitesql, sitestore, tablecheck
from .interact import json_event
from .tablesql import TableError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool
    from claude_agent_sdk.types import SyncHookJSONOutput

    from .turns import Turn

log = logging.getLogger(__name__)

SERVER = "sites"
READ_TOOLS = tuple(f"mcp__{SERVER}__{name}" for name in ("list", "read", "check"))
DRAFT_TOOLS = tuple(
    f"mcp__{SERVER}__{name}" for name in ("create", "write", "edit", "set_statements")
)
PROPOSE_TOOL = f"mcp__{SERVER}__propose_publish"
TOOLS = (*READ_TOOLS, *DRAFT_TOOLS, PROPOSE_TOOL)

# Conversation events. A proposal is a card; the other two close it.
PROPOSED_KIND = "site_publish_proposed"
PUBLISHED_KIND = "site_published"
REJECTED_KIND = "site_publish_rejected"

# How much of a page one `read` returns.
READ_CHARS = 30_000
MAX_EDITS = 20

_UNREACHABLE = (
    "The sites could not be reached, so nothing was read or changed. Say so; "
    "do not say it was done."
)
_NO_HUMAN = (
    "Refused: nobody is present in this turn, so there is no one to show a "
    "publish request to. Leave the draft as it is, say that it is ready, and "
    "propose publishing when someone asks in a chat."
)
_SHOWN = (
    "A card asking to publish version {version} of `{name}` is now in the "
    "chat, with each statement's SQL and the tables it touches. NOTHING IS "
    "PUBLISHED: a person decides on the card. Do not say it is live. End "
    "your turn with one line saying the card is waiting."
)
_SHOWN_OUTSIDE = (
    "A request to publish version {version} of `{name}` is now waiting in the "
    "household's app, on the site's page (/sites/{name}), with each "
    "statement's SQL and the tables it touches. NOTHING IS PUBLISHED: a person "
    "decides there. Do not say it is live. Tell them where to look."
)
_PREVIEW_OUTSIDE = (
    "The person sees it in the household's app, on the site's page (/sites/{name})."
)

_LIST_DESCRIPTION = (
    "List the household's public sites: name, state (draft, published or "
    "unpublished), address, and how far the newest draft is ahead of what is "
    "published."
)
_READ_DESCRIPTION = (
    "Read a site's newest draft: its statements and its page. A long page "
    "comes in parts; pass `offset` to continue. Read before you edit."
)
_CREATE_DESCRIPTION = (
    "Start a new site. It is a draft nobody outside the household can see. "
    "`name` is its short name here (lower-case letters, digits, hyphens). "
    "Its public address is random unless `slug` is given; give one only when "
    "the person asks for a particular address."
)
_WRITE_DESCRIPTION = (
    "Replace a site's whole page with one HTML document: markup, <style> and "
    "<script> all in it. It runs in a sandbox with no network, so it can load "
    "nothing from elsewhere; it reads and writes rows only through "
    "`site.query(name, args)` and `site.run(name, args)`. Saves a new draft "
    "version and returns what the checks found."
)
_EDIT_DESCRIPTION = (
    "Change parts of a site's page. Each edit replaces `old` with `new`, and "
    "`old` must appear in the page exactly once. Use this for a small change; "
    "use write for a new design. Saves a new draft version."
)
_STATEMENTS_DESCRIPTION = (
    "Set the whole list of SQL statements a site may run for a visitor. This "
    "list is the site's entire access to the household's tables, and a person "
    "reads it before publishing. A `read` is one SELECT (joins are fine). A "
    "`write` is one INSERT, UPDATE or DELETE on one table. Write parameters as "
    "`:name` and declare each in `params` with a type (text, bigint, integer, "
    "numeric, boolean, date, timestamptz, uuid). `:visitor` (a stable id for "
    "whoever is signed in), `:visitor_name` and `:visitor_email` are filled in "
    "by the server; never declare them. Put `:visitor` in the conditions of "
    "anything that changes a row, so a visitor can only change their own. "
    "Each statement is tried against the tables as they are. If these only "
    "work after a table change you cannot make yet, because it would break "
    "the published site, pass that change as `after_sql`: they are tried as "
    "if it had been made, and nothing is changed. Then give the same SQL to "
    "propose_publish as `restructure_sql`."
)
_PROPOSE_DESCRIPTION = (
    "Ask a person to publish a site's newest draft. Shows them every "
    "statement and returns at once; it publishes nothing. `audience` is "
    "`link` (anyone who has the address and signs in with Google) or `emails` "
    "(only the addresses in `emails`). If the published statements need a "
    "table change to work, pass it as `restructure_sql` with a "
    "`restructure_summary`: it is applied, with the publish, only on approval."
)
_CHECK_DESCRIPTION = (
    "Run every check over every site and return the findings: a statement "
    "that no longer works, a page calling a statement that does not exist, a "
    "write anyone can aim at any row, a published site nobody opened. Each "
    "finding has a stable title to file it under."
)

_STRING = {"type": "string"}
_STATEMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "name": _STRING,
        "kind": {"type": "string", "enum": ["read", "write"]},
        "sql": _STRING,
        "params": {"type": "object", "additionalProperties": _STRING},
    },
    "required": ["name", "kind", "sql"],
}


class _RefusedError(Exception):
    """The turn may not do this; the message says what to do instead."""


def enabled() -> bool:
    """Whether the tools are offered at all this turn."""
    return sitestore.ready()


def refusal(turn: Turn | None, name: str, *, outside: bool = False) -> str | None:
    """Why this turn may not call this tool, or None if it may.

    `outside`: a person in another Claude app is asking, so someone is there.
    """
    if name in READ_TOOLS:
        return None
    if turn is not None and turn.reflection:
        return (
            "Refused: a reflection changes skills, not a site. File a task "
            "describing the change instead."
        )
    if turn is not None and turn.plan_mode:
        return (
            "Refused: this turn only plans. Describe the page and list the "
            "statements in the plan, and make them once it is approved."
        )
    if not sitestore.ready():
        return "Refused: public sites are not set up in this deployment."
    if name == PROPOSE_TOOL and not outside:
        conv = turn is not None and turn.conversation_id
        if turn is None or not turn.interactive or not conv:
            return _NO_HUMAN
    return None


def gate_for(turn: Turn | None = None) -> Any:
    """The PreToolUse hook: say no before the tool runs, with the way through.

    The tool checks again behind it, since hooks fail open.
    """

    async def gate(
        input_data: Mapping[str, Any], _tool_use_id: str | None, _context: Any
    ) -> SyncHookJSONOutput:
        name = str(input_data.get("tool_name") or "")
        if name not in TOOLS:
            return {}
        reason = refusal(turn, name)
        if reason is None:
            return {}
        if turn is not None:
            turn.guard_denials.append(name)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    return gate


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        out["is_error"] = True
    return out


def _days_since(moment: Any) -> float | None:
    if not isinstance(moment, datetime):
        return None
    return (datetime.now(UTC) - moment).total_seconds() / 86400


async def findings(name: str, *, draft: bool = True) -> list[dict[str, str]]:
    """What the checks find for one site.

    `draft` judges the newest version, which is what a tool just wrote and
    what a publish would publish. Otherwise the published one, with the
    facts only a live site has.
    """
    site = await sitestore.get(name)
    if draft or site["published_version"] is None:
        return sitecheck.check(site, await sitestore.version(name))
    activity = await sitestore.activity(name, limit=1)
    latest = await sitestore.version(name)
    ahead = latest is not None and latest["n"] != site["published_version"]
    return sitecheck.check(
        site,
        await sitestore.version(name, site["published_version"]),
        broken=await sitestore.broken_statements(name),
        opens=int(activity["totals"].get("open", {}).get("count", 0)),
        draft_days=_days_since(latest["created_at"]) if ahead and latest else None,
        published_days=_days_since(site.get("published_at")),
    )


def _found(found: list[dict[str, str]]) -> str:
    if not found:
        return "\n\nChecks: nothing found."
    return "\n\nChecks found:\n" + tablecheck.render(found)


def render_list(sites: list[dict[str, Any]]) -> str:
    if not sites:
        return "There are no sites yet."
    lines = []
    for site in sites:
        published = site["published_version"]
        latest = site["latest"]
        if latest is None:
            versions = "no page yet"
        elif published is None:
            versions = f"draft is version {latest}, nothing published"
        elif latest == published:
            versions = f"version {published} is published and is the newest"
        else:
            versions = (
                f"version {published} is published; the draft is version {latest}"
            )
        lines.append(
            f"- {site['name']} ({site['state']}): {site['title']!r}, "
            f"{site['address']}; {versions}"
        )
    return "\n".join(lines)


def render_statements(statements: Mapping[str, Mapping[str, Any]]) -> str:
    if not statements:
        return "No statements: the page can read and write nothing."
    lines = []
    for name, spec in sorted(statements.items()):
        params = ", ".join(f"{k} {v}" for k, v in (spec.get("params") or {}).items())
        touches = []
        if spec.get("reads"):
            touches.append("reads " + ", ".join(spec["reads"]))
        if spec.get("writes"):
            touches.append("writes " + ", ".join(spec["writes"]))
        lines.append(
            f"- {name} ({spec.get('kind')}; {'; '.join(touches) or 'no table'}"
            f"{'; params: ' + params if params else ''}):\n  {spec.get('source')}"
        )
    return "\n".join(lines)


def apply_edits(html: str, edits: Any) -> str:
    """`html` with each `{old, new}` applied in order. Raises TableError unless
    every `old` is in the page, as it stands at that point, exactly once."""
    if not isinstance(edits, list) or not edits:
        msg = "Give `edits`: a list of {old, new}."
        raise TableError(msg)
    if len(edits) > MAX_EDITS:
        msg = f"At most {MAX_EDITS} edits in one call; use write for a new design."
        raise TableError(msg)
    for i, edit in enumerate(edits, 1):
        old = edit.get("old") if isinstance(edit, dict) else None
        new = edit.get("new") if isinstance(edit, dict) else None
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            msg = f"Edit {i} needs `old` (not empty) and `new`, both text."
            raise TableError(msg)
        count = html.count(old)
        if count != 1:
            where = (
                "is not in the page" if count == 0 else f"is in the page {count} times"
            )
            msg = (
                f"Edit {i}: `old` {where}, so nothing was changed. Read the page "
                "and give text that appears exactly once."
            )
            raise TableError(msg)
        html = html.replace(old, new)
    return html


def proposed_event(asked: Mapping[str, Any], found: list[dict[str, str]]) -> str:
    """What the card is drawn from. The SQL is fetched when it is opened."""
    return json_event(
        publish_id=asked["publish_id"],
        site=asked["site"],
        title=asked["title"],
        version=asked["version"],
        audience=asked["audience"],
        emails=len(asked["emails"]),
        address=asked["address"],
        statements=len(asked["statements"]),
        restructure=asked["restructure_summary"],
        findings=[{"title": f["title"], "severity": f["severity"]} for f in found],
    )


def tools_for(
    turn: Turn | None, *, actor: str = "", outside: bool = False
) -> list[SdkMcpTool[Any]]:
    """The eight tools, closed over whoever is asking.

    `outside` is a chat held in another Claude app (app/outside_data.py),
    with `actor` the person signed in there. It has no turn here and no card
    can be drawn in it, so what differs is where the person is told to look:
    a request to publish waits on the site's own page either way.
    """
    if turn is not None:
        actor = turn.actor_email or turn.user_email

    async def _guarded(tool_name: str, work: Any) -> dict[str, Any]:
        try:
            # Checked again behind the hook, which fails open.
            if reason := refusal(turn, f"mcp__{SERVER}__{tool_name}", outside=outside):
                raise _RefusedError(reason)  # noqa: TRY301 - one place to answer
            return _text(await work())
        except _RefusedError as exc:
            return _text(str(exc), error=True)
        except TableError as exc:
            return _text(str(exc), error=True)
        except Exception:
            log.exception("a sites tool failed")
            return _text(_UNREACHABLE, error=True)

    def _name(args: dict[str, Any]) -> str:
        return str(args.get("name") or "").strip()

    @tool("list", _LIST_DESCRIPTION, {"type": "object", "properties": {}})
    async def list_tool(_args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            return render_list(await sitestore.list_sites())

        return await _guarded("list", work)

    @tool(
        "read",
        _READ_DESCRIPTION,
        {
            "type": "object",
            "properties": {"name": _STRING, "offset": {"type": "integer"}},
            "required": ["name"],
        },
    )
    async def read_tool(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            name = _name(args)
            site = await sitestore.get(name)
            version = await sitestore.version(name)
            if version is None:
                return f"`{name}` has no page yet. Write one."
            html = version["html"]
            offset = max(0, int(args.get("offset") or 0))
            part = html[offset : offset + READ_CHARS]
            more = (
                f"\n[{len(html) - offset - len(part)} more characters; read again "
                f"with offset {offset + len(part)}]"
                if offset + len(part) < len(html)
                else ""
            )
            return (
                f"{site['name']} ({site['state']}), draft version {version['n']}, "
                f"published version {site['published_version'] or 'none'}, "
                f"{site['address']}\n\nStatements:\n"
                f"{render_statements(version['statements'])}\n\n"
                f"Page ({len(html)} characters, from {offset}):\n{part}{more}"
                + _found(await findings(name))
            )

        return await _guarded("read", work)

    @tool(
        "create",
        _CREATE_DESCRIPTION,
        {
            "type": "object",
            "properties": {"name": _STRING, "title": _STRING, "slug": _STRING},
            "required": ["name", "title"],
        },
    )
    async def create_tool(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            site = await sitestore.create(
                _name(args),
                title=" ".join(str(args.get("title") or "").split()),
                slug=str(args.get("slug") or "").strip() or None,
                by=actor,
            )
            return (
                f"Created `{site['name']}`. Its address will be {site['address']} "
                "once a person publishes it; until then nobody outside the "
                "household can see it. Next: set its statements, then write "
                "its page."
            )

        return await _guarded("create", work)

    async def _save(name: str, note: str, **changed: Any) -> str:
        saved = await sitestore.save_version(
            name,
            by=actor,
            turn_id=turn.id if turn is not None else None,
            note=" ".join(note.split()),
            **changed,
        )
        return (
            f"Saved as draft version {saved['n']} of `{name}`. "
            + (
                _PREVIEW_OUTSIDE.format(name=name)
                if outside
                else "The person sees it in the preview beside the chat."
            )
            + " It is not published."
            + _found(await findings(name))
        )

    @tool(
        "write",
        _WRITE_DESCRIPTION,
        {
            "type": "object",
            "properties": {"name": _STRING, "html": _STRING, "note": _STRING},
            "required": ["name", "html"],
        },
    )
    async def write_tool(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            html = str(args.get("html") or "")
            if not html.strip():
                msg = "Give `html`: the whole page."
                raise TableError(msg)
            return await _save(_name(args), str(args.get("note") or ""), html=html)

        return await _guarded("write", work)

    @tool(
        "edit",
        _EDIT_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "name": _STRING,
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"old": _STRING, "new": _STRING},
                        "required": ["old", "new"],
                    },
                },
                "note": _STRING,
            },
            "required": ["name", "edits"],
        },
    )
    async def edit_tool(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            name = _name(args)
            version = await sitestore.version(name)
            if version is None:
                msg = f"`{name}` has no page yet. Use write."
                raise TableError(msg)
            html = apply_edits(version["html"], args.get("edits"))
            # Made from the draft just read, so refused if that has moved.
            return await _save(
                name, str(args.get("note") or ""), html=html, base=version["n"]
            )

        return await _guarded("edit", work)

    @tool(
        "set_statements",
        _STATEMENTS_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "name": _STRING,
                "statements": {"type": "array", "items": _STATEMENT_SCHEMA},
                "after_sql": _STRING,
                "note": _STRING,
            },
            "required": ["name", "statements"],
        },
    )
    async def statements_tool(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            name = _name(args)
            await sitestore.get(name)
            after = str(args.get("after_sql") or "")
            checked = await sitestore.check(
                sitesql.compile_all(args.get("statements")), after=after
            )
            saved = await _save(name, str(args.get("note") or ""), statements=checked)
            ahead = (
                "\n\nThese were tried as if the table change in `after_sql` had "
                "been made. It has not: the preview's data will not load until "
                "a person approves a publish that carries it. Call "
                "propose_publish with the same SQL as `restructure_sql`."
                if after.strip()
                else ""
            )
            return (
                "The database accepted every statement. What each touches, as "
                "the person will see it when asked to publish:\n"
                f"{render_statements(checked)}\n\n{saved}{ahead}"
            )

        return await _guarded("set_statements", work)

    @tool(
        "propose_publish",
        _PROPOSE_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "name": _STRING,
                "audience": {"type": "string", "enum": list(sitesql.AUDIENCES)},
                "emails": {"type": "array", "items": _STRING},
                "restructure_sql": _STRING,
                "restructure_summary": _STRING,
            },
            "required": ["name", "audience"],
        },
    )
    async def propose_tool(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            name = _name(args)
            version = await sitestore.version(name)
            if version is None:
                msg = f"`{name}` has no page yet, so there is nothing to publish."
                raise TableError(msg)
            emails = args.get("emails")
            asked = await sitestore.propose(
                name,
                version["n"],
                audience=str(args.get("audience") or ""),
                emails=emails if isinstance(emails, list) else [],
                restructure=str(args.get("restructure_sql") or ""),
                restructure_summary=str(args.get("restructure_summary") or ""),
                by=actor,
                turn_id=turn.id if turn is not None else None,
                conversation_id=turn.conversation_id if turn is not None else None,
            )
            found = await findings(name)
            if turn is not None:
                turn.append(PROPOSED_KIND, proposed_event(asked, found))
            shown = _SHOWN_OUTSIDE if outside else _SHOWN
            return shown.format(version=asked["version"], name=name) + _found(found)

        return await _guarded("propose_publish", work)

    @tool("check", _CHECK_DESCRIPTION, {"type": "object", "properties": {}})
    async def check_tool(_args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            found: list[dict[str, str]] = []
            for site in await sitestore.list_sites():
                found += await findings(site["name"], draft=False)
            if not found:
                return "Nothing found: every site check passed."
            return (
                f"{len(found)} finding(s). Each has a stable title in "
                "[brackets] to file it under, so a later pass does not file "
                "it twice.\n" + tablecheck.render(found)
            )

        return await _guarded("check", work)

    return [
        list_tool,
        read_tool,
        create_tool,
        write_tool,
        edit_tool,
        statements_tool,
        propose_tool,
        check_tool,
    ]


def server_for(turn: Turn | None) -> McpSdkServerConfig:
    """The `sites` server for one turn, which it closes over for the author."""
    return create_sdk_mcp_server(SERVER, tools=tools_for(turn))


# --- what the Sites view and the publish card are drawn from --------------------


def _and(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def plain(spec: Mapping[str, Any]) -> str:
    """What a statement does, in words, from what the database said it
    touches. Never from the statement's name, which the agent chose."""
    reads = [str(t) for t in spec.get("reads") or []]
    writes = [str(t) for t in spec.get("writes") or []]
    if spec.get("kind") != "write":
        return f"Reads {_and(reads)}" if reads else "Reads no table"
    verb = str(spec.get("sql") or spec.get("source") or "").lstrip().split(None, 1)
    did = {
        "insert": "Adds rows to",
        "update": "Changes rows in",
        "delete": "Deletes rows from",
    }.get(verb[0].lower() if verb else "", "Changes")
    also = [t for t in reads if t not in writes]
    out = f"{did} {_and(writes) or 'a table'}"
    return out + (f", and reads {_and(also)}" if also else "")


def _statements(statements: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "kind": spec.get("kind"),
            "sql": spec.get("source"),
            "params": spec.get("params") or {},
            "visitor": bool(spec.get("visitor")),
            "reads": spec.get("reads") or [],
            "writes": spec.get("writes") or [],
            "does": plain(spec),
        }
        for name, spec in sorted(statements.items())
    ]


def _iso(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}


_SITE_FIELDS = (
    "name",
    "title",
    "state",
    "address",
    "audience",
    "allowed_emails",
    "published_version",
    "published_at",
    "latest",
    "slug_chosen",
    "updated_at",
)


def _summary(site: Mapping[str, Any]) -> dict[str, Any]:
    return _iso({key: site.get(key) for key in _SITE_FIELDS})


async def overview() -> list[dict[str, Any]]:
    return [_summary(site) for site in await sitestore.list_sites()]


async def proposal_view(publish_id: str) -> dict[str, Any]:
    """A request to publish, as the card shows it: read from the store now."""
    asked = await sitestore.proposal(publish_id)
    site = await sitestore.get(asked["site"])
    version = await sitestore.version(asked["site"], asked["version"])
    # As it would be published: a chosen address is guessable for `link`
    # and not for named emails, whatever the site is today.
    found = sitecheck.check({**site, "audience": asked["audience"]}, version)
    statements = (version or {}).get("statements") or {}
    return {
        "publish_id": asked["publish_id"],
        "site": asked["site"],
        "title": asked["title"],
        "address": asked["address"],
        "version": asked["version"],
        "audience": asked["audience"],
        "emails": asked["emails"],
        "restructure": asked["restructure"],
        "restructure_summary": asked["restructure_summary"],
        "proposed_by": asked["proposed_by"],
        "created_at": asked["created_at"].isoformat(),
        "decision": asked["decision"],
        "decided_by": asked["decided_by"],
        "statements": _statements(statements),
        "findings": found,
        "first_time": site["published_version"] is None,
    }


async def detail(name: str) -> dict[str, Any]:
    """Everything a site's page shows. Each part that could not be read is
    None, never empty: "no one has opened it" must not be a guess."""
    site = await sitestore.get(name)
    draft = await sitestore.version(name)
    published = (
        await sitestore.version(name, site["published_version"])
        if site["published_version"] is not None
        else None
    )
    found: list[dict[str, str]] | None
    try:
        found = await findings(name)
        if published is not None:
            seen = {f["title"] for f in found}
            found += [
                f for f in await findings(name, draft=False) if f["title"] not in seen
            ]
    except Exception:
        log.exception("could not run the checks for site %s", name)
        found = None
    activity: dict[str, Any] | None
    try:
        raw = await sitestore.activity(name)
        activity = {
            "totals": raw["totals"],
            "people": [_iso(person) for person in raw["people"]],
        }
    except Exception:
        log.exception("could not read who opened site %s", name)
        activity = None
    draft_statements = (draft or {}).get("statements") or {}
    live_statements = (published or {}).get("statements") or {}
    return {
        "site": _summary(site),
        "draft": None
        if draft is None
        else {
            "version": draft["n"],
            "note": draft.get("note") or "",
            "created_at": draft["created_at"].isoformat(),
            "statements": _statements(draft_statements),
            "has_page": bool(draft["html"].strip()),
        },
        "published_statements": None
        if published is None
        else _statements(live_statements),
        "ahead": draft is not None and draft["n"] != site["published_version"],
        "pending": await sitestore.pending(name),
        "versions": [_iso(v) for v in await sitestore.versions(name)],
        "checks": None if found is None else sitecheck.by_code(found),
        "activity": activity,
    }


assert frozenset(DRAFT_TOOLS) == interact.SITE_DRAFT_TOOLS  # noqa: S101 - one list, two homes
assert sitesql.SITE_NAME.pattern == interact.SITE_NAME.pattern  # noqa: S101
