# The GitHub REST calls behind `post_review.py`

Read this when the script exits 4, or before changing it. A reviewer following
SKILL.md never needs to build one of these calls by hand.

## Contents

- Why REST through `gh api`
- The calls
- Where an inline comment may sit
- The review itself
- Suggestion blocks
- Re-review and outdated comments
- When a call fails
- What was verified, and what was not

## Why REST through `gh api`

GraphQL and the `gh pr ...` porcelain (which is GraphQL underneath) are
refused in the cloud environment; REST works there and on a laptop. Every
call is `gh api repos/{owner}/{repo}/...`.

Pages are fetched with `?per_page=100&page=N` until a page comes back short.
`gh api --paginate` can stop after the first page in the cloud environment,
and a truncated list of existing comments means repeating a finding.

## The calls

| Purpose | Call |
|---|---|
| Head SHA, state, base, description | `GET pulls/{n}` |
| The diff | `GET pulls/{n}` with `Accept: application/vnd.github.v3.diff` |
| The diff, for a PR too large for that | `GET pulls/{n}/files` (each item has `filename` and, unless the file is binary or very large, `patch`) |
| Earlier inline comments | `GET pulls/{n}/comments` |
| Earlier reviews | `GET pulls/{n}/reviews` |
| Conversation comments (`--context` only) | `GET issues/{n}/comments` |
| Publish | `POST pulls/{n}/reviews` |

The diff endpoint answers 406 past GitHub's size limits; the script then
falls back to the files endpoint and says so in its first report line. A
file with no `patch` cannot take an inline comment, and a finding anchored
in it goes to the body.

## Where an inline comment may sit

The request is all-or-nothing: **one comment on a line outside the diff
fails the whole review with a 422**, and nothing is posted. Hence the check.

- `path`: the file's path at the head commit (the new name, for a rename).
- `side: RIGHT` with `line` = a line number in the head version of the file.
  Valid for added lines and for the unchanged context lines inside a hunk.
- `side: LEFT` with `line` = a line number in the base version. The script
  accepts it only for lines the PR deletes.
- Multi-line: `start_line` and `line` (the last line), plus `start_side`.
  Both ends must be in the same hunk.
- A line between hunks, a file the PR did not touch, a binary file, a pure
  rename: not commentable.
- `position` (an offset into the diff) is the older way to say this and is
  being retired. The script never sends it.

"Inside a hunk" means inside the diff GitHub itself computes, three context
lines either side of each change, which is why the script reads the diff
from GitHub and does not compute one locally.

## The review itself

```json
{
  "commit_id": "<head sha>",
  "event": "COMMENT",
  "body": "...",
  "comments": [
    {"path": "app/x.py", "line": 42, "side": "RIGHT", "body": "..."},
    {"path": "app/y.py", "start_line": 10, "start_side": "RIGHT",
     "line": 14, "side": "RIGHT", "body": "..."}
  ]
}
```

- `event`: GitHub also accepts `APPROVE` and `REQUEST_CHANGES`, and leaving
  it out creates a `PENDING` review nobody else can see. The script sends
  `COMMENT` and has no option for anything else. A `COMMENT` review needs a
  non-empty `body`; it always has one.
- `commit_id`: the commit the comments are positioned against. Omitted, it
  defaults to the PR's latest commit, which is how a review written for one
  commit ends up attached to another. Always sent.
- A body, and each comment, may be at most 65,536 characters.
- Success returns the review, including `html_url`.
- A `COMMENT` review on your own pull request is allowed; an approval is
  not. These reviews post as the authenticated user, which is why every
  body ends with the generated-by footer.

## Suggestion blocks

A fenced block whose info string is `suggestion` replaces exactly the lines
the comment is anchored to (`start_line`..`line`) when someone clicks
"Commit suggestion". So the anchor has to be exact, which is why the script
insists on a `quote`; an off-by-one suggestion deletes the wrong line. It
only works on `RIGHT`-side lines. A finding that ends up in the review body
keeps its replacement as an ordinary code block, since a suggestion there
would have nothing to apply to.

## Re-review and outdated comments

When a later push changes the code under an inline comment, GitHub marks the
comment outdated. In `GET pulls/{n}/comments` such a comment keeps
`original_line` and `original_commit_id` and reports `line` as null; a live
one has `line` set to its place in the current diff. The script treats a
comment as a repeat only if it is live, carries this skill's footer, is not
a reply, and sits on the same `path`, `line` and `side`.

That is a net under the reviewer's own reading of `--context`, not a
replacement for it: the script cannot tell that a finding moved three lines
down, or that the author's reply already settled it.

The script also refuses to post a second review from this skill for the same
`commit_id` unless `--again` is passed, so a reviewer and a verifier cannot
both post.

## When a call fails

| Symptom | Cause | Do |
|---|---|---|
| 422 on the POST | An anchor GitHub will not take (the check should prevent this), or content GitHub treats as spam. | Nothing was posted. Check `--context <pr>` to be sure, then either fix the anchor named in GitHub's message or post with `--body-only`. |
| 403 or 404 on every call | The session has no access to this repository, or the token cannot write reviews. | Report it. Do not look for another way to post. |
| 403 mentioning a secondary rate limit | Too many writes too quickly. | Wait a minute and retry once. |
| Timeout | A very large diff. | Rerun; the files fallback is slower but paged. |
| `cannot tell the repository from git` | `origin` is not a GitHub URL the script recognises. | Pass `--repo owner/name`. |

A second POST is a second review. Never retry a POST without first checking
whether the first one landed.

## What was verified, and what was not

Verified against a real PR in this repository, read-only: the PR, diff,
files, comments and reviews GETs with explicit pagination, and that the
script's commentable lines match `git diff`'s hunk ranges for every anchor
in the first review. The parser, anchor rules, footer and repeat check are
pinned by `scripts/test_post_review.py`. The `--post` path (payload on
stdin, URL out, the head-moved, closed, already-reviewed and 4xx refusals,
the 406 fallback) was run against a local stand-in for `gh`, never GitHub.

Not verified, because nothing was allowed to be posted while this was
written: a real `POST` of the payload, the 422 it is designed to avoid, and
the `line: null` shape of an outdated comment (taken from GitHub's
documented behaviour; this repository had no review comments to read). The
first real post is the test of all three; if the outdated shape is wrong the
failure is a repeated comment, not a lost one.

Sources: GitHub REST docs, "Create a review for a pull request"
(<https://docs.github.com/en/rest/pulls/reviews>) and "Review comments"
(<https://docs.github.com/en/rest/pulls/comments>).
