# 0023 — A second household is a second deployment, not a second tenant

**Status:** accepted

## Context

Someone outside this household wanting their own wiki is the obvious next
request, and the obvious shape for it is the wrong one: key a database by login
email and route each request to it inside the one running process.

That shape does not fit what the application has become. ADR 0012 and ADR 0017
moved it deliberately from "users" to "a household": conversations are a shared
log, any allowlisted member may answer, stop or revert any turn, and the Google
credentials behind the catalog are one household's (ADR 0015). Keying by email
would put two people who live together into two wikis. The unit that needs
replicating is the household, and inside one process almost nothing is keyed by
it.

**Nearly everything that matters is instance-wide, and each item is a place a
tenant boundary would have to be invented.** Read off the code:

- `entrypoint.sh` runs one `tigerfs mount "$KB_DATABASE_URL" "$KB_MOUNT"`, and
  `kb.workspace_root()` is derived from that one path.
- `kb._pool` is one pool on one database; `kb_chunks` lives beside the wiki in
  it (ADR 0020).
- `GIT_DIR` is one `$WORK_DIR/kb.git`, so a savepoint is the whole workspace
  (ADR 0003, ADR 0009).
- `turns.Registry.begin` admits one turn for the whole instance.
- No table in `session_store.SCHEMA` carries a tenant column, and the ownership
  checks that would have served as one were removed on purpose (ADR 0017).
- `ALLOWED_EMAILS`, `HOUSEHOLD_NAMES`, `MCP_IDENTITY_EMAIL`, `MCP_OAUTH_EMAILS`
  and the three `MCP_G*` credentials are each one value, read once into a
  frozen `Config` at import.
- Seeding, `kb.reconcile_shipped_all`, `conversations.close_orphaned_turns` and
  `/healthz`, `/api/costs`, `/api/signals` all describe "the" instance.

ADR 0009 already named this case. Its third driver for a second machine was
"real multi-tenancy... per-tenant machines with per-tenant volumes is the
natural shape — this is the one case where the split stops being a bug and
becomes the design." This ADR takes that sentence and decides it.

## Decision

**Each household gets its own deployment of the same image: its own Fly app,
volume, KB database, session database, secrets and Cloudflare Access
application. The process stays single-household, and no tenant concept is
added to `app/`.**

Three reasons, ranked. The first is decisive on its own.

1. **Isolation by construction rather than by check.** In a shared process two
   households' wikis are two directories in one filesystem namespace, and the
   only things between household A's agent and household B's pages are tool
   permissions and the hooks in `app/guards.py` — which exist because prompts
   and permissions have each already failed here once (ADR 0007). A separate
   machine has no path to the other database at all, and no credential for it.
   The same holds for the calendar and mailbox behind the catalog.
2. **It is the design ADR 0009 defends, run twice.** One machine owns one
   ledger, one `kb.git` and one workspace; "one turn at a time" stays a
   per-household limit instead of becoming a queue strangers share. Nothing in
   ADRs 0003, 0006, 0009, 0012 or 0017 has to be reopened.
3. **The hardware ceiling is per household too.** 2 GB is the suspend ceiling
   (ADR 0002) and the machine sits on it. A second mount and a second CLI
   subprocess in the same VM spend sub-second resume for everyone.

**The tenant key is the hostname, not the email.** A household is a URL; who
may use it is that deployment's own `ALLOWED_EMAILS` (ADR 0005). There is no
email-to-household map to maintain, and a person who belongs to two households
has two URLs, which is the honest picture of what they have.

**What is replicated per household:**

| Thing | Notes |
|---|---|
| Fly app and its `/work` volume | `fly.toml` is reused with `-a <app>`; the volume name can repeat, since volumes are per app |
| KB database | TigerFS workspace, `kb_chunks`, bootstrap seeded at first start |
| Session database | Conversations, outcomes, costs, Jev ledger |
| Secrets | Database URLs, the allowlist and names, MCP identity, optional Voyage / TypeSafe keys |
| Anthropic key | Per household if the bill should be; `/api/costs` is per deployment either way |
| Google OAuth tokens | One `scripts/google-auth.sh` run per household account |
| Cloudflare Access application | Its own `CF_ACCESS_AUD` and policy |

**What stays single:** this repository, the image, the `img` ledger in
`.beads/`, and one merge deploying every household.

### Rejected

**A tenant inside the process, keyed by email or by a household id.** Every
bullet in Context becomes a migration, and the result is weaker on the one
property a stranger's wiki needs. It also re-adds the access checks ADR 0017
removed, as tenant checks, on every route.

**One Fly app, one machine per household.** Shares the app's secrets across
households, which defeats reason 1, and `fly.toml`'s single `[mounts]` block
and ADR 0009's "do not `fly scale count`" both assume one machine per app.

## Consequences

**Cost is linear in households and mostly not compute.** A suspended machine
bills storage only (ADR 0002 put one household at roughly $0.50–1.50 a month).
The fixed cost that matters is two Postgres databases per household at whatever
their host charges, and model tokens dominate both.

**Operations are linear too, and that is what would change the calculus.** A
handful of households is a handful of apps. At the point where provisioning one
is a chore someone repeats weekly, or where a feature has to cross households,
this decision should be revisited rather than stretched.

**The deploy pipeline has to learn there is more than one app, and its base
must stay per app.** `.github/workflows/ci.yml` hard-codes the app URL and one
`production` environment. `plan deploy` diffs against the last commit *that
environment* deployed, so two apps sharing one environment would let app A's
success move the base past a commit app B never received — the skipped-deploy
failure that job exists to prevent, through a new door. Each household needs
its own GitHub environment, its own app-scoped `FLY_API_TOKEN`, and its own
busy-wait and health check. `scripts/fly.sh` and `scripts/google-auth.sh`
already honour `FLY_APP`.

**Every volume ledger uses the prefix `kb`, and ids are a join key.**
`kb.ensure_beads` passes one `BEADS_PREFIX`, `scripts/beads-pull.sh` preserves
ids into this repo, and a line in `docs/shipped-beads.jsonl` closes that id in
every ledger on whichever volume reads it. With two households, two unrelated
beads can carry the same id: a pull would merge them and a manifest line would
close both. The id space is small enough that this is a matter of time, not
bad luck. A per-deployment prefix has to land before a second household's
first image bead is pulled.

**The wikis diverge, and so do the agents.** Each household's reflection
rewrites its own skill descriptions and overlays (ADR 0008), and each edits its
own `AGENT_GUIDE.md`. Two deployments of one image will behave differently
within weeks. That is the feature working, but a bug report from household B
may not reproduce on household A's skills.

**A merge restarts every household.** The busy-wait keeps a deploy from
cutting off a running turn, per app; nothing yet keeps one household's wedged
turn from delaying only its own deploy rather than the run as a whole.

**Laptop access needs the app named.** `scripts/mount-kb.sh` already names the
database it mounts and the guard hook repeats it (ADR 0019); with several
databases that naming stops being a courtesy.

## Note on verification

Nothing here was run. The instance-wide list is read off `entrypoint.sh`,
`app/kb.py`, `app/config.py`, `app/session_store.py`, `fly.toml` and
`.github/workflows/ci.yml`; nobody has stood up a second app from this
repository, so "reuse `fly.toml` with `-a`" and the per-environment deploy base
are reasoned from how those files and Fly are documented to behave. The bead-id
collision is an argument from the shared prefix and the manifest's close-by-id,
not an observed collision. The storage figure is ADR 0002's, not a new
measurement, and no database host's price was checked.

## Amendment: households come first, and any one of them can later move home

The owner chose an order: support several households on Fly first, then make
it possible for any one of them to graduate to its own hosting at home. That
order settles how this ADR meets the Raspberry Pi work on the unmerged
`claude/pi-health-dashboard-8dbce2` branch, whose own ADR is "two hosts, one
live": Fly and a Pi as interchangeable hosts for *one* household, named by a
committed word in `deploy/target`.

**The unit that has a host is the household, not the repository.** One word
for the whole repository cannot say "household A on the Pi, household B on
Fly". So the registry is `deploy/households.json`, one entry per deployment,
and each entry names its own host. That file is the Pi branch's
`deploy/target` with a row per household. Graduating a household is then the
same reviewed-commit move that ADR makes for one: change that household's
`host`, after moving its data.

**What landed with this amendment is the two prerequisites the Consequences
above named, and nothing that needs a second household to exist:**

- **`deploy/households.json`**, holding today's one deployment: the existing
  app, its `production` environment, its URL and the bead prefix `kb`.
- **`scripts/deploy_plan.py`** does what the inline `plan deploy` step did,
  once per household. Each household's base is the last commit *its own*
  GitHub environment deployed. It refuses the whole registry over a duplicate
  name, app, environment or prefix, an unknown field, or a host the pipeline
  does not deploy, since an entry nothing deploys would be silently stale.
  Only `fly` is accepted until the Pi branch adds `pi`.
- **The `fly deploy` job is a matrix** over the households the plan selected,
  with its environment, token, concurrency group, app and health URL taken
  from the entry, and `fail-fast` off so one household's failure does not
  cancel another's deploy.
- **The bead prefix is configuration** (`BEADS_PREFIX`, default `kb`),
  validated by `config.validate()` against the same rule as the registry.
  `img` is refused, because that is this repository's own ledger. The deploy
  passes it from the registry with `flyctl deploy --env`, and `/healthz`
  reports it. That alone would prove only that the flag arrived, so the
  volume is the authority on the prefix instead. The prefix is fixed when a
  ledger is first created and changing it renames nothing, so at startup the
  app reads the prefix of every ledger already on the volume
  (`kb.refresh_ledger_prefixes`), a new ledger takes that prefix rather than
  the environment's (`kb.effective_beads_prefix`), and `/healthz` reports
  them as `ledger_prefixes`. The deploy job fails if any of them differs from
  the registry. So an edit to an existing household's prefix fails its next
  deploy instead of starting new users on a second prefix, and a hand
  `fly deploy` that leaves the flag out and falls back to `kb` does not change
  a household that already has a ledger. One gap stays: a household with no
  ledger yet takes whatever the environment says.

**Adding a household is then provisioning plus one registry entry:**

1. A Fly app with its volume.
2. A Neon project holding its KB and session databases.
3. The app's secrets, including `KB_MOUNT_DATABASE_URL` for a mount role made
   as in `scripts/kb-mount-role.sql`.
4. A Cloudflare Access application.
5. A GitHub environment holding that app's `FLY_API_TOKEN`.
6. An entry with a new prefix in the registry.

The first push to main after the entry lands deploys the household, because
its environment has no deployment on record.

**Graduating a household to a home host needs the Pi branch brought onto
this.** It is based on main as of #43 and conflicts with main today. Bringing
it over means:

- renumbering its ADR, since 0022 is taken;
- reading the host from that household's registry entry rather than
  `deploy/target`;
- having the Pi's pull-based deploy match only its own entry;
- running the mount role on the Pi's local Postgres, where the example
  configuration connects as a superuser that ignores grants.

The cutover in that branch, `docs/pi-cutover.md`, moves one household's
databases and volume. It already handles a session store that shares the KB
database, which is how this deployment is set up. It does not carry roles
(`--no-owner --no-acl`), so the mount role is made again on the Pi.

**Not done, and why.** No second household exists, so nothing here has
deployed to two apps. The matrix is checked by `actionlint` and the plan by
`tests/test_deploy_plan.py`, against a real throwaway git repository and a
stubbed deployment history, with the per-household base mutation-checked. The
deploy job itself runs only on main, so the first merge after this is its
first run. That run has one household, and it is the one whose behaviour must
not change.

## Amendment: the registry is public, and the way to hide it is a private deployment repo

`deploy/households.json` sits in a public repository, so each household's
app name, GitHub environment, `fly.dev` URL and bead prefix are readable by
anyone. So are the Actions logs that plan and deploy each one. That is
accepted for now, with one household. This amendment records what it costs
and what the fix would be, so the choice is made again deliberately before a
household that is not the owner's joins.

**What is exposed, and what is not.** No secret is exposed. Tokens live on
GitHub environments, and app secrets live on Fly. What anyone can learn:

- that a household uses this app, from its registry entry;
- where it is hosted, from the URL;
- that the deployment is up, because `/healthz` answers without login and is
  how Fly's own check and the deploy job read it;
- its health fields: bead prefix, which tables the mount exposes, search
  state, catalog state.

For the owner's own household that is little. For someone else's it is
information they did not choose to publish.

**Hiding the registry inside this repository was considered and rejected.**

- **As a secret,** GitHub masks a secret's whole value in logs but not its
  parts, so each name and URL would need masking separately in every job.
- **The matrix would break.** GitHub withholds a job output it judges to
  contain a secret, and the deploy matrix is exactly such an output. The
  deploy job would have to re-read the secret by opaque labels, and the
  labels still appear in the public job list.
- **flyctl names it anyway:** it prints the app name and hostname as it
  deploys.

Each of these can be worked around. Together they make a scheme where one
missed log line publishes what it hides.

**The fix, when it is wanted: a private deployment repository.** It holds:

- the registry;
- the deploy workflow, `scripts/deploy_plan.py` and its tests;
- each household's GitHub environment and deploy token.

Nothing else. Its workflow checks out this repository at a given commit and
deploys it, and its logs are private. This repository keeps the code, the
tests, CI and `BEADS_PREFIX`, which is app configuration. Nothing in it would
name a household. The same private repository can be the target ADR 0025
requires for agent-filed issues.

It also changes the Pi branch's calculus. Its "two hosts, one live" ADR
rejected a self-hosted Actions runner because a stranger's pull request to a
public repository can choose to run on it. A runner registered to a private
repository that only the owner pushes to does not have that problem, so a
household's home host could deploy through ordinary CI, with failures as
visible checks rather than a systemd unit nobody watches.

**What it costs:**

- **Two repositories to keep in step.** A merge here would no longer deploy
  by itself. The private repository needs a trigger, such as a schedule or a
  `repository_dispatch` from this repository's CI that names no household.
- **Actions minutes.** Private repositories have a monthly allowance, and
  public ones do not. The test tiers stay here and Fly builds images
  remotely, so the private repository only runs short deploy jobs.
- **A move, not a rewrite.** The planner, its tests and the per-household
  matrix carry over almost unchanged.

**Two things the move does not change, and a household should hear them
before it joins:**

- **Every household runs what main holds.** One merge reaches all of them,
  with no per-household approval or pin.
- **The operator can reach every household's data.** Each deploy token sits
  in the operator's GitHub environment, and a token that can deploy an app
  can change what runs on it. Separate deployments keep households apart from
  each other, not from the operator.

Graduating to a home host is the step that changes the second point. A
household on its own hardware pulls the image, and no credential of theirs
needs to sit with anyone else.

**When to revisit:** before a second household's entry is added, if that
household is not the owner's.

## Amendment: a household does not need its own Google account

The table above asks for one `scripts/google-auth.sh` run "per household
account". That is still one run per household, but it no longer implies an account
made for the purpose. The default is now calendar only, and one member's own
account can be the hub the others share their calendars with. A dedicated account
is needed only for a household that opts into Gmail, or whose members are in
Google's Advanced Protection Program. The credentials stay
per-deployment either way. See the last amendment in ADR 0015.
