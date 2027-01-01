# 0003 — Wrap every turn in a TigerFS savepoint

**Status:** accepted

## Context

We want the agent to *write* to the knowledge base, not just read it — adding
what it learns, correcting what is wrong, reorganising as the corpus grows. That
is the whole point; a read-only knowledge base could have been a vector store.

But an agent with write access to your institutional memory is a scary thing.
The usual mitigations are bad: approve every write (defeats the automation),
or write to a staging area and merge by hand (defeats it more slowly).

## Decision

Before each turn, create a TigerFS savepoint named `turn-<id>`. Expose a
per-turn "revert" action in the UI and via `POST /api/turns/{id}/revert`.

## Consequences

A bad turn is one atomic rollback away, at any granularity the user cares about,
including hours later. TigerFS undo is itself reversible, so the revert button is
safe to hand to a non-expert — the worst case of clicking it by mistake is
clicking it again.

This reframes the whole risk conversation. "Let the agent write to the knowledge
base" stops being a leap of faith and becomes a reviewable, reversible
operation with an audit trail. In a shared knowledge base the operation log
carries per-user attribution, so you can also answer "who told the agent to
change this?" — provided you thread the authenticated identity through to the
mount rather than letting every write show up as "the agent".

Cost: none meaningful. A savepoint is a bookmark, not a copy.

Failure handling: if the savepoint cannot be created, log a warning and run the
turn anyway. A turn that cannot be checkpointed should still answer the user; the
alternative — refusing to work because bookkeeping failed — is worse.

## Note on verification

The dot-directory control surface is documented. The exact *write gesture* for
creating a savepoint is inferred in this implementation and confined to
`app/kb.py`. Run `scripts/spike-fuse.sh` to confirm it against a live mount
before relying on the revert button in anger.

## Amendment: a failed savepoint is said at the time, and Revert names what no savepoint does

**"Log a warning and run the turn anyway" turned out to mean silent.** In
August a crash left the commit object `refs/heads/master` pointed at as a
zero-byte file in `kb.git`. Every savepoint after it failed on `error: object
file ... is empty`, each turn ran on exactly as this ADR intended, and for four
months nothing anywhere said so. The only symptom was a person clicking Revert
and being told "this turn has no savepoint to revert to" - which reads as
something wrong with that one turn, not as every turn since August. The
repository was repaired by hand, so `kb.git`'s newest savepoint before the
repair is from August while the wiki holds four months of later edits.

The failure policy stands - a turn that cannot be checkpointed still answers.
What changes is that swallowed no longer means unseen:

- **The conversation is told, under the turn, while it runs.** A conversation
  turn whose savepoint fails appends a `savepoint_failed` event carrying the
  reason in plain words (`kb._plain_reason`: damaged, timed out, locked, or
  could not be written - never git's own output, which names paths on the
  volume). The client draws it as a muted status line with the existing
  `statusLine`, moved below the reply when the turn finishes. A reflection or
  `/mcp` turn has no conversation to tell; its failure is counted below.
- **`/healthz` reports `savepoints`** - `state` (`ok`, `failing`, `broken`,
  `unknown`), `consecutive_failures`, `last_ok_at`, `last_failed_at`,
  `last_error` (its first line, capped at 200 characters) and `reason`. Not
  folded into `ok`, for the same reason as `transcripts`: a restart repairs no
  git object. It is in-memory and describes this process; `unknown` means
  nothing has been tried since boot, so a fresh deploy does not vouch for a
  repository nobody has written to.
- **Startup asks git for HEAD's object, not just its name.** `git rev-parse
  --verify HEAD` succeeded throughout the production failure - the ref file
  was fine - so `kb.check_savepoint_head` runs `git cat-file -e HEAD^{commit}`,
  logs an ERROR and reports `broken` if it fails. A missing `kb.git` is
  `broken` too; an unborn HEAD (nothing committed yet) is not. `broken` stays
  until a savepoint succeeds.
- **A failed `git add` now fails the savepoint.** Only a timeout did before;
  any other `add` failure was ignored and the commit made anyway. That
  records an index that is not the workspace, so reverting to it would put
  the files `add` could not read back to some older version and call that
  the state before the turn. One more unrevertable turn, said aloud, is the
  better failure.

**Revert now names the turns no savepoint names.** A revert is `git reset
--hard`, so it takes every write since the target savepoint. The 409 `later`
list was read from HEAD's history (`kb.savepoints_after`), and a turn whose
savepoint failed has no commit there. Reverting a turn from before August
would have rolled back four months with an empty `later` and no question
asked. `later` now also carries every conversation turn started after the
target turn with `conversation_turns.savepoint IS NULL`, plus any reflection
or `/mcp` savepoint this process saw fail since then, each marked
`no_savepoint: true` and named by the savepoint it would have had
(`turn-<id>`, `reflect-<id>`), so `confirm` must name them exactly like any
other entry. A response that lists one also carries `unlisted`, which says
that a reflection or `/mcp` turn without a savepoint from before the last
restart is undone too and cannot be named, since neither has a durable
record. If the store cannot be read the revert is refused: "none" and "could
not look" must not look alike.

Listing was chosen over refusing outright. Refusing whenever the gap holds an
unsavepointed turn would make the pre-August savepoints permanently
unreachable, and an old savepoint is still a correct snapshot of its moment;
the defect was never the reset, it was a confirmation that hid part of what
the reset takes. The list is conservative rather than exact: a turn without
a savepoint that an earlier revert already undid is listed again, because
nothing records which revert took it. Over-asking is the safe direction. In
production that list will be long for any pre-August turn, which is the
honest size of what that revert does.

## Note on verification (amendment)

The failure was reproduced, not modelled: `tests/test_savepoint_failures.py`
builds `kb.git` as `entrypoint.sh` does in `tmp_path`, truncates the HEAD
commit's object file to zero bytes, and gets the production message from a
real `git commit`. Every main test was mutation-checked against the old
behaviour, including replacing the startup `cat-file` with `rev-parse
--verify`, which the broken-HEAD test then fails - the measurement behind
"asks for the object, not the name". The new SQL
(`conversation_turns_without_savepoint`) is exercised only by the container
tier, which CI runs and this change did not run locally. The status line and
the revert dialog's new entries were not looked at in a browser.

## Amendment: a revert takes the pages made since the savepoint with it

**Reverting the newest turn put back every page it changed and kept every
page it created.** The undo is `git reset --hard <savepoint>`, and that
removes a file only if git has been told about it. A page created after the
savepoint is untracked, so the reset left it. A turn further back did not
show this, because a later turn's savepoint had staged its pages with
`git add -A`; and the paused-reflection path had met it already and removes
a created skill itself (`evolve.restore_before`). For an ordinary turn it
went unnoticed: the Revert button said "Reverted", the diff it quotes was
right for the pages that existed before, and the new page stayed.

It was found by running ADR 0034's writes end to end, where the first thing
a revert was asked to undo was one created page, and it was still in the
tree afterwards.

`kb.undo_to_savepoint` now stages the whole workspace before the reset, so
the index knows every file and the reset removes the ones the target does
not hold. If the staging fails the reset still runs and a warning says
created pages will be left, which is what happened before. Nothing else
about a revert changed: its reach, its `later` list and its bounds are as
above.

The cost is one more pass over the workspace on the mount per revert, the
same pass a savepoint makes.

## Note on verification (second amendment)

Measured on the real image with its real Postgres and mount: a page written
after a savepoint was in `git status` as untracked after the old revert and
still on the mount; with the change, the same click removed it.
`tests/test_stuck_turns.py` runs real git on a directory, fails without the
staging, and a second test shows the reset still runs when staging fails.
Not measured: how long the extra pass takes on production's wiki.

## Amendment: the record of a revert names the pages it deleted (#151)

The amendment above made the reset take created pages and left the summary
of it behind. `kb.diff_since_savepoint` is `git diff --stat <savepoint>`,
taken before the undo, and git does not list a file it was never told
about: for the newest turn, the signal bead said nothing was rolled back by
a revert that had just deleted pages. It stages first now, as the undo
does, and `tests/test_stuck_turns.py` holds the summary to the pages the
reset removes. If the staging fails the summary is what it was.
