#!/usr/bin/env python3
"""PostToolUse hook: tell Claude a pull request was just opened.

Wired in .claude/settings.json for Bash and for any GitHub MCP server's
create-pull-request tool. When the tool call created a PR and its output names
the PR's URL, this adds context saying so and naming the pr-review skill, so
the session that opened the PR reviews it. Every other call gets `{}`.

"Created" is judged from the command, not from a URL in the output, because
`gh pr view` prints the same URL. Recognised: `gh pr create`, and
`gh api .../pulls` with a `title` field (the REST create call this repo's
cloud sessions use, since porcelain `gh pr` is refused there).

If `config.json` says CI owns new-PR reviews, the context says that instead,
so the PR is not reviewed twice.

Fails open, as every hook in this repo does: on any error it prints `{}`.
The context is written as statements of fact rather than orders, as the hooks
documentation advises, since imperative "system" text reads as an injection.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

CONFIG = Path(__file__).resolve().parent.parent / "config.json"
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_GH_PR_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
_GH_API = re.compile(r"\bgh\s+api\b")
_PULLS_ENDPOINT = re.compile(r"repos/[^\s'\"]+/pulls(?=$|[\s'\"?])")
_TITLE_FIELD = re.compile(r"(?:-[fF]|--field|--raw-field)\s*['\"]?title=")


def created_pr(
    tool_name: str, tool_input: Any, tool_response: Any
) -> tuple[str, int, str] | None:
    """(repo, number, url) if this tool call opened a pull request."""
    if tool_name == "Bash":
        cmd = (
            (tool_input or {}).get("command", "")
            if isinstance(tool_input, dict)
            else ""
        )
        creating = bool(_GH_PR_CREATE.search(cmd)) or bool(
            _GH_API.search(cmd)
            and _PULLS_ENDPOINT.search(cmd)
            and _TITLE_FIELD.search(cmd)
        )
        if isinstance(tool_response, dict):
            output = str(tool_response.get("stdout", ""))
        else:
            output = str(tool_response or "")
    elif "create_pull_request" in tool_name:
        creating = True
        output = (
            json.dumps(tool_response)
            if not isinstance(tool_response, str)
            else tool_response
        )
    else:
        return None
    if not creating:
        return None
    match = PR_URL.search(output)
    if not match:
        return None
    return match.group(1), int(match.group(2)), match.group(0)


def ci_owns_reviews() -> bool:
    try:
        return bool(json.loads(CONFIG.read_text(encoding="utf-8")).get("ci_enabled"))
    except (OSError, ValueError):
        return False


def context_for(repo: str, number: int, url: str, *, ci: bool) -> str:
    if ci:
        return (
            f"Pull request {repo}#{number} was just opened ({url}). In this "
            "repository the pr-review GitHub workflow reviews newly opened "
            "PRs (.claude/skills/pr-review/config.json has ci_enabled: true), "
            "so this session does not need to review it unless asked."
        )
    return (
        f"Pull request {repo}#{number} was just opened ({url}). This "
        "repository reviews every newly opened PR with its pr-review skill "
        "(.claude/skills/pr-review/SKILL.md): independent finder and verifier "
        "subagents, with the verified findings posted to the PR. No pr-review "
        f"has run on this PR yet; `/pr-review {number}` runs it."
    )


def main() -> None:
    try:
        event = json.load(sys.stdin)
        found = created_pr(
            event.get("tool_name", ""),
            event.get("tool_input"),
            event.get("tool_response"),
        )
        if not found:
            print("{}")
            return
        repo, number, url = found
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": context_for(
                            repo, number, url, ci=ci_owns_reviews()
                        ),
                    }
                }
            )
        )
    except Exception:  # noqa: BLE001 - a hook that raised would break the session
        print("{}")


if __name__ == "__main__":
    main()
