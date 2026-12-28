"""The work ledger as tools: `mcp__tasks__add`, `list`, `update` and `note`.

This replaces `Bash(bd:*)`, which was the agent's only pre-approved shell and
existed to admit one binary (docs/decisions/0024). The tables and every query
live in app/kb.py, beside the pool they run on; this file is only the surface:
four in-process SDK MCP tools, built the way `mcp__wiki__search` and
`mcp__ask__ask_user` are, and a small command line for reaching the same
functions from a laptop through `scripts/fly.sh run`.

Built per turn, because a task records who filed it and the tool has to close
over that. All four are allowlisted by name in app/agent.py, and none of them
can reach the wiki: a filing is not inside any savepoint, exactly as a bead
never was.

A failed write is said, not logged and dropped. Every tool answers a ledger it
could not reach with `is_error` and an instruction to tell the person, since a
reply that says "filed" over a write that timed out is the silence this change
exists to end.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from . import kb

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from claude_agent_sdk import McpSdkServerConfig

    from .turns import Turn

SERVER = "tasks"
TOOLS = tuple(f"mcp__{SERVER}__{name}" for name in ("add", "list", "update", "note"))
# The tools whose call means "this reached the ledger" - what the deferred-work
# Stop guard accepts as filing (app/guards.py). `list` only reads.
FILING_TOOLS = frozenset(t for t in TOOLS if not t.endswith("__list"))

_UNREACHABLE = (
    "The task ledger could not be reached, so nothing was {what}. Do not say it "
    "was. Tell the person, in your reply, what you meant to record, so it "
    "survives in the conversation at least."
)

_STATUS_HELP = (
    "`open` is work someone can pick up; `in_progress` is claimed; `deferred` "
    "is kept out of the ready list (evidence, ideas about the app, anything not "
    "for the next session to claim); `closed` is done."
)

_ADD_DESCRIPTION = (
    "File durable work in the household's task ledger - anything you notice, "
    "mention or are told about that you are not doing right now. Write the "
    "description for someone with no memory of this conversation: what is "
    "wrong, where, and how you would fix it. Returns the new id. Use "
    "`blocked_by` for work that cannot start until another task is closed. "
    "Something about the app itself rather than the wiki gets the label "
    "`image` and status `deferred`."
)

_LIST_DESCRIPTION = (
    "Read the task ledger. With `ready: true`, only open tasks no open task "
    "blocks - what can be worked on now. With `id`, one task in full, with its "
    "notes and what blocks it. Otherwise filter by `label` and `status`; closed "
    "tasks are left out unless `include_closed` is true. One line per task, or "
    "each description too with `full: true`."
)

_UPDATE_DESCRIPTION = (
    "Change one task: its status (claim it with `in_progress`, finish it with "
    "`closed` and a `reason`), priority, title or description, or what blocks "
    f"it. {_STATUS_HELP}"
)

_NOTE_DESCRIPTION = (
    "Append a note to an existing task - new evidence, a decision, progress. "
    "Notes are never overwritten."
)


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["is_error"] = True
    return result


def _ids(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return ()
    return tuple(str(v).strip() for v in value if str(v).strip())


def _priority(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def render_task_line(task: Mapping[str, Any]) -> str:
    """One task as one line: what `list` returns for each."""
    labels = f" [{', '.join(task['labels'])}]" if task.get("labels") else ""
    blocked = (
        f" (blocked by {task['dependency_count']})"
        if task.get("dependency_count")
        else ""
    )
    return (
        f"{task['id']}  P{task.get('priority', 2)}  {task.get('status')}"
        f"{blocked}  {task.get('title')}{labels}"
    )


def render_task(task: Mapping[str, Any]) -> str:
    """One task in full, for `list` with an `id`."""
    lines = [render_task_line(task), ""]
    if task.get("description"):
        lines += [str(task["description"]).rstrip(), ""]
    if task.get("close_reason"):
        lines += [f"Closed: {task['close_reason']}", ""]
    if task.get("blocked_by"):
        lines.append(
            "Blocked by: "
            + ", ".join(
                f"{b['id']} ({b['status'] or 'unknown'})" for b in task["blocked_by"]
            )
        )
    if task.get("blocks"):
        lines.append("Blocks: " + ", ".join(task["blocks"]))
    for note in task.get("notes") or []:
        lines += ["", f"Note ({note.get('author') or 'unknown'}, {note.get('at')}):"]
        lines.append(str(note.get("body") or ""))
    return "\n".join(lines).rstrip()


async def add(filed_by: str, args: Mapping[str, Any]) -> dict[str, Any]:
    title = str(args.get("title") or "").strip()
    if not title:
        return _text("A task needs a title.", error=True)
    status = str(args.get("status") or "open")
    if status not in kb.TASK_STATUSES:
        return _text(f"Unknown status {status!r}. {_STATUS_HELP}", error=True)
    priority = _priority(args.get("priority"))
    task_id = await kb.create_bead(
        filed_by,
        title,
        description=str(args.get("description") or ""),
        priority=2 if priority is None else priority,
        labels=_ids(args.get("labels")),
        status=status,
        blocked_by=_ids(args.get("blocked_by")),
    )
    if task_id is None:
        return _text(_UNREACHABLE.format(what="filed"), error=True)
    return _text(f"Filed {task_id} ({status}): {title}")


async def list_tasks(args: Mapping[str, Any]) -> dict[str, Any]:
    if task_id := str(args.get("id") or "").strip():
        try:
            task = await kb.get_task(task_id)
        except Exception:  # noqa: BLE001 - said to the agent, not raised into the CLI
            return _text(_UNREACHABLE.format(what="read"), error=True)
        if task is None:
            return _text(f"No task {task_id}.", error=True)
        return _text(render_task(task))
    status = args.get("status") or None
    if status is not None and status not in kb.TASK_STATUSES:
        return _text(f"Unknown status {status!r}. {_STATUS_HELP}", error=True)
    tasks = await kb.list_beads(
        label=args.get("label") or None,
        status=status,
        include_closed=bool(args.get("include_closed")),
        ready=bool(args.get("ready")),
    )
    if tasks is None:
        return _text(_UNREACHABLE.format(what="read"), error=True)
    if not tasks:
        return _text("No tasks match.")
    if args.get("full"):
        return _text("\n\n---\n\n".join(render_task(t) for t in tasks))
    return _text("\n".join(render_task_line(t) for t in tasks))


async def update(args: Mapping[str, Any]) -> dict[str, Any]:
    task_id = str(args.get("id") or "").strip()
    if not task_id:
        return _text("Say which task: `id`.", error=True)
    status = args.get("status") or None
    if status is not None and status not in kb.TASK_STATUSES:
        return _text(f"Unknown status {status!r}. {_STATUS_HELP}", error=True)
    found = await kb.update_task(
        task_id,
        status=status,
        priority=_priority(args.get("priority")),
        title=args.get("title") or None,
        description=args.get("description") or None,
        reason=args.get("reason") or None,
        blocked_by=_ids(args.get("blocked_by")),
        unblocked_by=_ids(args.get("unblock")),
    )
    if found is None:
        return _text(_UNREACHABLE.format(what="changed"), error=True)
    if not found:
        return _text(f"No task {task_id}.", error=True)
    return _text(f"Updated {task_id}.")


async def note(author: str, args: Mapping[str, Any]) -> dict[str, Any]:
    task_id = str(args.get("id") or "").strip()
    text = str(args.get("text") or "").strip()
    if not task_id or not text:
        return _text("A note needs an `id` and some `text`.", error=True)
    if not await kb.note_bead(author, task_id, text):
        return _text(
            f"Nothing was noted: there is no task {task_id}, or the ledger could "
            "not be reached. Check the id with mcp__tasks__list; if it is right, "
            "tell the person what you meant to record.",
            error=True,
        )
    return _text(f"Noted on {task_id}.")


_IDS_SCHEMA = {"type": "array", "items": {"type": "string"}}
_STATUS_SCHEMA = {"type": "string", "enum": list(kb.TASK_STATUSES)}
_PRIORITY_SCHEMA = {
    "type": "integer",
    "description": "0 (most urgent) to 4. Default 2.",
}


def tasks_server_for(user_slug: str, turn: Turn | None = None) -> McpSdkServerConfig:
    """Build the in-process `tasks` server for one turn's filer."""
    filed_by = user_slug
    del turn  # the filer is all a task needs to know about its turn

    @tool(
        "add",
        _ADD_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short and specific."},
                "description": {"type": "string"},
                "priority": _PRIORITY_SCHEMA,
                "labels": _IDS_SCHEMA,
                "status": _STATUS_SCHEMA,
                "blocked_by": {**_IDS_SCHEMA, "description": "Ids that block it."},
            },
            "required": ["title", "description"],
        },
    )
    async def add_tool(args: dict[str, Any]) -> dict[str, Any]:
        return await add(filed_by, args)

    @tool(
        "list",
        _LIST_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "ready": {"type": "boolean"},
                "id": {"type": "string"},
                "label": {"type": "string"},
                "status": _STATUS_SCHEMA,
                "include_closed": {"type": "boolean"},
                "full": {"type": "boolean"},
            },
        },
    )
    async def list_tool(args: dict[str, Any]) -> dict[str, Any]:
        return await list_tasks(args)

    @tool(
        "update",
        _UPDATE_DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "status": _STATUS_SCHEMA,
                "priority": _PRIORITY_SCHEMA,
                "title": {"type": "string"},
                "description": {"type": "string"},
                "reason": {"type": "string", "description": "Why it was closed."},
                "blocked_by": {**_IDS_SCHEMA, "description": "Blockers to add."},
                "unblock": {**_IDS_SCHEMA, "description": "Blockers to remove."},
            },
            "required": ["id"],
        },
    )
    async def update_tool(args: dict[str, Any]) -> dict[str, Any]:
        return await update(args)

    @tool(
        "note",
        _NOTE_DESCRIPTION,
        {
            "type": "object",
            "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["id", "text"],
        },
    )
    async def note_tool(args: dict[str, Any]) -> dict[str, Any]:
        return await note(filed_by, args)

    return create_sdk_mcp_server(
        SERVER, tools=[add_tool, list_tool, update_tool, note_tool]
    )


# --- the command line ---------------------------------------------------------
#
# The ledger used to be reachable from a laptop as `scripts/fly.sh bd ...`. It
# is a table now, and these are the two things that path was used for: the
# pull of image-labelled tasks into this repository's own `img` ledger
# (scripts/beads-pull.sh), which reads, and the laptop's route for filing wiki
# work where the household agent will see it (scripts/kb_guard_hook.py), which
# writes. `export` prints bd-import-compatible JSONL, so the repo side still
# imports through `bd` and keeps its stale-skip.


def _export_notes(notes: Sequence[Mapping[str, Any]]) -> str:
    """bd has one `notes` text field; the table has rows. Oldest first."""
    return "\n\n".join(
        f"[{n['at'][:10]} {n.get('author') or 'unknown'}] {n['body']}" for n in notes
    )


def _export_line(
    task: Mapping[str, Any], notes: Sequence[Mapping[str, Any]] = ()
) -> str:
    row = {
        "id": task["id"],
        "title": task["title"],
        "description": task.get("description") or "",
        "status": task["status"],
        "priority": task["priority"],
        "issue_type": task.get("issue_type") or "task",
        "labels": task.get("labels") or [],
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
    }
    # The key is what carries prod's evidence and the shipped note to the
    # repo (review of #70). It is left out when there are none only to keep
    # the line short: `bd import` reads a missing key and an empty one alike,
    # so a newer prod row replaces the repo copy's notes either way - the
    # whole-row "a prod-side edit made after a local one wins" of CLAUDE.md.
    if notes:
        row["notes"] = _export_notes(notes)
    if task.get("closed_at"):
        row["closed_at"] = task["closed_at"]
        row["close_reason"] = task.get("close_reason") or ""
    return json.dumps(row)


async def _cli(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.tasks")
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export", help="print tasks as bd-compatible JSONL")
    export.add_argument("--label")
    filing = sub.add_parser("add", help="file one task")
    filing.add_argument("--title", required=True)
    filing.add_argument("--description", default="")
    filing.add_argument("--priority", type=int, default=2)
    filing.add_argument("--label", action="append", default=[])
    filing.add_argument("--status", default="open", choices=kb.TASK_STATUSES)
    filing.add_argument("--by", default="laptop")
    change = sub.add_parser("update", help="change one task")
    change.add_argument("id")
    change.add_argument("--status", choices=kb.TASK_STATUSES)
    change.add_argument("--priority", type=int)
    change.add_argument("--reason")
    change.add_argument("--add-label", action="append", default=[])
    noting = sub.add_parser("note", help="append a note to one task")
    noting.add_argument("id")
    noting.add_argument("text")
    noting.add_argument("--by", default="laptop")
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            tasks = await kb.list_beads(label=args.label, include_closed=True)
            if tasks is None:
                print("the task ledger could not be reached", file=sys.stderr)  # noqa: T201
                return 1
            try:
                notes = await kb.notes_by_task([t["id"] for t in tasks])
            except Exception as exc:  # noqa: BLE001 - say so, export nothing partial
                print(f"could not read task notes: {exc}", file=sys.stderr)  # noqa: T201
                return 1
            for task in tasks:
                print(_export_line(task, notes.get(task["id"], ())))  # noqa: T201
            return 0
        if args.command in {"update", "note"}:
            if args.command == "update":
                done = await kb.update_task(
                    args.id,
                    status=args.status,
                    priority=args.priority,
                    reason=args.reason,
                    add_labels=tuple(args.add_label),
                )
            else:
                done = await kb.note_bead(args.by, args.id, args.text)
            if not done:
                print(  # noqa: T201
                    f"{args.id}: not changed (no such task, or unreachable)",
                    file=sys.stderr,
                )
                return 1
            print(args.id)  # noqa: T201
            return 0
        await kb.refresh_ledger_prefixes()
        task_id = await kb.create_bead(
            args.by,
            args.title,
            description=args.description,
            priority=args.priority,
            labels=tuple(args.label),
            status=args.status,
        )
        if task_id is None:
            print("nothing was filed: the ledger could not be reached", file=sys.stderr)  # noqa: T201
            return 1
        print(task_id)  # noqa: T201
        return 0
    finally:
        await kb.close_pool()


if __name__ == "__main__":
    sys.exit(asyncio.run(_cli(sys.argv[1:])))
