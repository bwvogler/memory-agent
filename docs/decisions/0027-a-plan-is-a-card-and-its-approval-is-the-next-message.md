# 0027 — A plan is a card, and its approval is the next message

**Status:** accepted

## Context

Every turn here acts at once. `permission_mode` is `acceptEdits`, so asking
for a reorganisation of forty pages gets forty pages rewritten, and the only
review is after the fact: read the result, and Revert if it is wrong. Revert
is workspace-wide and takes every later turn with it (ADR 0003, ADR 0009), so
"try it and undo" is an expensive way to find out the agent misread the
request.

Claude Code has an answer to this: plan mode. The agent researches without
changing anything, presents a plan, and a person approves it, or says what to
change, before any work starts. The request was to bring that here, with the
plan viewable and commentable in the app.

The CLI's own mechanism is `permission_mode="plan"` plus the `ExitPlanMode`
tool. Two things argued against building on it. Its behaviour with no terminal
could not be measured where this was written - no API key and no container -
and the documentation does not settle whether a headless `ExitPlanMode`
reaches `can_use_tool`, what its input holds, or which mode an approval
returns to. And the one comparable built-in this project did measure,
`AskUserQuestion`, resolves at once with empty answers (ADR 0013). A plan that
"approved itself" the same way would be worse than no plan mode.

The second question was how a decision travels. A question and a permission
prompt block the running turn on a future. A plan is different in ways that
matter here: reading one takes minutes, a waiting turn holds the whole
instance (one turn at a time), and both directions of a timeout are wrong for
a plan someone is halfway through reading.

## Decision

Plan mode is three pieces of this app's own code.

**A tool.** `mcp__ask__propose_plan` (in the `ask` server, beside `ask_user`)
appends a `plan` event carrying the markdown and returns immediately, telling
the agent to end its turn. It never waits on anyone. It is allowlisted, since
showing a plan is itself the request for approval. `EnterPlanMode` and
`ExitPlanMode` join `AskUserQuestion` in `disallowed_tools`, so a plan takes
one path.

**A guard.** `Turn.plan_mode` is set when a message was sent in plan mode, and
by `propose_plan` the moment a plan is shown - so a plan volunteered mid-turn
cannot then be carried out anyway. While it is set, `guards.plan_guard_for`
refuses every file-editing tool, anywhere. It is never cleared within a turn.

**A decision that is a message.** `POST
/api/conversations/{id}/plans/{plan_id}` reads the plan from the
conversation's durable log and takes `approve`, `revise` or `reject`, with
comments that each quote the passage they are about. An approval or a request
for changes becomes the conversation's next message through the same path a
typed one takes (`main._submit`): started, queued behind a busy instance, or
refused when the queue is full. Approval starts an ordinary turn; comments
start another plan-mode turn. The plan text rides along as a model-only note
(`Pending.note`), so the turn does not depend on the SDK session having
resumed. A `plan_resolved` event closes the card for everyone.

In the UI, a `Plan` chip in the composer sends the next message in plan mode.
The card renders the plan, puts a comment button on each list item and
top-level block, and offers Approve, Send comments and Discard. Approving
turns the composer's chip off, as it does in Claude Code.

## Consequences

- The work a plan describes runs as its own turn with its own savepoint, so
  reverting it undoes the execution and not the planning.
- A plan can be decided after its turn ended, after a restart, from another
  device, or by the other household member - the same rule ADR 0017 set for
  questions. Either person's approval starts the work.
- A plan is decided once. The check and the in-memory mark sit with no
  `await` between them, and the durable `plan_resolved` covers a restart.
- A newer plan in a conversation marks an undecided older one `superseded`.
  That list is in memory, so after a restart two undecided plans can both
  show live buttons; approving either works, because each carries its text.
- Approval costs a second turn: a new CLI process and a resumed session. That
  is the price of not holding the instance while someone reads.
- A plan-mode message and a plan decision are never injected into a running
  turn that may write (`Pending.injectable`); they queue and get their own.
  The one exception is a further plan-mode message into a turn that is
  already planning.
- What the guard does not cover is stated rather than implied. `bd` still
  runs in a plan-mode turn. A tool outside `allowed_tools` - a web fetch, a
  calendar write - still reaches a person as a permission card, and the
  message tells the agent not to act outwardly. An `/mcp` or reflection turn
  has nobody to show a plan to; the tool says so and does not freeze it.
- The agent may propose a plan unprompted. The prompt asks it to do so
  sparingly, and whether it over- or under-uses that is not yet known.

## Note on verification

The fast tier covers the tool, the guard, the route and the message path
(`tests/test_plans.py`), including approval after the in-memory state is gone
and two approvals of one plan. The card was driven in a headless browser on a
desktop and a phone viewport against the real `static/` files with the API
and event stream stubbed: commenting on a step, sending comments, approving,
and a card closing only on `plan_resolved`.

Not verified: a real agent turn. No key or container was available, so
whether the model calls `propose_plan` when told to, stops afterwards, and
carries an approved plan out faithfully is untested - as is the claim that
the two CLI plan tools are harmless to disallow. A `--live` test that sends a
plan-mode message, asserts a `plan` event and no write, approves it and
asserts the write, is the missing check.

## Amendments

### The plan is read in the centre pane

The first cut drew the whole plan inside the chat column, capped at 60% of
the viewport - the narrowest place on the page for the longest thing a turn
produces. The chat now holds a one-line chip with the plan's title and
status, and the plan itself opens in the centre pane with its comment
controls and buttons.

A plan that has just arrived opens there on its own, as an agent write does,
with the Article-tab dot on a phone and never over an unsaved hand edit. A
replayed one does not: the open is deferred and requires the plan's turn to
be still running, so a reload does not keep replacing the page someone
opened with an old undecided plan. The chip is always the way back. The pane
has no URL for a plan, so Back and a reload return to the wiki page.

Checked the same way as the card: a stubbed headless browser, desktop and
phone.

### The plan is laid out as a page

In the pane the plan had kept its chat-card look: a bordered box inside the
article column. It is now a page like the others there, with three things a
wiki page does not have: a tonal header carrying the title and the plan's
status, the top-level steps drawn as a numbered track, and a decision bar
that stays at the foot of the pane on a large screen (it scrolls with the
plan on a phone, where it would cover a third of it). The header is a `div`
because `app.css` styles the bare `header` element as the app bar.

### What a critique of the page changed

Looked at in light and dark, desktop and phone, with a longer plan than the
first screenshots used. Dark mode needed nothing: every colour is a role.
Four things did. The pinned decision bar hid a comment editor opened near
the foot of the pane, so the editor now scrolls clear of it and the overall
note is one line until used. A comment button on every block read as a
column of icons, so with a mouse they appear on the innermost block pointed
at, and on touch they stay visible at 44px. A loose list's paragraph margins
made step gaps uneven. And the header's corners were rounder than the pane
that holds it.

### Three things a review of the pull request found

**Plan mode refused four edit tools and left the shell to the CLI.** The
record above said a tool outside `allowed_tools` "still reaches a person as
a permission card". For Bash that is not this app's to promise: CLAUDE.md
already records that the CLI approves some commands itself, ahead of the
callback. So a plan-mode turn now runs no shell command but a single `bd`,
with no pipe, redirect, chaining or substitution, whether or not the command
would have changed anything. Whether the pinned CLI would in fact have
auto-approved `mv` under `acceptEdits` was not measured, and no longer needs
to be.

**A queued decision was recorded as made.** `plan_resolved` was appended as
soon as the message was accepted, including when it only joined the queue.
Cancelled there, dropped by a failed start, or lost to a restart, it left a
plan that read "approved", had done nothing, and refused a second approval.
The event is now appended when the message gets its turn. Until then the
plan is held by the in-memory `decided_plans` mark (a second decision
answers 409, saying one is queued), and each way a queued message can end
without a turn clears the mark.

**An ordinary message joined a plan-mode turn.** The rule was one-way. A
message sent with the chip off while a plan-mode turn ran in the same
conversation was injected and silently could not write. It now waits for a
turn of its own.

### The shell rule is an allowlist, after a blocklist failed twice

"A single `bd`" was first enforced by refusing operators, and a review
walked three things through it: a `#`, which the tokeniser dropped as a
comment along with the `; rm a` behind it; an apostrophe inside a comment,
which the quote scanner read as opening a quote; and bash's `$'...'`
quoting. `guards._one_plain_command` now names what may appear outside
quotes (letters, digits, spaces and `- _ = . , : / @ +`, plus a
backslash-newline continuation) and refuses everything else, so the
question is no longer whether every dangerous character was thought of.
Inside double quotes `$`, a backtick and a backslash are all refused;
single quotes hold anything. (The first allowlist looked for `$(` there, and
the next review split it with a backslash-newline, which the shell removes.
Looking for a pattern inside a string the shell rewrites was the blocklist
mistake again, one level in.)

`bd` can itself write a file or a directory where it is pointed (`export
-o`, `setup`, `worktree`, `dolt set data-dir`), so the verb is an allowlist
too: `guards._BD_PLAN_VERBS`, the ones that read the ledger or write only to
it, checked against `bd <verb> --help` on the pinned 1.2.2. The verb must be
the word straight after `bd`, and `-C`, `--db`, `--global`, `--profile` and
`create`'s `--repo` (which makes a `.beads` directory where it is pointed,
found by reading `bd`'s source at the pinned tag) are refused. The tokens checked are the arguments `bd` receives: the scanner
removes each backslash-newline as the shell does before tokenising, because
`ex\`+newline+`port` is `export` to the shell and was not to `shlex`. A
`bd` upgrade that gives one of these verbs an output flag would reopen this,
which is one more reason the pin is exact. A differential fuzz ran every accepted command of 120,000 random
ones under bash and sh with stub binaries: each ran `bd` once and created
no file. A random fuzz did not find the backslash-newline case; a directed
input did, so a clean fuzz is evidence and not proof. The cost is that
`'it'\''s'` and `"say \"hi\""` are refused; the refusal says to use
single quotes instead.
