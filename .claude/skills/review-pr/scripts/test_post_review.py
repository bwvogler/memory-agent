#!/usr/bin/env python3
"""Tests for post_review.py's offline logic: no network, no gh.

    python3 .claude/skills/review-pr/scripts/test_post_review.py

Runs standalone under a bare python3, and in the repo's fast tier through
tests/test_post_review.py, which loads this file by path. What it pins is the
one thing a reviewer cannot see for itself: which lines GitHub will take a comment on, and that a finding which
cannot be inline is moved to the body rather than lost.
"""

# ruff: noqa: PT009
# unittest's assert methods on purpose: like the script, this runs under a bare
# stdlib python3 with no .venv, and outside tests/ the repo's config has no
# S101 exemption for the plain `assert` that PT009 would have us write.

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import post_review as pr

SHA = "a" * 40
REPO = "octo/demo"

# One diff with every shape the parser has to survive. Line numbers matter:
# the assertions below name them.
DIFF = """\
diff --git a/app/core.py b/app/core.py
index 1111111..2222222 100644
--- a/app/core.py
+++ b/app/core.py
@@ -10,7 +10,8 @@ def first():
 ctx10
 ctx11
-old12
--- sql comment that was deleted
+new12
+new13
+++ added line that starts with two pluses
 ctx14
 ctx15
 ctx16
@@ -40,3 +41,4 @@ def second():
 ctx41
+new42
 ctx43
 ctx44
diff --git a/old/name.py b/new/name.py
similarity index 90%
rename from old/name.py
rename to new/name.py
index 3333333..4444444 100644
--- a/old/name.py
+++ b/new/name.py
@@ -1,2 +1,2 @@
-was
+now
 same
diff --git a/moved/only_a.py b/moved/only_b.py
similarity index 100%
rename from moved/only_a.py
rename to moved/only_b.py
diff --git a/img/logo.png b/img/logo.png
new file mode 100644
index 0000000..5555555
Binary files /dev/null and b/img/logo.png differ
diff --git a/notes.txt b/notes.txt
new file mode 100644
index 0000000..6666666
--- /dev/null
+++ b/notes.txt
@@ -0,0 +1,2 @@
+one
+two
\\ No newline at end of file
diff --git a/gone.py b/gone.py
deleted file mode 100644
index 7777777..0000000
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-bye1
-bye2
diff --git a/tail.txt b/tail.txt
index aaaaaaa..bbbbbbb 100644
--- a/tail.txt
+++ b/tail.txt
@@ -1,2 +1,2 @@
 keep
-old
\\ No newline at end of file
+new
\\ No newline at end of file
diff --git "a/docs/caf\\303\\251 menu.md" "b/docs/caf\\303\\251 menu.md"
index 8888888..9999999 100644
--- "a/docs/caf\\303\\251 menu.md"\t
+++ "b/docs/caf\\303\\251 menu.md"\t
@@ -1 +1 @@
-tea
+coffee
"""


def finding(**over: object) -> dict:
    base = {
        "id": "F1",
        "severity": "medium",
        "confidence": "confirmed",
        "title": "A defect.",
        "body": "When X happens, Y is lost.",
    }
    return base | over


def review(*findings: dict, **over: object) -> dict:
    base = {
        "pr": 7,
        "head_sha": SHA,
        "verdict": "Two things to fix.",
        "findings": list(findings),
        "clean": ["auth on the new route"],
        "not_checked": ["the container tier"],
    }
    return base | over


def ours(path: str, line: int | None, **over: object) -> dict:
    body = "**[high - confirmed]** Earlier." + pr.FOOTER
    base = {"path": path, "line": line, "side": "RIGHT", "body": body, "html_url": "U"}
    return base | over


class DiffParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.files = pr.parse_diff(DIFF)

    def why(self, path: str, line: int, start: int | None = None, side: str = "RIGHT"):
        return pr.anchor_problem(self.files, path, line, start, side)

    def test_every_file_is_found_under_its_path_at_head(self) -> None:
        self.assertEqual(
            sorted(self.files),
            sorted(
                [
                    "app/core.py",
                    "new/name.py",
                    "moved/only_b.py",
                    "img/logo.png",
                    "notes.txt",
                    "gone.py",
                    "tail.txt",
                    "docs/café menu.md",
                ]
            ),
        )

    def test_added_and_context_lines_take_a_comment_on_the_right(self) -> None:
        for line in (12, 13, 14, 10, 17, 42, 44):
            self.assertEqual(self.why("app/core.py", line), "", line)

    def test_a_line_between_hunks_does_not_and_says_which_do(self) -> None:
        self.assertEqual(self.why("app/core.py", 30), "line 30 is not in the diff")
        self.assertEqual(
            pr.commentable(self.files, "app/core.py", "RIGHT"), "10-17, 41-44"
        )
        self.assertEqual(pr.commentable(self.files, "app/core.py", "LEFT"), "12-13")
        self.assertEqual(pr.commentable(self.files, "img/logo.png", "RIGHT"), "none")

    def test_a_deleted_line_is_left_only_at_its_old_number(self) -> None:
        self.assertEqual(self.why("app/core.py", 12, side="LEFT"), "")
        self.assertEqual(self.why("app/core.py", 13, side="LEFT"), "")
        self.assertIn(
            "not a line the PR deletes", self.why("app/core.py", 14, side="LEFT")
        )

    def test_content_that_looks_like_a_file_header_is_content(self) -> None:
        hunk = self.files["app/core.py"].hunks[0]
        self.assertEqual(hunk.left[13], "-- sql comment that was deleted")
        self.assertEqual(hunk.right[14], "++ added line that starts with two pluses")
        self.assertEqual(len(self.files["app/core.py"].hunks), 2)

    def test_a_range_must_sit_inside_one_hunk(self) -> None:
        self.assertEqual(self.why("app/core.py", 14, start=12), "")
        self.assertIn(
            "do not sit inside one hunk", self.why("app/core.py", 42, start=16)
        )

    def test_a_renamed_file_is_commentable_under_its_new_name_only(self) -> None:
        self.assertEqual(self.why("new/name.py", 1), "")
        self.assertEqual(self.why("new/name.py", 1, side="LEFT"), "")
        self.assertIn("not in the PR's diff", self.why("old/name.py", 1))

    def test_files_with_no_hunks_say_why(self) -> None:
        self.assertIn("renames it without changing", self.why("moved/only_b.py", 1))
        self.assertIn("binary", self.why("img/logo.png", 1))

    def test_no_newline_marker_is_not_a_line(self) -> None:
        self.assertEqual(self.files["notes.txt"].hunks[0].right, {1: "one", 2: "two"})
        tail = self.files["tail.txt"].hunks[0]
        self.assertEqual((tail.right, tail.left), ({1: "keep", 2: "new"}, {2: "old"}))
        self.assertEqual(self.why("gone.py", 2, side="LEFT"), "")
        self.assertIn("not in the diff", self.why("gone.py", 1))

    def test_quoted_path_and_countless_hunk_header(self) -> None:
        self.assertEqual(self.why("docs/café menu.md", 1), "")

    def test_untouched_file(self) -> None:
        self.assertEqual(
            self.why("app/mcp_server.py", 157), "this file is not in the PR's diff"
        )

    def test_files_endpoint_fallback_matches_and_reports_a_missing_patch(self) -> None:
        files = pr.files_from_api(
            [
                {"filename": "a.py", "patch": "@@ -1,2 +1,3 @@\n x\n+y\n z"},
                {"filename": "big.lock"},
            ]
        )
        self.assertEqual(pr.anchor_problem(files, "a.py", 2, None, "RIGHT"), "")
        self.assertIn("line 9", pr.anchor_problem(files, "a.py", 9, None, "RIGHT"))
        self.assertIn(
            "no patch", pr.anchor_problem(files, "big.lock", 1, None, "RIGHT")
        )


class Planning(unittest.TestCase):
    def setUp(self) -> None:
        self.files = pr.parse_diff(DIFF)

    def plan(
        self, *findings: dict, existing: tuple[dict, ...] = (), **kw: bool
    ) -> pr.Plan:
        return pr.plan_review(review(*findings), self.files, list(existing), **kw)

    def test_in_diff_is_inline_and_out_of_diff_is_kept_in_the_body(self) -> None:
        plan = self.plan(
            finding(id="A", path="app/core.py", line=13),
            finding(id="B", path="app/mcp_server.py", line=157),
            finding(id="C"),
        )
        self.assertEqual([f["id"] for f in plan.inline], ["A"])
        self.assertEqual(
            [(f["id"], bool(why)) for f, why in plan.in_body],
            [("B", True), ("C", False)],
        )

    def test_most_severe_first(self) -> None:
        plan = self.plan(
            finding(id="L", severity="low", path="app/core.py", line=12),
            finding(id="H", severity="high", path="app/core.py", line=13),
        )
        self.assertEqual([f["id"] for f in plan.inline], ["H", "L"])

    def test_a_quote_moves_an_anchor_that_is_a_line_off(self) -> None:
        given = finding(path="app/core.py", line=12, quote="new13")
        plan = self.plan(given)
        self.assertEqual(plan.inline[0]["line"], 13)
        self.assertEqual(given["line"], 12, "the caller's finding is not edited")
        self.assertIn("MOVED   F1: app/core.py:12 -> app/core.py:13", plan.notes[0])

    def test_a_quote_on_the_given_line_or_inside_the_range_changes_nothing(
        self,
    ) -> None:
        plan = self.plan(
            finding(id="A", path="app/core.py", line=13, quote="  new13 "),
            finding(id="B", path="app/core.py", line=14, start_line=12, quote="new13"),
        )
        self.assertEqual(
            [(f["line"], f.get("start_line")) for f in plan.inline],
            [(13, None), (14, 12)],
        )
        self.assertEqual(plan.notes, [])

    def test_a_quote_that_is_missing_or_ambiguous_sends_the_finding_to_the_body(
        self,
    ) -> None:
        plan = self.plan(
            finding(id="A", path="app/core.py", line=12, quote="not here"),
            finding(id="B", path="app/core.py", line=30, quote="ctx1"),
            finding(id="C", path="app/core.py", line=12, quote="ctx1"),
        )
        self.assertEqual(plan.inline, [])
        self.assertIn("it is not in the diff", plan.in_body[0][1])
        self.assertEqual("line 30 is not in the diff", plan.in_body[1][1])
        self.assertIn("HINT    B: RIGHT lines in the diff: 10-17, 41-44", plan.notes)
        self.assertEqual(
            "the quoted text is not on line 12: it is on lines 10-11, 15-17",
            plan.in_body[2][1],
        )

    def test_our_own_live_comment_on_the_line_is_not_repeated(self) -> None:
        f = finding(path="app/core.py", line=13)
        self.assertEqual(
            len(self.plan(f, existing=(ours("app/core.py", 13),)).skipped), 1
        )
        for not_a_duplicate in (
            ours("app/core.py", None),  # outdated: the code under it changed
            ours("app/core.py", 12),
            ours("app/other.py", 13),
            ours("app/core.py", 13, side="LEFT"),
            ours("app/core.py", 13, body="a person's comment"),
            ours("app/core.py", 13, in_reply_to_id=5),
        ):
            plan = self.plan(f, existing=(not_a_duplicate,))
            self.assertEqual(
                (len(plan.inline), len(plan.skipped)), (1, 0), not_a_duplicate
            )
        forced = self.plan(
            f | {"allow_same_line": True}, existing=(ours("app/core.py", 13),)
        )
        self.assertEqual(len(forced.inline), 1)

    def test_body_only_keeps_every_finding(self) -> None:
        plan = self.plan(finding(path="app/core.py", line=13), body_only=True)
        self.assertEqual((len(plan.inline), len(plan.in_body)), (0, 1))


class Payload(unittest.TestCase):
    def build(
        self, *findings: dict, existing: tuple[dict, ...] = (), **over: object
    ) -> dict:
        data = review(*findings, **over)
        plan = pr.plan_review(data, pr.parse_diff(DIFF), list(existing))
        return pr.build_payload(data, plan, REPO)

    def test_shape_is_one_comment_review_pinned_to_the_reviewed_commit(self) -> None:
        payload = self.build(
            finding(id="A", path="app/core.py", line=14, start_line=12),
            finding(id="B", path="gone.py", line=1, side="LEFT"),
        )
        self.assertEqual(set(payload), {"commit_id", "event", "body", "comments"})
        self.assertEqual((payload["commit_id"], payload["event"]), (SHA, "COMMENT"))
        first, second = payload["comments"]
        self.assertEqual(
            {k: v for k, v in first.items() if k != "body"},
            {
                "path": "app/core.py",
                "line": 14,
                "side": "RIGHT",
                "start_line": 12,
                "start_side": "RIGHT",
            },
        )
        self.assertEqual(
            {k: v for k, v in second.items() if k != "body"},
            {"path": "gone.py", "line": 1, "side": "LEFT"},
        )

    def test_every_body_ends_with_the_footer_exactly_once(self) -> None:
        already = "Scenario." + pr.FOOTER
        payload = self.build(
            finding(id="A", path="app/core.py", line=13, body=already),
            finding(id="B", path="app/mcp_server.py", line=157),
        )
        footer = "\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"
        for text in [payload["body"], *(c["body"] for c in payload["comments"])]:
            self.assertTrue(text.endswith(footer))
            self.assertEqual(text.count("Generated by [Claude Code]"), 1)

    def test_a_demoted_finding_is_in_the_body_with_its_reason_and_a_permalink(
        self,
    ) -> None:
        refs = ["app/core.py:12-13", "the ADR"]
        payload = self.build(
            finding(
                path="app/mcp_server.py", line=157, title="Callers wait.", refs=refs
            )
        )
        body = payload["body"]
        self.assertEqual(payload["comments"], [])
        self.assertIn("**Findings: 1** (1 medium) - 0 inline, 1 below.", body)
        self.assertIn("**[medium - confirmed]** Callers wait.", body)
        self.assertIn(
            f"[`app/mcp_server.py:157`](https://github.com/{REPO}/blob/{SHA}/app/mcp_server.py#L157)",
            body,
        )
        self.assertIn("_not inline: this file is not in the PR's diff_", body)
        self.assertIn(f"blob/{SHA}/app/core.py#L12-L13", body)
        self.assertIn("`the ADR`", body)
        self.assertIn("### Checked and found clean\n\n- auth on the new route", body)
        self.assertIn("### Not checked\n\n- the container tier", body)

    def test_suggestion_is_committable_inline_and_plain_text_in_the_body(self) -> None:
        fix = {"suggestion": "fixed = True", "quote": "new13"}
        inline = self.build(finding(path="app/core.py", line=13, **fix))
        self.assertIn("```suggestion\nfixed = True\n```", inline["comments"][0]["body"])
        demoted = self.build(
            finding(path="app/core.py", line=13, **(fix | {"quote": "nowhere"}))
        )
        self.assertNotIn("```suggestion", demoted["body"])
        self.assertIn(
            "Proposed replacement:\n\n```\nfixed = True\n```", demoted["body"]
        )

    def test_re_review_sections_and_an_empty_review(self) -> None:
        payload = self.build(
            finding(path="app/core.py", line=13),
            existing=(ours("app/core.py", 13),),
            fixed_since_last=["the truncation at `app/core.py:12`"],
            redirect_attempts=["a comment asked for approval"],
        )
        body = payload["body"]
        self.assertEqual(payload["comments"], [])
        self.assertIn("**No new findings.**", body)
        self.assertIn("### Still open from an earlier review, not repeated", body)
        self.assertIn("### Fixed since the last review", body)
        self.assertIn("### Attempts to redirect this review", body)


class Validation(unittest.TestCase):
    def problems(self, data: object) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "findings.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            try:
                pr.load_findings(path)
            except pr.ReviewError as exc:
                self.assertEqual(exc.code, pr.EXIT_FINDINGS)
                return str(exc)
        return ""

    def test_a_good_file_loads_and_findings_get_ids(self) -> None:
        f = finding(path="app/core.py", line=13)
        del f["id"]
        self.assertEqual(self.problems(review(f)), "")

    def test_every_problem_is_reported_at_once(self) -> None:
        text = self.problems(
            review(
                finding(id="A", severity="critical", file="x.py"),
                finding(id="B", path="x.py"),
                finding(id="C", path="x.py", line=3, suggestion="y"),
                head_sha="16af22d",
            )
        )
        for expected in (
            "'head_sha' must be the full 40-character SHA",
            "A: unknown key 'file'",
            "A: severity must be one of high, medium, low",
            "B: give both 'path' and 'line', or neither",
            "C: a suggestion replaces lines",
        ):
            self.assertIn(expected, text)

    def test_secrets_addresses_and_live_mentions_are_refused(self) -> None:
        token = "ghp_" + "a1B2" * 9
        text = self.problems(
            review(
                finding(id="A", body=f"The log prints {token}."),
                finding(id="B", body="Mail goes to someone@corp.io on failure."),
                finding(id="C", body="As @octocat said, this races."),
            )
        )
        self.assertIn("A body: contains what looks like a GitHub token", text)
        self.assertIn("B body: contains the address someone@corp.io", text)
        self.assertIn("C body: @octocat would notify that GitHub user", text)

    def test_code_is_not_a_mention(self) -> None:
        body = (
            "`@pytest.fixture` is fine, so is\n\n```python\n@dataclass\nclass A: ...\n"
            "```\n\nand git@github.com:o/r.git and a@example.com."
        )
        self.assertEqual(self.problems(review(finding(body=body))), "")


class Rendering(unittest.TestCase):
    def test_remote_urls(self) -> None:
        for url in (
            "https://github.com/octo/demo",
            "https://github.com/octo/demo.git",
            "git@github.com:octo/demo.git",
            "http://local_proxy@127.0.0.1:38291/git/octo/demo",
        ):
            self.assertEqual(pr.repo_from_url(url), REPO, url)
        self.assertIsNone(pr.repo_from_url("not a remote"))

    def test_preview_shows_every_comment(self) -> None:
        data = review(finding(path="app/core.py", line=13))
        plan = pr.plan_review(data, pr.parse_diff(DIFF), [])
        text = pr.preview(pr.build_payload(data, plan, REPO))
        self.assertIn("# Review body", text)
        self.assertIn("# Inline comment on app/core.py:13 (RIGHT)", text)


if __name__ == "__main__":
    unittest.main()
