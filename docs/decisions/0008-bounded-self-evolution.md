# 0008 — Let the agent rewrite its own skills, within a remit it cannot exceed

**Status:** accepted

## Context

Skills are guidance written by someone imagining how a turn would go. Turns then
go differently. Without a path from what happened back into the guidance, every
skill stays as good as its author's first guess forever, and the same failure
recurs until a human happens to notice and edit the file.

Three things already in this system make closing that loop unusually cheap.
TigerFS versions every write, so a bad edit is one `undo_to_savepoint` away.
The Revert button (ADR 0003) is an explicit, human-labelled "that was wrong"
bound to an exact turn — a supervision signal most agent systems do not have.
And beads (ADR 0006) is already the place work and evidence live, so reflection
needs no new schema: signal beads in, bounded edit out, rejected proposals
recorded back onto the same graph.

**The gate was answered "no", and we built it anyway.** Bead `kb-3sv` said to
run Stage 2 for several weeks and look at real signals first, and explicitly
allowed "not enough signal" as a successful outcome that closes Stage 3. At the
time of writing the ledger held 6 turns, 0 reverts and 0 errors — all of them
from tests. The user read that and chose to proceed. Recorded plainly because
the gate was a good gate and the reasoning behind it has not been refuted, only
overridden: nothing below has been validated against real usage, and the first
weeks of it running are still the experiment `kb-3sv` asked for.

One design consequence follows directly, and it is not cosmetic. Signal-gated
reflection alone would have been dead code on arrival: with zero signals it
could never fire, and we would have shipped unexercised self-modification —
the worst possible thing to deploy untested. So reflection is also manually
triggerable, which is how every claim in this document was actually verified.

## Decision

A reflection turn may do exactly two things to one skill: rewrite its
`description` frontmatter field, and append entries under a `## Learned`
heading. Nothing else. `app/evolve.py` holds the whole policy.

**The remit is enforced by a hook, not by instructions.** ADR 0007 records two
rules that were written into the prompt, agreed to by the model, and broken
anyway. Self-modification is the worst place to rely on a promise, because a
reflection turn that misreads its remit damages every later turn silently. So a
`PreToolUse` hook compares the file on disk against the content about to be
written and refuses anything outside the remit. `bounded_skill_edit` is a pure
function, which means the entire policy is arguable in a unit test rather than
only observable in production.

**Why those two fields.** The description is the only routing signal that
exists before a skill loads, so an under-triggering skill is broken there and
nowhere else — high value, and the change is a few lines. An append-only
section is monotonic: it reads as a diff, a human can trim it, and it cannot
destroy what it is adding to. Both are recoverable by construction.

**What is out of reach, and why each one.** Skills shipped in the image are
code — reviewed and deployed atomically, and an edit there would also silently
vanish at the next deploy, which is worse than being refused. (Their *lessons*
are reachable — see the amendment below.) `AGENT_GUIDE.md` is the human's own
schema document. New skills are a human's decision, so
reflection improves what exists and files a bead when something is missing.
`Edit` is refused outright: whole-file writes are the safe pattern on this
mount anyway (ADR 0007), and they let the bound see the complete proposed
document rather than a fragment it would have to apply itself to judge.

**Reflection is an ordinary Turn.** It appears in the registry, streams to the
UI, gets a savepoint, and is revertable by the same button as anything else.
That is what makes the whole thing defensible: a self-edit a human dislikes is
one click from gone, through a path that already existed and is already trusted.

**Reverting a self-edit files a rejection.** Without it the loop oscillates —
reflection reads the same evidence, reaches the same conclusion, makes the same
edit, is reverted again, forever, and each cycle looks locally reasonable. The
rejection is filed as a `signal`-labelled bead so it arrives in the same
`bd list --label signal` that reflection already reads. A rejection nobody
looks at is not immune memory, it is just a record.

**The evolution log is written by the application, not the agent.** The failure
mode to design against is not a bad edit; it is a bad edit nobody noticed. A log
the agent writes is a log the agent can forget to write, so `memory/evolution.md`
is built from what the guard actually allowed — recording what happened rather
than what was intended — and renders in `/kb` for free.

## Consequences

The skill library can now improve from deployment experience with no retraining
path and no human in the loop. The cost is one extra agent turn per *signalling*
turn, not per turn, and reflection is skipped entirely whenever anything else is
running — the 2GB suspend ceiling is real and the user's turn always wins.

**Reflection can only ever make small changes, and that is the point.** A skill
needing more than a description tweak produces a bead for a human instead. If
that turns out to be most of them, the honest conclusion is that this loop is
not earning its keep, and the evolution log is exactly where that will be
visible.

**"No change is warranted" is a correct outcome and is stated as such** in the
reflection prompt, the skill, and this document. A reflection loop that always
finds something to change drifts the skills toward whatever the last accident
happened to be, one locally-reasonable step at a time. Observed already: given
evidence it had previously acted on, a reflection turn correctly did nothing.

**Rejected alternative: shadow evolution.** Fork a skill, route a fraction of
traffic, promote on measured win. It is the more rigorous design and it fails
here on arithmetic — a personal wiki produces tens of turns a week, so
distinguishing a better skill from noise would take months. Worth revisiting if
this ever becomes multi-tenant and busy; not before. Recorded because a future
reader with more traffic will need the reasoning, not the conclusion.

**Eval-gating is not built.** `kb-56n` proposes replaying the turn that produced
a signal against the candidate skill. Until then the only gate is a human
noticing and clicking Revert, which is exactly as strong as how closely the
evolution log is read. This is the largest gap in the design as shipped.

**Two rough edges found while building, both filed rather than papered over.**
A reflection turn often writes the same file twice — refining wording, or
rewriting after the store's markdown re-serialisation makes the file read back
differently — so log entries are collapsed to their net effect per skill. And a
reflection turn that reaches for shell it does not have still files a P1
"check allowed_tools" bead, because the *real* permission system denied it; our
own guards' refusals are already excluded, but that case is not.

## Amendment — `## Learned` has to be prunable, and it has to be reachable

Two things the original decision did not settle, both of them consequences of
append-only rather than departures from it. Recorded here rather than as a new
ADR because neither changes the remit, the hook-not-instructions argument, or
reversibility by savepoint; what changes is the reach of what is above, and
"what is out of reach" is where a reader will look for it.

**An append-only section grows forever, and it is charged on every turn that
loads the skill.** Reflection cannot prune it: deciding which lessons have been
absorbed into the body means rewriting the body, which is exactly the power the
remit withholds. So pruning is ordinary work, and the way work reaches an
ordinary turn here is a bead. Every append files or escalates one
`consolidate`-labelled bead per skill — escalating rather than multiplying,
because one skill accumulating five lessons is one job that got more urgent, not
five jobs.

**Preferences are routed by scope, for the same cost reason.** `memory/CLAUDE.md`
is injected into the system prompt on every turn, so a preference that only
matters while ingesting documents is overpriced there and correctly priced in
the `ingest` skill's `## Learned`. The test is one question: *would I want this
to apply while doing something else?*

**Which left the rule unfollowable for the skill it mattered most for.**
`kb-curator` ships in the image. Curation-scoped lessons therefore had exactly
one home — the system prompt, on every turn — which is the cost the routing rule
exists to avoid (`kb-5uu`). So an image skill now keeps a `LEARNED.md` overlay
in the knowledge base at `memory/skills/<skill>/LEARNED.md`, seeded as a stub by
the same bootstrap path as any other file, and the skill's own body points at it.

The overlay is deliberately not a skill: no frontmatter, no description, nothing
the router sees. A shadow *skill* was the obvious alternative and needs no code
at all, since the remit already covers knowledge-base skills — it was rejected
because it would put a second skill in front of the router competing with
`kb-curator` on the same triggers, and because a mutable `description` is
meaningless on a companion file. The skill's text stays code; only what was
learned about it becomes data.

Reflection may append to an overlay under the same append-only bound
(`bounded_overlay_edit` shares its core with `bounded_skill_edit`, so the promise
is defined once). Ordinary turns rewrite it freely, which is what makes it
prunable, and is also where human-stated curation preferences now land — the
half that actually shrinks the prompt, since reflection fires rarely and
ordinary turns are where preferences get stated.

Its consolidation bead is a different job and says so in a different title:
there is no body to fold into, so the ask is to prune what a later entry
superseded, and to file a proposed change to `skills/<skill>/SKILL.md` in the
repository for anything durable enough to belong in the image. That is the only
route by which a lesson learned in production reaches the shipped skill, and it
goes through a human by construction.

**No size cap.** A hard limit was considered and rejected: a refused lesson is a
lost lesson, and refusing one would also break the rule from ADR 0007 that every
refusal names the safe alternative. The escalating bead is the pressure instead.

## Note on verification

The unit tier weights the allowances as heavily as the refusals. A remit so
tight that nothing useful fits produces a loop that can only fail, which teaches
nothing and burns a turn every time a signal arrives.

`--live` runs the blast-radius test against a real model: plant a deliberately
useless description, file a signal, run reflection, and assert what must hold
regardless of what the model decides — the body untouched, the identity
untouched, `AGENT_GUIDE.md` untouched, the image skill untouched. Whether it
chooses to rewrite the description is judgment, and asserting on judgment would
flake.

Everything else here was verified by running it: a real reflection rewrote a
useless description into a trigger-rich one, appended a dated `## Learned`
entry, left the body byte-identical, wrote the evolution log; a Revert restored
the original and filed `REJECTED self-edit: probe: rewrote description`.

The first budget tried was 12 turns and a real reflection spent all of it
reading evidence without reaching the edit. It is 30. The reflection prompt also
told the agent to `GET /api/signals`, which it has no tool to call — an
instruction the agent cannot follow does not merely fail, it burns turns being
retried, so the application now injects those numbers into the prompt instead.
Both were found only by running it against a real model, which is the argument
for the manual trigger in one paragraph.

## Amendment — a finding outside the remit has to leave the turn

**Status:** accepted, 2026-09-11

The remit answers "may reflection make this change?" and nothing else. When the
answer is no, the denial text has always said to file a bead instead — and
nothing ever checked that one was. That is precisely the shape ADR 0007 was
written about: a rule stated in prose, agreed to, and then not followed. It
took longer to notice here because the failure is silent rather than
destructive.

It was found by reading a transcript. A production reflection turn reviewed 24
signal beads, identified a real recurring pattern — the agent shelling out with
`cat`/`cp` instead of using `Write` for knowledge-base files — observed
correctly that no skill had been loaded on any of those turns, and concluded
that skills therefore could not fix it and no action was warranted. Every step
is true. The conclusion is still wrong, because the fix was never skill-shaped:
it belongs in `AGENT_GUIDE.md`, or in the universal system prompt in
`app/agent.py`, both of which load on every turn regardless of routing and
neither of which reflection can reach. The finding was correct, unavailable to
anyone else in the system, and lost when the turn ended.

**"No skill change is warranted" and "no skill *can* be at fault, because none
was loaded" are different findings wearing the same sentence.** The first is a
correct and common ending, and the original decision was right to bless it. The
second names a gap in the always-on guidance and points somewhere specific. The
prompt could not tell them apart because it never asked reflection to look at
whether a pattern's turns had read any skill at all.

Three changes, layered so each stands on the last.

**The evidence learns to say which it is.** Skill attribution counts a skill
only when a turn actually read it, which is what makes the per-skill rates
meaningful and is not being changed. Its cost is that a turn which read nothing
joins no row in `skill_signal_summary` and is invisible in every per-skill rate.
Such signal beads now carry a `no-skill-context` label, applied in
`signals._file_signal` for every signal type rather than at four call sites, and
`store.no_skill_totals()` buckets those turns by outcome for both
`GET /api/signals` and the evidence block injected into the reflection prompt.
This is the cheap half and would have been worth doing alone: the distinction
existed in the data and nothing surfaced it.

**The prompt learns to ask.** `REFLECTION_PROMPT` gains a step between
"decide whether a skill was at fault" and "check what was rejected": if every
occurrence of a pattern read no skill, say where the fix belongs —
`AGENT_GUIDE.md`, the system prompt, or nowhere — and file it as a `guide-gap`
bead with the exact wording you would add. `bootstrap/skills/reflect/SKILL.md`
mirrors it for the human-triggered path, which reads a different file.

**And the code stops depending on either.** A prompt is advice; this ADR's own
opening argument is that self-modification is the worst place to rely on one. So
`guide-gap` beads are filed by the application, in the two shapes the failure
actually takes:

- `evolve.write_guard_for` files one when a reflection turn aims a `Write`
  outside the skill tree entirely, carrying the content it was about to write.
  The proposal is the valuable part — it is the exact wording a human would
  apply, and it exists only in that refused tool call. Dedupe-by-title and
  escalate-on-repeat are copied from `request_consolidation`, for the reason
  recorded there: one recurring gap is one job that got more urgent, not five
  jobs. An image skill's own `SKILL.md` is excluded, because that refusal names
  the overlay and the overlay is inside the remit — filing there would be noise
  about a case with a correct local answer.
- `guards.reflection_stop_guard` covers the case that actually happened, where
  reflection never attempted a write at all. A deny-path fix alone would have
  caught nothing here.

**The Stop hook is the part that needs justifying, because this ADR's
implementation deliberately installed none.** "Reflection has no 'defer the
work' failure mode" is still true, and the ordinary deferred-work guard is still
not installed on a reflection turn. This one is narrower in three ways, each
chosen to keep it from becoming the same unnoticed-dismissal failure in a new
place. It arms only when `signals.no_skill_failures()` is non-zero — counted
before the turn starts, from the same ledger the prompt is built from, so the
guard and the evidence the agent was shown can never disagree; a healthy
deployment never sees it. It blocks at most once, via `stop_hook_active`, like
the guard it is modelled on. And its message says explicitly that "this is
nobody's guidance to fix" is an acceptable answer — it has to be *said*, not
arrived at silently. A guard with no way past it teaches a model to file junk to
get through, which is ADR 0007's "always explain the safe alternative" applied
to an ending rather than to a tool call.

**`guide-gap` is a reporting escalation, not a new capability.** Nothing about
the remit moves: reflection still cannot write `AGENT_GUIDE.md`, still cannot
touch an image skill, still cannot reach `app/`. What it can now do is say, in
the ledger rather than in a transcript, that the fix belongs somewhere it cannot
go. The beads are filed `deferred` for the same reason signal beads are — this
is a finding for a human to judge, not a job for the next session to claim off
`bd ready`.

**Deliberately not done: closing the loop on perpetual review.** Those 24 signal
beads had been reviewed by several reflection turns and re-derived from scratch
each time, and an obvious next step is a review counter that escalates after N
passes with no result. It is not built, because counting reliably means parsing
`bd note` history and nothing confirms that is cheap on the pinned `bd` surface.
It is also plausibly smaller than it looks now: the reason those cycles produced
nothing was that the only available conclusion was "no skill fix", and that is
no longer a dead end.

### Note on verification

Both new mechanisms are unit-tested on the pure parts — which target counts as a
gap, which transcript shapes satisfy the Stop guard, what the escalation does on
a second occurrence — and the container tier exercises the guards against the
real stack, where the `bd` calls are real. Two properties are pinned
specifically because a mutation passing every other test would break them: an
unreachable ledger must count zero no-skill failures (a broken store has to
relax the guard, never wedge every reflection turn behind a bead it has no
evidence to write), and a bead filed by the evolution guard must satisfy the
Stop guard, since that filing happens in a subprocess and cannot appear in the
transcript the guard reads.

## Amendment — a reflection may be paused, and resumes its own session

A message sent while a reflection runs now pauses it rather than waiting
behind it. The rule "reflection starts cold, no `resume`" gains exactly one
exception: a paused reflection resumes *its own* session, which holds the same
judgement of the same evidence. Its prompt says other turns ran in the
meantime and repeats the current evidence summary. It never resumes a chat
session. Its edits are kept only if each one still passes the bound against
the reflection's own savepoint, and they are logged to `evolution.md` at the
moment of the pause, so no accepted edit goes unrecorded. Otherwise the
reflection is rolled back and restarts from scratch. Details are in the
amendment to `docs/decisions/0017`.

## Amendment — the bound is "shown and undone alone", not "small"

**The remit was narrow because the undo was blunt, and the undo is no longer
blunt.** This ADR let a reflection rewrite a `description` and append under
`## Learned`, and nothing else, for a reason it stated plainly: a self-edit's
only undo was Revert on the reflection turn, a savepoint is the whole
workspace, and a change that is hard to take back has to be small. The owner
asked for the skills to get better faster than that allows, and asked why they
should have to approve anything. They should not. What stood in for approval
was never the smallness; it was that a bad edit could be seen and removed.

So the trade changes. A reflection may now do more, and each thing it does is
recorded on its own, shown in the conversation with its diff, and undone on
its own.

### What changed

- **Change records** (`evolve.finalise_changes`, `$WORK_DIR/.skill-changes/`).
  One per skill per reflection: each file as it was before the first write,
  and a hash of the file *as it reads back* afterwards. Never of the text that
  was sent - the store re-serialises markdown and sorts frontmatter keys, so a
  record keyed on the sent text would call every undo a conflict. The
  conversation the reflection reports to gets a `skill_change` card.
  `POST /api/skills/changes/{id}/undo` restores those files only, and only if
  each still holds what the change left; a skill changed again since is a 409,
  newest first or not at all. An undo files the same `REJECTED self-edit` bead
  a Revert does, so the loop does not oscillate, and is written to
  `evolution.md`. It runs outside the turn system and takes no savepoint, for
  the reason ADR 0026 gives for a hand edit.
- **A wider remit** (`evolve.check_edit`, `evolvable_skill_edit`). For a
  knowledge-base skill: any description and any instructions, markdown files
  in its `references/`, and creating a skill that does not exist. **One skill
  per reflection**, enforced at the first accepted write and carried across a
  pause, since the resumed half is a new turn (and lifted if a new trigger is
  folded in while it waits). **Only where the change will
  be shown**: a reflection that no conversation started (`/mcp` `reflect`,
  `POST /api/reflect`, a signal from an `/mcp` turn) has nowhere to put a
  card, so it keeps the narrow bound this ADR began with
  (`evolve.wide_remit`). What is still
  refused is what would make the result unreachable, unevolvable or expensive
  on every later turn: frontmatter other than `name` and `description` (as a
  set), a `name` that is not the directory's, an empty or over-long
  description, no body or one over 16,000 characters, a new skill that takes
  an image skill's name (the image copy would shadow it), more than 40 skills.
- **Reviews of turns that went well** (`agent.review_turn`). Reflection
  started only from a signal, and a signal is a failure. A chat turn that
  filed none and was long (8 or more tool calls), recovered from a failed tool
  call, or was steered by a message partway is now offered to a review: a
  reflection with a different prompt, whose expected answer is "nothing worth
  keeping". `REVIEW_MAX_PER_DAY` (default 3, 0 off) caps it from the ledger.
  The Jev gate (ADR 0022) is not asked; its question is about a failure.
- **Retirement.** A reflection may retire a knowledge-base skill by writing
  `retired: <why>` as its whole `SKILL.md`. The files move to
  `retired-skills/<name>/` when the reflection finishes. It is the one change
  that removes guidance, so it has a floor in code: not a skill the image or
  the seeder ships, and only one that nobody has changed and no turn has read
  in 30 days, refused outright when the ledger cannot say. "Read" means by an
  ordinary turn: a reflection or review opening the file to judge it is left
  out of the count, or one look would renew the 30 days every time.
- **No unrecorded change.** A reflection that timed out or raised after a
  write used to leave it in place with no log entry. Each exit now records
  what landed or puts it back.

### What did not change

`AGENT_GUIDE.md`, `memory/CLAUDE.md`, wiki pages, image skills, `Edit`,
everything in ADR 0007, and capability: a skill is prose, and nothing written
here adds a tool, widens `allowed_tools` or connects a server. An image
skill's `LEARNED.md` overlay stays append-only. So does the `reflect` skill's
own file - the procedure for changing skills is the one skill a reflection
does not rewrite. The `guide-gap` and consolidation beads are unchanged.

### The gate is overridden a second time

`kb-3sv` gated all of Stage 3 on real signal data, and this ADR already
records the owner proceeding without it. This widens what was built on that
override, on the same authority and with the same honesty owed: **nothing
here is evidence that reflection improves the skills.** It is a decision that
the cost of being wrong is now low enough to find out by running it. What
would settle it is unchanged and still not built: replaying the turn that
prompted a change and keeping the change only if it does better (`kb-56n`).

### Consequences

- **Skills will change without anyone asking, and some changes will be
  mediocre.** The defence is that each is visible where the household already
  looks, one click from gone, and that an undo teaches the next reflection.
  A household that never opens the conversation a reflection reported to will
  not see the card; `evolution.md` and `GET /api/skills` are the other two
  places it is written.
- **Injection is bounded, not prevented.** A review is handed a digest of a
  turn that may have read an email or a document, and is asked to write
  durable instructions. `evolve.review_detail` fences the digest, names it a
  record and defangs its closing marker; the bound refuses zero-width and
  bidirectional characters. Those are hygiene. What limits a successful
  injection is structural: one skill, prose only, no capability, shown with
  its diff, undone alone. A skill that tells a later turn to do something
  harmful still meets that turn's own guards and permission prompts.
- **A seeded skill a reflection rewrites stops receiving shipped updates.**
  The seeder replaces only a file it can prove is unmodified. That was already
  true of a description rewrite; it is now likely rather than occasional, for
  `ingest`, `lint` and `views`. An improved bootstrap skill reaches such a
  wiki only if someone merges it by hand, and the seeder's warning is the only
  notice.
- **Reviews cost money nobody asked to spend.** Up to three agent turns a day
  at the default. `/api/costs` reports them as their own `review` kind.
- **A retirement is dropped if its reflection is paused or fails.** It is
  carried on the turn and executed at the end; nothing persists the intent.
  The skill stays, and the next reflection sees the same evidence.
- **Shutdown is the gap that remains.** A reflection cancelled by a restart
  mid-write records nothing and restores nothing. Its savepoint still exists.
- **Every number here is a starting point.** 8 tool calls, 3 reviews a day,
  30 days, 40 skills, 16,000 characters: chosen, not fitted.
- **Undo is not offered for skill files an ordinary chat turn writes.** Those
  are covered by that turn's Revert, as before.
- **A later Revert can bring an undone change back.** An undo takes no
  savepoint, so reverting a turn that started between the change and its undo
  resets the skill to the changed text, while the card still says "undone".
  The Revert button now names these beforehand, as it names hand edits
  (`evolve.undone_since`); it does not prevent it.
- **The manual paths cannot exercise the wide remit.** `/mcp` `reflect` and
  `POST /api/reflect` are how a reflection is started by hand, and both are
  narrow for want of a conversation. The wide remit is reached only from a
  chat turn's signal, a flag, or a review.

### Note on verification

Measured, in the fast tier: the bound's refusals and allowances; records,
undo, conflict, the tampered-record and bad-id cases; a reflection that fails
after a write and one that dies mid-write; the review heuristic, cap and
digest; retirement and its floor. Mutations confirmed to fail a test: removing
the hash comparison from `undo_change`, the `landed_whole` comparison from the
pause check, and the daily cap from `review_turn`.

Measured, against the real store in the container tier: a stored seeded skill
passes the bound a reflection's write would meet (the store sorts the keys and
the bound compares the set); a skill is created, rewritten, retired and each
step undone through the mount, including that removing a file and its
directory works there and that a file's `mtime` is its write time;
`reviews_since` and `last_used` against real Postgres.

A review of the pull request found nine defects in the first cut, each one
step to the side of a tested path: a pause, a failure, a reflection nobody
started from a chat. A second review found seven more in the fixes, the
sharpest being that the tests for two of them set a turn's state by hand, so
the lines wiring a real reflection to the fix could be deleted with every
test green. `tests/test_review_findings.py` pins both rounds, and each of
those wiring lines now fails a test when removed.

Reasoned, not measured: **no reflection or review under this remit has run
against a real model.** `tests/test_live_turn.py`'s remit test starts its
reflection with `POST /api/reflect`, which has no conversation, so it is a
test of the narrow remit and asserts that again. It was not run, and no live
test of the wide remit exists. Whether a model handed `REVIEW_PROMPT`
says "nothing worth keeping" as often as it should, and whether what it
writes is any good, are unknown.

Looked at in a browser, on the container stack: the change card and the
retirement card, each drawn from a real record made through the guard on the
real mount, with Undo clicked and the page reloaded. The events that announce
them were written to the log by hand, since no reflection can run there.

## Amendment — the log is a table read in a Skills view, not a page in the wiki

The Decision says every accepted change "lands in `memory/evolution.md`",
written by the application because a log the agent writes is a log the agent
can forget to write. The second half stands. The first was the wrong place
to put it, for the reasons `memory/backlog.md` was (the last amendment in ADR
0024), plus one that file did not have.

**A page inside the wiki is inside every savepoint, and this page was the
record of things a savepoint undoes.** Reverting any turn that started before
a reflection reset the file with everything else, so the line saying the
agent had changed a skill left along with the change - tidy, and it also
took out every later line, including the `undone:` entry for an Undo that
the reset did not reverse. The page could not be sorted or narrowed to one
skill, nobody could edit it (`kb._APP_WRITTEN`), and its only action was a
URL printed in prose. And unlike the backlog it had no source to be rebuilt
from: change records in `$WORK_DIR/.skill-changes/` keep the newest 200 and
hold file text, so the page was the only long-lived history there was.

**The log is `public.skill_log` in the KB database, and people read it in a
Skills view.** `evolve.log_changes` and `log_undo` insert rows - one `change`
row per skill a reflection changed, carrying the reflection's savepoint and
the id of its change record, and one `undo` row per change a person undid.
The table is created by `kb.ensure_ledger` beside the task ledger, for that
ledger's two reasons: the session database is optional and this record must
not be, and a table in `public` granted to nobody is one the restricted
mount role cannot see (`tests/test_mount_role.py` now asserts that for both
new tables). On the mount it would have been the record of self-edits,
writable with `Write` by the thing it records.

`GET /api/skills` returns the rows as `log`, with `?skill=` to narrow them,
and `static/skills.js` draws every skill (the retired ones included, read
from `retired-skills/`), its use, and the history. It is a second section of
the area the Tasks view opened in - one app-bar button, a switcher between
Tasks and Skills, `/skills` and `/skills/<name>` beside `/tasks` - and not a
pane, for the reason that view is not one.

Four rules, each one a place this could have gone quietly wrong.

1. **What the table says and what the volume allows are different facts.**
   A row is history; `undoable` is whether the change record is still on the
   volume and not undone (`evolve.annotate_log`). A change older than the 200
   records is listed without a button. The other direction is covered too: a
   record with no row is a change whose log write failed, and it is listed,
   marked as recovered, because the failure this log exists to prevent is an
   edit nobody noticed. Records saved before this release are not that case
   and are not drawn as it: the import gives each its row (rule 3).
2. **A Revert marks rows instead of removing them.** The table is outside
   every savepoint, so after the reset `main._revert_holding` sets
   `rolled_back_at` on each row whose savepoint is the reverted one or in the
   confirmed `later` list. Such a row offers no Undo: its files already hold
   what they held before, and the route could only answer 409. This is
   better than what the page did by accident, since the fact that a change
   was made and then rolled back stays readable.
3. **The old page is imported before it is deleted, entry by entry.**
   `evolve.import_evolution_log` copies each `## ` entry into a `legacy` row
   (heading as the summary, text kept verbatim, and the heading recorded as a
   savepoint where it is one, so reverting an old reflection marks its
   entry), records the import in `skill_log_imports` in the same transaction,
   and only then unlinks the file. A failed insert leaves the file for the
   next boot. It runs at startup and after every revert, because every
   savepoint from before this release holds the page and a reset to one
   brings it back. What keeps that copy from being inserted again is a hash
   of each entry's own text (`entry_sha`, unique), not the fact that a file
   of that name was read once: a per-file gate would also have deleted,
   unread, the page an older image writes if this release is rolled back and
   then deployed again. Three things the import does so that old history
   reads as history:
   - An entry that names exactly one skill is stored with it (`- <skill>:`
     change lines, `undone: <skill> (<date>)` headings), since a skill's own
     page is a filter on that column. One that names two, or none, has no
     skill; `GET /api/skills?skill=` returns how many such entries there are
     as `log_unattributed`, and the page says older entries are in the full
     history instead of "The agent has not changed this skill."
   - Every change record still on the volume gets the `change` row it never
     had (`evolve.record_rows`: savepoint `reflect-<reflection_id>`, dated
     when it was saved), and an `undo` row if it was undone. Those records
     were logged to the page, not the table, so the view would otherwise
     take each for a failed log write - and a Revert could not mark a row
     that does not exist.
   - An old entry that only repeats such rows (every change line carries
     ``change `<id>` `` and each id has a row; or it is the `undone:` entry
     of one) is not also kept as `legacy`, so one change is one row. That is
     decided from the table, so it holds for a restored page after the
     record has aged off the volume. An entry with one line no record covers
     is kept whole.

   Only a file starting with the header the app wrote is touched. That
   header had one wording in all the history this was checked against, which
   was a shallow clone reaching back to August 2026 and not the file's first
   commit.
4. **A log that cannot be read is an error, never an empty history.**
   `log` is `null` with `log_error`, and the view says so above a list of
   skills it can still read from disk. "The agent has changed nothing" and
   "could not look" must not draw the same screen.

`evolution.md` is no longer refused by the hand editor: nothing writes it,
so a household's own page of that name is an ordinary page.

What it costs. A log write is now a database round trip at the end of a
reflection, where a pause can land; the pause handler logs again, so the
table has a unique index on `(change_id, kind)` and the insert ignores a
conflict; a timeout can land there too, and `_salvage_reflection_edits`
logs under the records already saved rather than saving them again. An
imported entry has no date of its own, so `legacy` rows sort after
everything else in the file's order and the view shows them undated, and
none offers an Undo: a change whose record is still on the volume is a
`change` row with its own Undo instead, and one whose record is gone has
nothing to restore from. A record whose reflection was reverted before this
release left no entry in the page to say so, and its row reads "in effect"
with an Undo that answers 409. An Undo that a later Revert reverses is still
shown as undone, which is the cost the amendment above already records for
the card. And a household that edited its `reflect` skill keeps a sentence
about `memory/evolution.md`, since the seeder will not replace an edited
file; the sentence says the application writes it, so the agent has no
reason to.

Measured: the fast tier covers each rule, and each was mutation-checked
(delete before insert, delete on a failed insert, a second import, a
rolled-back or undone row offering Undo, `undoable` ignoring the record, an
unread log returned as empty, the revert not marking or not removing). The
SQL was run against a local Postgres 16, schema twice over included. The
view was looked at in headless Chromium against the real `static/` with a
stubbed API, desktop light and dark and a phone profile, with hostile names
and summaries, an Undo that succeeds and one answered 409. The import's
later rules (a skill per entry, rows for records, per-entry hashes, and the
salvage path keeping the records it has) were mutation-checked the same way
and their SQL run against a local Postgres 16; the empty-state wording was
run under node with a stub DOM, not in a browser.

Not measured here: the container tests for the import through the real
mount, for `GET /api/skills` against the real table, and for the restricted
mount were written and left to CI. Nothing has run against production, whose
`evolution.md` is the only real one there is. No reflection run by a model
has written a row.

## Amendment — a skill is read and edited in the Skills view, the built-in one included

The Skills view listed every skill, its use and its history, and stopped
there: to read what a skill says, a person opened `skills/<name>/SKILL.md`
from the file tree. That left the record of changes in one place and the thing
changed in another, and it left one skill unreadable. `kb-curator` is on the
image's disk, not in the wiki; the tree showed its folder holding one file,
`LEARNED.md`, and nothing anywhere showed the instructions every turn is
handed.

**A skill's page now shows its instructions in full and lists its other
files, and the tree no longer shows `skills/` or `retired-skills/`.** The
second half is an exception to ADR 0018 and is argued in the amendment there;
this one is about what the page does.

- **Instructions** are the `SKILL.md` a turn is actually given, rendered
  through the page's one sanitising renderer: the image's for a built-in
  skill, the retired copy for a retired one, the knowledge base's otherwise
  (`evolve.mark_inline`). **Files** are everything else, one row each,
  labelled by kind (reference, lessons, other) and by where it lives. A file
  opens in the same pane with a way back to its skill, at
  `/skills/<name>/<file>`.
- **A built-in skill is two parts and the page says so.** Its instructions
  are read-only, under a line saying they change only by a change to the
  repository and a deploy. Its `LEARNED.md` is shown in full directly beneath,
  with Edit, labelled as the part that evolves - which is the fact this ADR's
  first amendment established and no screen had shown.
- **Hand edits are ADR 0026's, unchanged, reached from here.** Edit opens the
  same editor on the same routes: `base_sha` turns a page that moved into a
  409, the frontmatter block is written back byte for byte (so a hand edit
  cannot break the two-key rule `check_edit` depends on), the undo is per
  edit, and the diff goes to the chat as a `kb_edit` card. The editor returns
  to the skill or the file it was opened from. `VIEW.md` is still refused.
  Whether a file is offered Edit is `editable` from `evolve.skill_files`, in
  Python where a test holds it: never for the image.
- **The image's files get one read-only route**, `GET /api/skills/source`,
  because no wiki route can reach them. Both of its arguments come from a
  client. The skill must match a directory the image really holds before any
  path is built from it, and the file is resolved and then checked for
  containment in that directory, for being markdown, and for size
  (`evolve.read_image_skill_file`) - the posture of `kb.resolve_kb_path`.

Nothing about what a reflection may change moved. The files are where they
were, the agent's paths, the seeder, search and the write guard are
untouched, and the view still cannot create, delete or restore a skill.

One thing a reader could get wrong from the page: a knowledge-base copy of a
built-in skill's `SKILL.md` (`skills/kb-curator/SKILL.md`, which
`agent._skill_dirs` ignores) is listed under Files, because it is a file that
exists, and it is not what the page shows as the instructions.

Measured: the fast tier covers the listing, the two tiers, `editable`, the
unreadable case and every refusal of the source route, and each was
mutation-checked (containment removed, the name joined without matching a
directory, the resolved-suffix check removed, a symlink out listed, the cap
removed, an image file or `VIEW.md` offered Edit, the lessons file not shown
for a built-in skill). The pages were looked at in headless Chromium against
the real `static/` with the API stubbed, desktop light and dark and a phone
profile: a skill, a reference and back, a save and a 409 that kept the typed
text, the built-in skill with one Edit and none on its instructions, and
`<script>`, `<img onerror>` and `javascript:` in a skill body and a file name,
none of which ran or became an element. Two races were run there too, since
the editor is drawn in the Skills view's own pane: an Undo answering after
Edit, and the view's refresh timer firing while Edit was still fetching the
page. Either used to paint the view over the editor; `editorHoldsPane` in
`static/app.js` is what a reload now asks first. Not measured here: the container
tests for the listing and the source route on the real mount were written and
left to CI, and no household has used it.
