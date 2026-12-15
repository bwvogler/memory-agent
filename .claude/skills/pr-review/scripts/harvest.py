#!/usr/bin/env python3
"""Read back every pr-review comment, and how the humans graded it.

The input to a retro (references/retro.md). For each pull request updated
since `--since`, it collects the summary reviews and inline comments that
carry a pr-review marker, then for each inline finding:

- the 👍 / 👎 reaction counts (the grade the comment asks for);
- the replies to it (the grade with a reason);
- `outdated`: GitHub sets an inline comment's `position` to null once a later
  commit changes its line. A rough proxy for "someone acted on it", never
  proof; a refactor outdates a comment just as well.

Writes the full record as JSON (`--out`) and prints a table per dimension.

Usage:
    harvest.py --repo OWNER/NAME [--since 2026-01-01] [--out harvest.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from post_review import PAGE_SIZE, gh, paged, parse_marker

REPLY_CHARS = 500


def _prs_since(repo: str, since: str) -> list[dict]:
    """PRs updated on or after `since`, newest first, stopping at the cutoff."""
    out: list[dict] = []
    page = 1
    while True:
        batch = (
            gh(
                f"repos/{repo}/pulls?state=all&sort=updated&direction=desc"
                f"&per_page={PAGE_SIZE}&page={page}"
            )
            or []
        )
        for pr in batch:
            if pr["updated_at"][:10] < since:
                return out
            out.append(pr)
        if len(batch) < PAGE_SIZE:
            return out
        page += 1


def collect(
    pr: dict, reviews: list[dict], comments: list[dict]
) -> tuple[list[dict], list[dict]]:
    """Pure: the summaries and graded findings in one PR's reviews and comments."""
    summaries = []
    for review in reviews:
        meta = parse_marker(review.get("body"))
        if meta and meta.get("kind") == "summary":
            summaries.append(
                {
                    "pr": pr["number"],
                    "url": review.get("html_url"),
                    "submitted_at": review.get("submitted_at"),
                    "body": review.get("body", ""),
                    **meta,
                }
            )
    replies: dict[int, list[dict]] = defaultdict(list)
    for c in comments:
        if c.get("in_reply_to_id"):
            replies[c["in_reply_to_id"]].append(
                {
                    "author": (c.get("user") or {}).get("login"),
                    "body": (c.get("body") or "")[:REPLY_CHARS],
                }
            )
    findings = []
    for c in comments:
        meta = parse_marker(c.get("body"))
        if not meta or meta.get("kind") != "finding":
            continue
        reactions = c.get("reactions") or {}
        record = {
            "pr": pr["number"],
            "pr_merged": bool(pr.get("merged_at")),
            "url": c.get("html_url"),
            "file": c.get("path"),
            "line": c.get("original_line") or c.get("line"),
            "thumbs_up": reactions.get("+1", 0),
            "thumbs_down": reactions.get("-1", 0),
            "replies": replies.get(c["id"], []),
            "outdated": c.get("position") is None,
            **meta,
        }
        record["graded"] = bool(
            record["thumbs_up"] or record["thumbs_down"] or record["replies"]
        )
        findings.append(record)
    return summaries, findings


def table(findings: list[dict]) -> str:
    rows: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for f in findings:
        r = rows[f.get("dimension", "?")]
        r["posted"] += 1
        r["up"] += 1 if f["thumbs_up"] else 0
        r["down"] += 1 if f["thumbs_down"] else 0
        r["replied"] += 1 if f["replies"] else 0
        r["outdated"] += 1 if f["outdated"] else 0
        r["ungraded"] += 0 if f["graded"] else 1
    cols = ["posted", "up", "down", "replied", "outdated", "ungraded"]
    lines = [
        "| dimension | " + " | ".join(cols) + " |",
        "|---|" + "---|" * len(cols),
    ]
    lines += [
        f"| {dim} | " + " | ".join(str(r[c]) for c in cols) + " |"
        for dim, r in sorted(rows.items())
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--since", default="1970-01-01", help="YYYY-MM-DD")
    ap.add_argument("--out", help="write the full record here as JSON")
    args = ap.parse_args(argv)

    all_summaries: list[dict] = []
    all_findings: list[dict] = []
    for pr in _prs_since(args.repo, args.since):
        n = pr["number"]
        reviews = paged(f"repos/{args.repo}/pulls/{n}/reviews")
        if not any(parse_marker(r.get("body")) for r in reviews):
            continue  # never reviewed by pr-review: skip its comments
        comments = paged(f"repos/{args.repo}/pulls/{n}/comments")
        summaries, findings = collect(pr, reviews, comments)
        all_summaries += summaries
        all_findings += findings

    print(
        f"{len(all_summaries)} review run(s), {len(all_findings)} inline "
        f"finding(s), {sum(f['graded'] for f in all_findings)} graded.\n"
    )
    print(table(all_findings))
    if args.out:
        Path(args.out).write_text(
            json.dumps(
                {"summaries": all_summaries, "findings": all_findings},
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
