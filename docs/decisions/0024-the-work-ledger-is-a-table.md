# 0024 — The work ledger is a table, and the agent gives up its shell

**Status:** proposed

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
