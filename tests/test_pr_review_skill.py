"""The pr-review skill's scripts, hook wiring and file contracts.

The skill's procedure runs as agents and cannot be unit-tested, but the
parts that decide what reaches GitHub are plain code: which lines a comment
may anchor to, where each finding is placed, the marker the retro reads
back, and whether a tool call opened a pull request. Those are pinned here,
because each one fails silently - a bad anchor 422s the whole review, a
missing marker makes a comment invisible to the retro, and a hook that never
fires reviews nothing.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / ".claude" / "skills" / "pr-review"
SCRIPTS = SKILL / "scripts"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


post = _load("post_review")
harvest = _load("harvest")
hook = _load("pr_opened_hook")

HEAD = "a" * 40


# --- anchoring ---------------------------------------------------------------

PATCH = """\
@@ -10,4 +10,5 @@ def f():
 context ten
-removed
+added eleven
+added twelve
 context thirteen
\\ No newline at end of file
@@ -40,2 +41,2 @@
-gone
+back at forty-one
 context forty-two"""


def test_only_added_and_context_lines_are_commentable():
    assert post.commentable_lines(PATCH) == {10, 11, 12, 13, 41, 42}


def test_a_file_without_a_patch_has_no_commentable_lines():
    assert post.commentable_lines(None) == set()


# --- the marker --------------------------------------------------------------


def test_a_marker_round_trips_even_with_a_double_hyphen_in_it():
    meta = {"kind": "finding", "run": "39-abc", "title": "a -- b", "n": -1}
    text = post.marker(meta)

    inner = text.removeprefix("<!--").removesuffix("-->")
    assert "--" not in inner  # an HTML comment ends at the first --
    assert post.parse_marker(f"prose\n\n{text}\n\nmore") == meta


def test_text_without_a_marker_parses_as_none():
    assert post.parse_marker("just a comment") is None
    assert post.parse_marker(None) is None


# --- placement ---------------------------------------------------------------


def _finding(fid: str, **kw) -> dict:
    base = {
        "id": fid,
        "dimension": "correctness",
        "file": "app/kb.py",
        "line": 11,
        "severity": "important",
        "title": f"title {fid}",
        "failure_scenario": f"scenario {fid}",
        "evidence": "app/kb.py:11",
        "confidence": 90,
        "verdict": "CONFIRMED",
        "verdict_reason": f"reason {fid}",
    }
    return base | kw


def _run(*findings: dict, mode: str = "subagent") -> dict:
    run = {
        "repo": "o/r",
        "pr": 39,
        "head_sha": HEAD,
        "mode": mode,
        "dimensions": ["correctness", "async-lifecycle"],
        "findings": list(findings),
        "run_id": "39-aaaaaaa-test",
        "skill_rev": "abc1234",
    }
    post.validate(run)
    return run


COMMENTABLE = {"app/kb.py": {10, 11, 12}}


def test_each_finding_lands_where_its_verdict_and_anchor_allow():
    run = _run(
        _finding("F1"),
        _finding("F2", line=500),
        _finding("F3", verdict="PLAUSIBLE"),
        _finding("F4", verdict="REFUTED"),
        _finding("F5", severity="pre_existing"),
        _finding("F6", file="app/other.py"),
    )

    inline, rest = post.place(run, COMMENTABLE)

    assert [f["id"] for f in inline] == ["F1"]
    assert {k: [f["id"] for f in v] for k, v in rest.items()} == {
        "unanchored": ["F2", "F6"],
        "plausible": ["F3"],
        "pre_existing": ["F5"],
        "refuted": ["F4"],
    }


def test_the_payload_is_one_comment_only_review_with_marked_bodies():
    run = _run(_finding("F1"), _finding("F4", verdict="REFUTED"))

    body = post.payload(run, COMMENTABLE)

    assert body["event"] == "COMMENT"  # never approves, never blocks
    assert body["commit_id"] == HEAD
    [comment] = body["comments"]
    assert (comment["path"], comment["line"], comment["side"]) == (
        "app/kb.py",
        11,
        "RIGHT",
    )
    meta = post.parse_marker(comment["body"])
    assert meta is not None
    assert (meta["kind"], meta["finding"], meta["verdict"]) == (
        "finding",
        "F1",
        "CONFIRMED",
    )
    assert post.GRADE in comment["body"]
    summary = post.parse_marker(body["body"])
    assert summary is not None
    assert summary["kind"] == "summary"
    assert summary["head_sha"] == HEAD
    assert summary["counts"] == {
        "inline": 1,
        "unanchored": 0,
        "plausible": 0,
        "pre_existing": 0,
        "refuted": 1,
        "found": 2,
    }
    # The refuted finding is kept for the retro, folded away.
    assert "Dropped by the verifier (1)" in body["body"]
    assert "title F4" in body["body"]


def test_every_body_ends_with_the_footer():
    run = _run(_finding("F1"))
    body = post.payload(run, COMMENTABLE)

    assert body["body"].endswith(post.FOOTER)
    assert all(c["body"].endswith(post.FOOTER) for c in body["comments"])


def test_an_inline_run_says_its_finders_were_not_independent():
    body = post.payload(_run(mode="inline"), COMMENTABLE)["body"]

    assert "not independent" in body
    assert "No defects found." in body


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"severity": "blocker"}, "severity"),
        ({"verdict": "MAYBE"}, "verdict"),
        ({"title": ""}, "title"),
    ],
)
def test_a_malformed_finding_is_refused_before_anything_is_posted(change, message):
    with pytest.raises(ValueError, match=message):
        _run(_finding("F1", **change))


def test_duplicate_finding_ids_are_refused():
    with pytest.raises(ValueError, match="twice"):
        _run(_finding("F1"), _finding("F1"))


def test_an_unknown_mode_is_refused():
    with pytest.raises(ValueError, match="mode"):
        _run(mode="vibes")


# --- the PR-opened hook ------------------------------------------------------

URL = "https://github.com/o/r/pull/39"


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title t --body b",
        "gh api repos/o/r/pulls -f title='x' -f head=b -f base=main --jq .html_url",
        "cd /x && gh api repos/o/r/pulls -F title=x -F body=@pr.md",
    ],
)
def test_a_command_that_opens_a_pr_is_announced(command):
    found = hook.created_pr("Bash", {"command": command}, {"stdout": f"{URL}\n"})

    assert found == ("o/r", 39, URL)


@pytest.mark.parametrize(
    "command",
    [
        "gh pr view 39",
        "gh api repos/o/r/pulls/39 --jq .html_url",
        "gh api repos/o/r/pulls/39/reviews -f body=x",
        "gh api 'repos/o/r/pulls?state=open' --jq '.[].html_url'",
    ],
)
def test_a_command_that_only_mentions_a_pr_is_not(command):
    assert hook.created_pr("Bash", {"command": command}, {"stdout": URL}) is None


def test_a_create_that_failed_is_not_announced():
    command = "gh api repos/o/r/pulls -f title=x"
    out = {"stdout": "", "stderr": "Validation Failed"}

    assert hook.created_pr("Bash", {"command": command}, out) is None


def test_an_mcp_create_pull_request_tool_is_announced():
    response = [{"type": "text", "text": json.dumps({"html_url": URL})}]

    found = hook.created_pr("mcp__github__create_pull_request", {}, response)

    assert found == ("o/r", 39, URL)


def test_the_announcement_names_whoever_owns_the_review():
    assert "/pr-review 39" in hook.context_for("o/r", 39, URL, ci=False)
    assert "workflow" in hook.context_for("o/r", 39, URL, ci=True)


def _run_hook(stdin: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "pr_opened_hook.py")],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return json.loads(proc.stdout)


def test_the_hook_speaks_the_posttooluse_protocol():
    event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "gh pr create --fill"},
        "tool_response": {"stdout": URL, "stderr": ""},
    }

    out = _run_hook(json.dumps(event))

    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "o/r#39" in out["hookSpecificOutput"]["additionalContext"]


def test_the_hook_fails_open_on_garbage():
    assert _run_hook("not json") == {}


def test_the_shipped_config_leaves_reviews_to_the_session():
    """Flipping this without a key secret would review nothing, quietly."""
    assert json.loads((SKILL / "config.json").read_text())["ci_enabled"] is False


# --- harvesting --------------------------------------------------------------


def test_harvest_reads_grades_replies_and_outdated_back():
    run = _run(_finding("F1"), _finding("F4", verdict="REFUTED"))
    body = post.payload(run, COMMENTABLE)
    pr = {"number": 39, "merged_at": "2026-12-11T00:00:00Z"}
    reviews = [{"body": body["body"], "html_url": "u"}, {"body": "LGTM"}]
    comments = [
        {
            "id": 1,
            "path": "app/kb.py",
            "line": 11,
            "position": None,
            "body": body["comments"][0]["body"],
            "reactions": {"+1": 0, "-1": 1},
        },
        {"id": 2, "in_reply_to_id": 1, "user": {"login": "b"}, "body": "fp: locked"},
        {"id": 3, "body": "an unrelated human comment", "position": 4},
    ]

    summaries, findings = harvest.collect(pr, reviews, comments)

    [summary] = summaries
    assert summary["counts"]["refuted"] == 1
    [finding] = findings
    assert finding["finding"] == "F1"
    assert finding["thumbs_down"] == 1
    assert finding["replies"] == [{"author": "b", "body": "fp: locked"}]
    assert finding["outdated"] is True
    assert finding["graded"] is True
    assert finding["pr_merged"] is True
    assert "| correctness | 1 | 0 | 1 | 1 | 1 | 0 |" in harvest.table(findings)


# --- file contracts ----------------------------------------------------------


def _frontmatter(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} has no frontmatter"
    return text.split("---\n", 2)[1]


def test_the_skill_description_fits_the_listing():
    """Past 1,536 characters the listing truncates it, and with it the triggers."""
    front = _frontmatter(SKILL / "SKILL.md")
    description = front.split("description:", 1)[1].split("argument-hint:", 1)[0]

    assert "name: pr-review" in front
    assert len(" ".join(description.split())) < 1536


@pytest.mark.parametrize("agent", ["pr-review-finder", "pr-review-verifier"])
def test_each_reviewer_agent_is_loadable_and_read_only(agent):
    front = _frontmatter(ROOT / ".claude" / "agents" / f"{agent}.md")

    assert f"name: {agent}" in front
    assert "description:" in front
    disallowed = front.split("disallowedTools:", 1)[1].splitlines()[0]
    for tool in ("Write", "Edit", "Agent"):
        assert tool in disallowed


def test_the_hook_is_wired_to_a_script_that_exists():
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    commands = [
        h["command"]
        for group in settings["hooks"]["PostToolUse"]
        for h in group["hooks"]
    ]

    assert commands
    for command in commands:
        rel = command.split("${CLAUDE_PROJECT_DIR}/", 1)[1].rstrip('"')
        assert (ROOT / rel).is_file()
