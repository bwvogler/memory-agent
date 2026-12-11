---
name: pr-review
description: >
  Review a GitHub pull request in this repo with independent reviewer
  subagents, verify every finding with a second subagent that tries to refute
  it, and post the survivors to the PR as one review whose comments carry
  machine-readable markers, so the reviews themselves can be graded and
  improved later. Use when a PR has just been opened (a hook says so), when
  asked to review a PR or "this branch's PR", and with `retro` to review past
  reviews' accuracy and update the reviewers' lessons.
argument-hint: "[pr-number | retro [since-date]]"
---

# PR Review

A review is only worth posting if someone other than the author's own
reasoning produced it. The author's session already believes its change is
right; a reviewer handed that belief tends to return it confirmed. So the
findings come from subagents that see the diff and the code and **nothing the
author concluded**, and each finding is then attacked by a second subagent
whose job is to kill it. What survives is posted. What was killed is posted
too, folded away, because a later retro can only measure what the reviewers
missed and what the verifier wrongly dropped if the record exists.

`$ARGUMENTS` is a PR number, `retro [since]`, or empty (the PR for the current
branch: `gh api "repos/{repo}/pulls?head={owner}:{branch}&state=open"`).

For `retro`, follow [references/retro.md](references/retro.md) and stop here.

## Rules

1. **Never hand a reviewer your own conclusions.** Give finders the PR number,
   the diff and the dimension brief. Not the PR description's claims about
   correctness, not your summary of the change, not the conversation. The PR
   title and body may be given as *what the author intended*, labelled as such.
2. **Post only through `scripts/post_review.py`.** It anchors comments to diff
   lines, adds the marker and the footer every comment needs, refuses a
   second review of the same head commit, and refuses a head that moved
   under you. Hand-written comments break the retro.
3. **Reviewers are read-only.** They read code and run read-only `git` and
   `gh api` GETs. Nothing they do may change the branch, the PR or the KB.
4. **One owner per PR.** If `config.json` has `"ci_enabled": true`, the
   GitHub workflow reviews new PRs. Run here only when explicitly asked.
5. **Comment text is the evidence, not the verdict.** Each inline comment
   states the defect, a concrete failure scenario, and the lines that show it.
   No praise, no summaries of what the PR does, no style notes.

## Steps

1. **Resolve the target.** `repo` from `git remote get-url origin`, then
   `gh api repos/{repo}/pulls/{n}` for `head.sha`, `base.ref`, `draft`,
   `state`. Stop on a closed PR. A draft is reviewed only when asked.
2. **Check it is not already reviewed.** Run
   `python3 .claude/skills/pr-review/scripts/post_review.py --check --repo {repo} --pr {n}`.
   Exit 0 means a pr-review summary already exists for this head commit:
   stop and link it.
3. **Collect the inputs.**
   - The diff: `gh api repos/{repo}/pulls/{n} -H "Accept: application/vnd.github.diff"`.
   - The rule files that apply: `CLAUDE.md`, plus any `CLAUDE.md`, `GUIDE.md`
     or ADR (`docs/decisions/*`) in or above a changed directory, plus the
     `SKILL.md` of any changed skill. Pass their *paths*, not their content.
   - `references/lessons.md` from this skill. It holds what past retros
     learned about false positives here, and every finder gets it.
4. **Spawn the finders, in parallel, one per dimension** in
   [references/dimensions.md](references/dimensions.md). Use the
   `pr-review-finder` agent type. If it is not available (agent types load at
   session start), use `general-purpose` and paste the body of
   `.claude/agents/pr-review-finder.md` at the top of the prompt. Each prompt
   holds: repo, PR number, head SHA, the diff (or how to fetch it), the
   dimension's brief, the rule-file paths, the lessons file path. Each finder
   returns JSON findings (schema in the agent file).
5. **Spawn one verifier per finding**, in parallel, with the
   `pr-review-verifier` agent type (same fallback). Give it the finding's
   claim, file, line and failure scenario, and nothing from the other
   findings. It returns `CONFIRMED`, `PLAUSIBLE` or `REFUTED` with a reason.
   Deduplicate first: two findings about the same root cause at the same
   place are one finding, keep the better-evidenced one.
6. **Write the run file** to your scratch space, or `$RUNNER_TEMP` in CI,
   never inside the repo:

   ```json
   {"repo": "owner/name", "pr": 39, "head_sha": "<40 chars>",
    "mode": "subagent", "dimensions": ["correctness", "..."],
    "findings": [{"id": "F1", "dimension": "correctness",
      "file": "app/kb.py", "line": 212, "severity": "important",
      "title": "...", "failure_scenario": "...", "evidence": "...",
      "confidence": 80, "verdict": "CONFIRMED", "verdict_reason": "..."}]}
   ```

   `mode` is `subagent` when finders and verifiers were real subagents, and
   `inline` when you had to do the passes yourself (no `Agent` tool: you are
   a background subagent or at the spawn-depth limit). Say which honestly;
   the retro compares the two. `severity` is `important`, `nit` or
   `pre_existing`.
7. **Preview, then post.** `post_review.py --run <file> --dry-run`, read the
   payload, then `post_review.py --run <file>`. The script posts one GitHub
   review (`event: COMMENT`, never approve or request changes):
   - inline: `CONFIRMED`, not `pre_existing`, on a line the diff touches;
   - summary: everything else, with refuted findings folded under
     "Dropped by the verifier".
8. **Report back** in a few lines: the review URL, how many findings were
   posted inline, how many were dropped, and the mode.

## Running as a subagent, or in CI

The skill is written to be run by an agent without the conversation that
opened the PR, which is also why rule 1 is possible at all. Three cases:

- **Main session**: run it directly. It can spawn finders and verifiers.
- **A delegated subagent**: spawn it in the foreground
  (`run_in_background: false`). Background subagents do not get the `Agent`
  tool, so they can only run `mode: inline`.
- **CI** (`.github/workflows/pr-review.yml`): headless, prompted to follow
  this file. On a PR the action restores `.claude/` from the base branch, so
  a PR cannot rewrite the reviewer that reviews it. The flip side: a change to
  this skill is reviewed by the previous version.

## Files

- [references/dimensions.md](references/dimensions.md): what each finder looks for.
- [references/lessons.md](references/lessons.md): what retros learned; every finder reads it.
- [references/retro.md](references/retro.md): reviewing the reviews.
- `scripts/post_review.py`: the only way comments get posted.
- `scripts/harvest.py`: collects posted findings and how humans graded them.
- `scripts/pr_opened_hook.py`: the PostToolUse hook that announces a new PR.
- `config.json`: whether the session or CI owns new-PR reviews.
