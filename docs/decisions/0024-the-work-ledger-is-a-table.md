# 0024 — The work ledger is a table, and the agent gives up its shell

**Status:** accepted

## Context

ADR 0006 adopted beads because work discovered in a turn had nowhere to go.
That argument still holds. What has changed is the list of things this
deployment has paid for the choice of *tool*, none of which are about the idea
of a ledger:

- **The ledger is per user and the wiki is not.** `bd` finds its graph by
  walking up from cwd, so each login has a private one while
  `kb.export_backlog` writes one shared `memory/backlog.md`. ADR 0012 calls
  this a live defect and is still `proposed`.
- **It is the only reason the agent has a shell.** `Bash(bd:*)` is the single
  Bash entry in `allowed_tools`, in `agent._options` and again for reflection.
  ADR 0015 leans on that narrowness as a security boundary; the boundary
  exists to admit one binary.
- **It is an external binary with its own schema.** A retracted release
  migrated every ledger forward and the pinned one refused to open them
  (`img-4r2`). `bd create --status` stopped existing and signal capture went
  quiet, in the app and then again in `skills/kb-curator/SKILL.md`. A command
  that lives in skill prose is covered by no test tier.
- **It fails silently by design.** `kb.py` logs-and-continues when `bd` is
  unreachable, so a broken ledger and a working one look the same at runtime,
  and a stalled `bd` subprocess was one of the ways a turn wedged the
  instance.
- **It lives on the volume.** Reading it from a laptop needs `scripts/fly.sh`
  to wake the machine and smuggle a quoted command past `flyctl ssh -C`. The
  volume is unreplicated, and ADR 0006 already had to regenerate
  `backlog.md` partly to get a copy into Postgres.
- **Every volume ledger uses the prefix `kb`**, which ADR 0023 found would
  collide across households because ids are a join key.

What the agent actually uses is small: file a thing, list what is ready,
change status or priority, add a note, mark one thing as blocking another. A
dependency-aware issue tracker with a version-controlled database underneath
is a large tool for that, and the features that distinguish it are the ones
this deployment forbids — `_BEADS_OVERRIDES` exists to switch off bd's memory
and its git protocol.

## Decision

**The deployed app keeps its work ledger in Postgres tables and the agent
reaches it through an in-process MCP server, `tasks`. `bd` leaves the image,
and `Bash(bd:*)` leaves `allowed_tools`.**

**The tables go in the KB database, not the session database.** Three reasons,
the first decisive: `KB_DATABASE_URL` is required and `SESSION_DATABASE_URL`
is not, and `signals.py` already keeps bead filing in a separate `try` from
the ledger write because "losing the denominator is survivable, losing the
evidence that a turn went wrong is not." Evidence must not depend on the
optional store. Second, `kb_chunks` is the precedent for an app-owned table
beside the wiki (ADR 0020). Third, the KB database is the unit ADR 0023
replicates per household, so the ledger is per household with no prefix
scheme. Neither database is covered by a savepoint, so the ledger still does
not revert with the wiki, exactly as ADR 0006 accepted.

**Shape.** `tasks` (text id, title, body, status, priority, labels, filed_by,
created/updated/closed timestamps), `task_blocks` (blocker, blocked) and
`task_notes` (append-only). Status is `open`, `deferred` or `closed`. "Ready"
is one query: open, with no open blocker. There is one graph for the
household; who filed a task is a column, which is where ADR 0012 wanted it.

**Tools.** `mcp__tasks__add`, `list`, `update` and `note`, built the way
`mcp__wiki__search` and `mcp__ask__ask_user` are and allowlisted by name. They
are deferred behind tool search like those two, so the prompt names them (ADR
0021). Application code — signals, `evolve.request_consolidation`, the
`guide-gap` filing, the shipped-work reconcile — calls the same Python
functions directly rather than a subprocess.

**Ids are preserved.** Existing beads are imported with their `kb-` ids, so
every citation in this repository, `docs/shipped-beads.jsonl` and the copies
already pulled into the repo's ledger keep pointing at something.

**What does not change.** This repository's own `.beads/` ledger (prefix
`img`) stays on `bd`: there it is a developer tool, in git, used by Claude
Code, and none of the list above applies. Image-labelled tasks are still
created `deferred` and still travel to it (ADR 0010); only the transport
changes, from ssh into the volume to an authenticated read of the table.
Whether the agent should instead file image ideas straight to GitHub is a
separate decision and is not made here.

### Rejected

**Tasks as markdown files in the wiki.** They would be visible and editable
for free, and they would be inside the savepoint: reverting a turn would erase
the signal recording that the turn went wrong. A full-replace store is also
the wrong home for something several writers append to.

**Fix ADR 0012 and keep `bd`.** Moving the graph to `$WORK_DIR` repairs the
sharing defect and leaves every other item in Context where it is.

**A hosted tracker (GitHub Issues, Linear) for everything.** It makes the
ledger depend on a third party and a credential, and it turns every lint
finding about a household's wiki into an outbound write.

## Consequences

**The agent has no pre-approved shell at all.** With `Bash(bd:*)` gone, any
Bash command falls through to `can_use_tool`: a prompt on an interactive turn,
a denial on reflection and `/mcp`. `guards.kb_hazard` stays, since a person
can still click Allow. This is the largest security effect of the change and
it is a narrowing.

**The deferred-work guard gets a better test.** `guards._FILED` is a regex
over shell text looking for `bd create`; it becomes "did a `tasks` tool run in
this turn", read from the tool calls. The laptop path (ADR 0019) shares that
code and offers the prod volume ledger as one of its two destinations, so it
needs a route to file into the table instead of `scripts/fly.sh --write`.

**Seeded skills in every wiki will keep saying `bd`, and seeding will not fix
most of them.** `bootstrap/skills/{ingest,lint,reflect,views}` and
`skills/kb-curator` all carry `bd` commands in prose. The seeder replaces only
files still matching the hash it shipped, and reflection's one permitted edit
is a skill's `description` — so a skill reflection has ever touched counts as
human-edited and is left alone with a warning. Those skills would then tell
the agent to run a binary that is gone, through a tool that now prompts. The
migration has to rewrite the `bd` lines in edited skills deliberately, or the
change lands as the agent asking permission to run `bd` on every lint.

**`bd prime` goes, and with it `_BEADS_OVERRIDES`.** The instructions become a
short block this repository owns. ADR 0006 chose `bd prime` so the text would
track the binary; with no binary there is nothing to drift from, and no third
rule a release could add unannounced.

**Migration order matters, for the reason ADR 0012 gave.** The image that
first boots with the table must import every `$WORK_DIR/*/.beads` before any
turn can file into an empty ledger, which means `bd` stays in the image for
exactly one release, used only for `bd export`. Per-user graphs merge into
one; an id present in two of them has to stop the import rather than pick a
winner. The image that follows drops the binary and roughly the 100 MB ADR
0006 attributed to it.

**`memory/backlog.md` survives, with one of its two reasons gone.** It no
longer exists to get a copy off an unreplicated volume. It still renders in
`/kb` with no UI work, and it stops flipping between users because there is
one graph to project.

**What is lost.** Dolt's history of every field change, which nothing here
reads; `bd dep tree` and the rest of bd's reporting; and `bd import`'s
stale-skip, which currently protects a locally edited bead from an older prod
copy during a pull. The pull keeps that protection only if it still imports
through `bd` on the repo side with `updated_at` carried across.

**ADR 0009 loses one of its three reasons and keeps the decisive one.** The
ledger no longer pins the deployment to one machine. `kb.git` and scratch
still do, and the savepoint argument is untouched.

**The silence stops being structural, but only if the code chooses that.** A
table sits behind `kb._pool`'s timeouts and can be reported at `/healthz`
beside `transcripts`. Writes are not retried on that pool, so a filing that
times out must be reported to the turn rather than logged and dropped, or
this reproduces the failure it is meant to end.

## Note on verification

Nothing here is built and nothing was measured against a prototype. The
Context list is taken from this repository's own records (ADRs 0006, 0009,
0012, 0015, 0023 and `CLAUDE.md`) rather than re-observed. Two things were
checked by reading: `Bash(bd:*)` is the only Bash entry in `allowed_tools`
(`app/agent.py`, two places), and the session database is optional
(`app/main.py` reports `transcripts: unconfigured`). A grep found `bd`
commands in six app modules, five skill files, eight test files and three
scripts; that is a count of files, not an estimate of the work.

Unverified and worth settling before this is accepted: how TigerFS presents
an app-owned table in the KB database on the mount, and whether the agent's
file tools can reach `tasks` rows that way. `kb_chunks` has the same exposure
today and nobody has looked.

## Amendment: an app-owned table in the KB database is a directory the agent can write

The verification note left one thing unsettled, and settling it changes the
Decision. Measured with TigerFS 0.7.0 against a local Postgres 16, mounted the
way `entrypoint.sh` does, with a `kb_chunks` and a `tasks` table created by a
separate connection:

- **Every table in `public` appears at the mount root**, beside where
  `memory/` lives: `/mnt/kb/tasks/`, `/mnt/kb/kb_chunks/`.
- **Each row is a directory of column files** (`tasks/kb-abc/status.txt`,
  plus `.json`, `.yaml`, `.csv`). Writing `closed` to `status.txt` updated the
  row. Writing `tasks/kb-new.json` inserted a row. Removing a row's directory
  deleted it.
- **A table can be dropped with two file writes**: `DROP TABLE kb_chunks;`
  into `kb_chunks/.delete/sql`, then any write to `.delete/.commit`. The table
  was gone.
- **A second schema is no shelter.** A table in a schema named `app` was
  reachable at `.schemas/app/<table>/`.
- **Privileges are.** Mounted as a role with no rights on those tables, the
  mount came up and showed neither `tasks` nor `.schemas/app`.

None of this needs a shell. They are ordinary file writes, which is what
`Write` and `Edit` are, and `agent._options` passes
`add_dirs=[config.kb_mount, ...]` — the whole mount, not `memory/` — under
`permission_mode="acceptEdits"`. The savepoint's work tree is
`$KB_MOUNT/memory` only, so a write there is also outside Revert.

**So the Decision gains a condition: the ledger's tables must not be visible
to the role TigerFS mounts with.** The mount gets its own Postgres role, with
rights on the `tigerfs` schema and nothing else; the app's pool keeps a role
that owns `tasks` and `kb_chunks`. That is enforced by the database rather
than by a path check, and it is the only one of the candidates that is:

1. *Separate roles* — measured to hide the tables. Costs a second connection
   string, since `KB_DATABASE_URL` serves both the mount and `kb._pool` today.
2. *Narrow `add_dirs` to `memory/`* — cheap, but the system prompt points the
   agent at mount-level `.history/`, `.log/`, `.savepoint/` and `.undo/`, and
   a path allowlist is the kind of rule ADR 0007 exists because of.
3. *A `PreToolUse` guard on `Write|Edit`* — the same objection, and it fails
   open by design.
4. *Put the tables in the session database* — out of the mount where that is
   a different database, but it is optional, and in `docker-compose.yml` it
   is the same database as the KB.

**This is a defect today, not only a condition on a proposal.** `kb_chunks`
already sits in `public` in the KB database, so the search index can be
edited or dropped through the mount now. The damage is bounded — the index is
derived and reindexing rebuilds it — but an edited chunk is a way to plant
text in search results that no wiki page contains. It has no bead yet: the
session that measured it had no ledger database to file into.

What was not measured: the deployed TigerFS version (the Dockerfile installs
whatever the installer serves, unpinned), a real agent turn making these
writes, and whether a restricted role can still serve the `memory` workspace
— the workspace did not build on Postgres 16 here, so that half is untested.

## Amendment: what was done about the exposed tables, and what is still open

Production runs TigerFS 0.7.0, built 2026-06-02 — the same build the probe
above used, so those measurements describe the deployed mount. Four changes
followed, none of which needs this ADR accepted:

- **TigerFS is pinned** to 0.7.0 in the Dockerfile through the installer's
  `VERSION`, and the build fails if the installed binary reports anything
  else. What the mount exposes is that binary's behaviour.
- **`guards.workspace_guard_for`** refuses `Write`, `Edit`, `MultiEdit` and
  `NotebookEdit` aimed inside the mount but outside `memory/`, on ordinary and
  reflection turns. It is candidate 3 from the list above and carries the
  objection made there: a lexical path check that fails open. It does not
  cover Bash, which is not pre-approved for anything but `bd`.
- **`KB_MOUNT_DATABASE_URL`** lets `entrypoint.sh` mount with a different role
  from the one `kb._pool` uses. Unset falls back to `KB_DATABASE_URL`, so
  nothing changes until someone creates the role.
- **`/healthz` reports `mount_exposes`**: the names at the mount root besides
  `memory/`, read once at startup. An empty list is the goal.

**The role itself is not created, and the half that matters is unproven.**
Hiding a table from a role with no rights on it was measured. Whether such a
role can still *serve the wiki* was not: the workspace needs rights in the
`tigerfs` schema that nobody has enumerated, and TigerFS's own migrations may
need more than a read-write role has. The container tier is where to find
out, by mounting as a second role in `docker-compose.yml` and asserting
`mount_exposes == []` with the existing tests still green. Until then the
guard is the only thing between `Write` and `kb_chunks`.

One hosting detail to check before creating it: a role made through a
provider's console may be granted broad membership by default, which would
defeat the point. Create it with plain SQL and confirm what it can see.

## Amendment: a restricted mount role serves the wiki, measured

The half the previous amendment called unproven is now measured, first
locally and then by `tests/test_mount_role.py` in the container tier against
Postgres 18. The earlier claim that the role needs "rights on the `tigerfs`
schema and nothing else" was wrong in one detail that would have cost a failed
deploy: **a workspace is a table in `tigerfs` presented through a view of the
same name in `public`**, so the role also needs rights on `public.memory`.

`scripts/kb-mount-role.sql` is the five grants, and the test runs that file
rather than a copy of it. With them, a role created after the owning role has
built the workspace — the shape production will take — can read, write,
overwrite, `mkdir`, rename and delete pages, each confirmed from the ordinary
mount. Its mount root shows `memory` and nothing else, `kb_chunks` is
unreachable, and dropping the workspace or building a new one is refused by
the database ("must be owner of table memory"). The test's first assertion is
the control: the ordinary mount in the same stack does expose `kb_chunks`.

Still not exercised: the application *booting* on the restricted mount. The
probe is a second mount beside the real one, so startup seeding and savepoints
have only ever run as the owning role, and nothing here has touched Neon.
`entrypoint.sh` builds the workspace only when `memory/` is missing, so on an
existing deployment it should have nothing to create. The first production
start with `KB_MOUNT_DATABASE_URL` set is the test of that, and `/healthz`
reporting `kb_mounted: true` with `mount_exposes: []` is how it passes.

The owner's decision on this ADR's main proposal: build the tasks table, but
only after that role is live in production.

## Amendment: the first slice moves every caller, and keeps `bd` for one read

The owner's precondition is met: production mounts as the restricted role and
`/healthz` reports `mount_exposes: []`. So the first slice is everything except
deleting the binary. It ships in one PR because the alternative, moving some
callers and not others, leaves two ledgers taking writes. A task filed into
one would be invisible to a `ready` read from the other. That is ADR 0012's
defect again, between two stores this time instead of two users.

**Built.**

- **Five tables in `public`, none in `tigerfs`, granted to no one.** They are
  `tasks`, `task_blocks`, `task_notes`, `task_imports` (one row per imported
  volume ledger) and `task_shipped` (which manifest ids have been applied).
  `kb.ensure_ledger` creates them at startup with `CREATE ... IF NOT EXISTS`.
  The restricted role's grants cover the `tigerfs` schema and `public.memory`
  only, so it never sees them. `tests/test_mount_role.py` now asserts that on
  the restricted mount. Its control asserts the owning role's mount *does*
  show `tasks`.
- **Status adds `in_progress` to the three in the Decision.** Claiming is how
  a turn tells the next one that work is under way, and the import has to keep
  what bd recorded. bd's `blocked` becomes `open`, since an edge already says
  that, and the old value is kept as a note.
- **`app/tasks.py` holds the `tasks` server**: `add`, `list`, `update` and
  `note`, allowlisted by name, and named in the prompt by `agent._TASKS_GUIDE`.
  That block replaces `bd prime` and `_BEADS_OVERRIDES`, and keeps both of
  their rules. A filing that fails returns `is_error` to the turn and says
  nothing was filed, instead of being logged and dropped. Reflection gets the
  same server under `strict_mcp_config`.
- **Every caller moved.** Signals, consolidation, `guide-gap`, the backlog
  projection, the shipped reconcile, and `bd prime` injection all call the
  same `kb` functions as before: `create_bead`, `list_beads`, `note_bead`,
  `set_priority`.
  - A signal is now born `deferred` in one `INSERT`. With bd it was
    create-then-update, and between the two the evidence sat in `ready`.
  - Closing no longer checks blockers. So a refused close, the failure that
    lost `kb-b82`, cannot happen on this side.
  - The applied record moved from a per-user `.shipped-beads.json` into
    `task_shipped`. It is seeded from the intersection of the old files, so
    no shipped id gets a second note.
- **The Stop guard counts a filing tool call**, not just a `bd create` in
  shell text. `mcp__tasks__list` does not count. `guide_gap_filed` reads the
  tool's labels.
- **`Bash(bd:*)` is gone, and `bd` is refused by a hook.** A `PreToolUse`
  hook (`guards.ledger_moved_guard_for`) refuses `bd` with the tool that
  replaced each verb, before a person could click Allow on it. It exists for
  edited KB skills, which the seeder will not rewrite and which may still say
  `bd`. The refusal turns their stale prose into the right call instead of a
  permission card. Like every guard here, it fails open. Its denial counts as
  a guard denial, not a deployment defect.
- **The import (`kb.import_volume_ledgers`) runs once, at startup, before
  the shipped reconcile.** For each `$WORK_DIR/*/.beads` not yet in
  `task_imports`, it runs `bd export` (read-only) and copies everything in one
  transaction: ids, statuses, priorities, labels, notes (bd's single notes
  string becomes one note), `blocks` edges, timestamps, and the user slug as
  `filed_by`. Three outcomes are reported under `/healthz` `ledger`:
  - An id held by two ledgers, or already in the table, is **`blocked`**. The
    import writes nothing and names the ids.
  - A ledger bd cannot read is **`failed`**, and is retried on the next boot.
  - A line that does not parse also fails the import, never a skip. A source
    is never read twice, so a skipped row would be lost for good.

  New tasks still file while the import is unsettled, so signals are never
  dropped. Two things wait: the backlog, so it is not overwritten with a
  partial view, and the reconcile, so it does not record an id as absent that
  is only not imported yet.
- **The seeded skills say the tools now.** A fast test fails if any shipped
  skill shows a `bd` command line.
- **Laptop routes.** `python -m app.tasks` (`export`, `add`, `update`,
  `note`) runs on the machine through `scripts/fly.sh tasks`, with the same
  `--write` guard. `export` prints bd-compatible JSONL, so `beads-pull.sh`
  still imports through `bd` here and keeps the stale-skip. The laptop Stop
  hook now names `fly.sh --write tasks add` for wiki work.

**Not done, deliberately.**

- **`bd` stays in the image**, pinned. It is used only by the import, and the
  next release removes it along with `test_bd_is_installed_and_pinned`.
- **The volume ledgers are never written or deleted.** They are the rollback
  (below) and a record. Deleting them is a later, manual step.
- **Edited KB skills keep their `bd` prose.** The guard above handles them at
  run time. Rewriting each wiki's edited copies is left to a person, or to an
  ordinary turn asked to do it, since reflection cannot.
- **`scripts/fly.sh bd` still exists**, to read the old ledgers. Its writes
  now reach nothing that is read.

**Rollback.** An older image still works: it reads its volume ledgers, which
this one never touched. What it cannot see is anything filed into the table in
the meantime. A rollback after real use strands those tasks until a
roll-forward, and the import will not copy them back, since it reads only
volume ledgers. The tables survive a rollback and are reused as they are.

**Verified, and how.**

- The fast tier covers the logic. Mutation checks were run against it: an
  import that altered ids, an import that picked a winner, a signal filed
  `open`, the Stop guard counting `list` as filing, the Stop guard never
  blocking, the `bd` guard off, a reconcile that ignored an unsettled import,
  and `Bash(bd:*)` allowlisted again. Each one failed at least one test.
- The SQL, the import against real bd 1.2.2 ledgers, and the CLI were run
  against a local Postgres 16, outside the tiers. That run covered ids, notes,
  edges and the `deferred` status surviving; a second import doing nothing; a
  duplicate id blocking it; and `ready` excluding a task blocked by an open
  one.
- The container tests were written but not run here. CI runs them. They cover
  the restricted-mount assertion, the import, `ready`, a signal, the shipped
  reconcile and the CLI.
- No live turn has used the tools.
- Running `python -m app.tasks` over `flyctl ssh` depends on the session
  inheriting the machine's environment. That has not been tried.


## Amendment: the ledger is read in a Tasks view, and `backlog.md` is gone

**The backlog page was the only way to read the ledger, and it was the wrong
shape for it.** `memory/backlog.md` was rewritten after every turn and
reflection. It could not sort or filter, so ~95 tasks, most of them
`deferred` signal evidence, were one long page. It churned the wiki: every
turn's savepoint carried a diff of it. And because it sat inside savepoints
while the table does not, reverting a turn rolled the page back and left it
disagreeing with the ledger it claimed to show. The Consequences above kept it
because it "renders in `/kb` with no UI work"; that was the whole of its
remaining case.

**Built: a read-only Tasks view, and the page is retired in the same change.**

- `GET /api/tasks` reads every task (`kb.list_beads(include_closed=True)`),
  and `app/taskview.py` (pure, like `app/kbview.py`) filters, sorts and counts.
  `GET /api/tasks/{id}` returns one task with its notes oldest first and both
  directions of blocking, each related id with its title where the table has
  one (`kb.task_summaries`). Both report `kb.ledger_status()`, so the view
  says when the volume import has not settled and the list may be short. An
  unreachable ledger is a 503 the view shows as an error, never an empty list:
  "nothing to do" and "could not look" must not draw the same screen.
- `static/tasks.js` paints, pure in the way `static/view.js` is and to the same
  rules: DOM and `textContent`, every short value through `kbFmt`, no class or
  id built from a value, facets as `[name, count]` pairs so a label named
  `__proto__` is just a label, and no field ever becoming an href. A related
  task opens through a button that navigates within the view. The description
  and notes go through the sanitising markdown renderer every wiki page uses.
- **The default view is open work** (every status but `closed`), by priority
  then age, with `deferred` and `signal`-labelled tasks hidden behind one
  toggle. Status (including `ready`: open with no open blocker), label,
  priority, filer and a text search over id, title and description narrow it.
  Filter state is kept in `localStorage`, so a reload keeps it.

**A filter here hides tasks, which ADR 0018 forbids a view to do, and the rule
is kept in the form that matters.** 0018's objection is to an index that
*silently* omits what exists. A ledger this size is unusable without hiding
the evidence, so the condition is that nothing is hidden without saying so:
every active filter is listed with the number of tasks it hides, beside a
button that removes it, under "Showing N of M". Each hidden task is counted
once, against the first filter in a fixed order that excludes it (the toggle
first, then status, then the narrowing filters), so the counts add up to
exactly what is missing; counting "everything this filter excludes" would
count a closed signal task twice. A filter that hides nothing is still listed,
because it is still on. That arithmetic is server-side and tested, including
by mutation, rather than trusted to JavaScript no tier runs. It does not
reopen 0018 for directory views: a `VIEW.md` is written by an agent, while
these filters are set by the person looking, one click from undone.

**It is not a fourth pane.** The owner's call: the ledger is consulted now
and then, not lived in, so it does not sit beside the tree, the article and
the chat, and the phone's navigation bar does not gain an item. It is reached
from one icon button in the app bar and addressable as `/tasks` and
`/tasks/<id>`, both served the same page as `/`. It opens in the centre pane,
the way a plan does, with its own Close back to the page it replaced. That
pane over an overlay, because it already has the history, the phone
carousel and the "leave the editor first" rule, and because on a desktop the
chat stays beside it, which is where a person asks the agent to change a
task. The view is read-only; changing a task from the UI is a later step.

**`backlog.md` is no longer written, and the old copy is deleted.** Nothing
calls an export after a turn or a reflection, and `export_backlog` and its
renderer are gone. `kb.retire_backlog_page` deletes the page at startup, and
again after every revert, since a savepoint from before this release still
holds it and a reset would bring a stale copy back. It deletes only a file
that starts with the header the app wrote, so a household page that happens
to be called `backlog.md` is left alone. `kb-curator` now says there is no
backlog page and to use `mcp__tasks__list`; the prompt no longer names the
file as app-written, and it is hand-editable like any other page.

### Note on verification

The fast tier covers the filtering, the counts adding up for seven filter
combinations, the routes (503 for an unreachable ledger, 404 for an unknown
or absurd id, 503 for a fault on one task), the retirement, and a turn
writing no backlog page. Mutation checks, each of which failed at least one
test: a hidden task not counted, a zero-count filter dropped from the list,
an unreachable ledger answered with `[]`, the toggle not hiding `signal`
tasks, `ready` ignoring blockers, the retirement deleting a page without the
app's header, and a turn writing `backlog.md` again.

The container test (`GET /api/tasks` returning a task filed through the real
ledger, its detail with a note, and no `backlog.md` on the mount) was written
and not run here; CI runs it. The view was looked at in headless Chromium
against the real `static/` files with every `/api/*` route stubbed, the task
routes answered by the real `app/taskview.py` over a hostile ledger (markup
in titles and notes, a `javascript:` link, a bidi override, a 5,000-character
title, labels named `__proto__` and `constructor`): desktop light and dark,
and a Pixel 6 Pro profile. Not checked: WebKit, the real app behind
Cloudflare Access, a real ledger of production's size, and the startup
deletion against a real mount.
