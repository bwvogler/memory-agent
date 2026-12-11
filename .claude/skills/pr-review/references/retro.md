# Retro: reviewing the reviews

Every comment `post_review.py` posts carries a hidden marker naming the run,
the finding, its dimension and its verdict, and asks a human to grade it with
👍 (real), 👎 (false positive) or a reply. The summary also lists what was not
posted inline, including what the verifier refuted. A retro reads all of that
back and changes how the next review runs.

## Steps

1. **Harvest.**
   `python3 .claude/skills/pr-review/scripts/harvest.py --repo {repo} --since {date} --out {scratch}/harvest.json`
   It prints a per-dimension table and writes every finding with its grades,
   replies, and whether its line changed after the comment (`outdated`, a
   rough proxy for "acted on").
2. **Classify each graded finding** as true positive, false positive or
   unclear, using the grade first, a reply second, and `outdated` only as a
   tiebreak. Ungraded findings are not evidence either way, so do not count
   them as true.
3. **Check the dropped findings.** For each summary in the window, read
   "Dropped by the verifier". If the PR later fixed one of them (a later
   commit, or a human reply saying so), the verifier killed a real defect.
   That is the most valuable thing a retro can find.
4. **Look for patterns, not cases.** A pattern needs at least two findings.
   Examples: one dimension keeps flagging a deliberate log-and-continue; the
   verifier keeps refuting concurrency findings that turn out real;
   `mode: inline` runs grade worse than `mode: subagent`.
5. **Write lessons.** Add a dated entry at the top of
   [lessons.md](lessons.md) per pattern: the pattern, the evidence (PR and
   finding ids), and the instruction for next time. Remove entries the
   evidence now contradicts.
6. **Propose prompt changes** if a lesson belongs in a brief
   ([dimensions.md](dimensions.md)) or an agent file
   (`.claude/agents/pr-review-*.md`) rather than in lessons. Make them on a
   branch and open a PR. Never push reviewer changes straight to the default
   branch: the next review would be run by an unreviewed reviewer.
7. **Report** the precision per dimension, the number of real defects the
   verifier dropped, and what you changed.
