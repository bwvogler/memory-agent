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

## Amendment: the machinery stays public, and a private repository holds only an operator's config

The amendment above put the planner, its tests and the deploy workflow in
the private repository. That was drawn for one operator. Asked whether
another person could run their own households on their own domain "with just
another config", the answer under that split was no: they would copy the
machinery, and every fix to it would have to be copied again.

**So the split is the other way round. Everything that does the work is in
this repository, and a private repository holds two JSON files and
secrets.** One private repository per operator, made from
`deploy/operator-template/`. Nobody shares one, because its secrets can
deploy every household in it.

- `operator.json` names the operator's accounts, their domain, and which
  commit or branch of which app repository they run (`app_repo`, `app_ref`).
- `households.json` is the registry, with an optional `infra` object per
  household: its members, hostname and regions.
- The two workflows there are thin. Each checks this repository out at
  `app_ref` and runs its scripts: `scripts/deploy_plan.py`,
  `deploy/bin/deploy_household.sh`, and Terraform against
  `deploy/terraform/modules/household`. A fix to a deploy step reaches every
  operator who follows the ref, with nothing re-copied.

**The move forced three changes, and each is a thing the old design got for
free.**

1. **The app says which commit it runs.** The planner's base was the last
   successful deployment in the household's GitHub environment. A deployment
   recorded by a private repository carries that repository's commit, not
   the app's. The deploy now passes `--env APP_COMMIT=<sha>`, `/healthz`
   reports it as `commit`, and the planner diffs against that. It is a
   better base than the one it replaces: it is what is running, not what a
   job once claimed. An app that does not answer is deployed when a person
   or a poke asked, and is not deployed by the hourly timer, so a dead app
   is a red run every hour and not a redeploy every hour.
2. **A token is a repository secret named for its household.** GitHub Free
   has no environments in a private repository, which is where each token
   lived. `FLY_API_TOKEN_<NAME>` is picked by the matrix. Any workflow in
   that private repository can read every token in it; only its operator
   pushes there.
3. **CI's verdict is asked for, not waited on.** The public deploy job had
   `needs:` on the test jobs. A private repository has no such edge, so the
   planner reads the commit's check runs by name
   (`deploy_plan.REQUIRED_CHECKS`, held to `ci.yml`'s job names by a test)
   and deploys nothing it cannot confirm passed. A commit can carry a job
   more than once: a pull request's head has two check suites, and a branch
   pushed while it points at main's head adds its own run to main's commit.
   So a name passes when a run of it succeeded and none failed or is still
   going. A cancelled or skipped run is left out, because CI cancels a
   branch's run when the branch is pushed again; counted, it vetoed main's
   own green run on three of main's last forty commits.

**The trigger is a poke plus an hourly check.** CI here will start the
owner's private workflow after a merge passes, with a token that can only
start workflows there. The poke carries nothing: the private run resolves
the ref's head and reads CI itself. The hourly run is what catches a poke
that never arrived, and is the clock ADR 0030 needs, so `tick.yml` moves
there too, as the last step of the plan job. Another operator following
this repository gets no poke and deploys on their hourly run.

**Terraform makes a household, except on Fly.** The module creates the Neon
project and both databases, the DNS record, the Access application and its
policies, and an optional service token for `/mcp`. Fly archived its
provider in 2024, so the app, volume, certificate and deploy token are made
by `deploy/bin/fly_household.sh`, which Terraform runs and which only ever
adds what is missing. Four choices in it:

- **No database password is in the state.** Connection strings are read
  through ephemeral resources and handed to Fly on stdin.
- **The mount role is made by SQL** (`deploy/bin/mount_role.sh`), after the
  first deploy. A role made through Neon's API is a member of
  `neon_superuser`, which is every right `scripts/kb-mount-role.sql`
  withholds. The script refuses a role that is a member of anything, and
  never changes the password of a role the app already holds a connection
  string for: a staged secret does not reach a running app until its next
  deploy, so a changed password would lock the wiki out at the next cold
  start. It asks Fly which case it is in. A role the app holds nothing for
  is one an earlier run made and then failed to hand over; the password is
  made fresh each run and kept nowhere, so that role is given a new one.
  Not being able to tell, from a listing that failed or is not the list
  expected, is a stop and never a "holds nothing".
- **Nothing is destroyed by an apply.** The Neon project and the Access
  application carry `prevent_destroy`, so removing a registry entry fails
  the plan. Taking a household down is done by hand.
- **Apply is a button.** A push shows the plan; nothing changes until the
  workflow is run with apply ticked.

**The bead prefix rule got a second half.** `docs/shipped-beads.jsonl`
closes ids by name in every deployment running the image. A prefix unique
within one operator's registry can still collide with the manifest's, and
another operator's household named `kb` would have its tasks closed by this
repository's shipped work. The planner refuses a prefix the manifest names
unless the registry claims it (`manifest_prefixes` in `operator.json`,
`--own-prefix`).

**A pin can move even though a commit cannot.** The deploy script already
refused a commit its branch had moved past, because a re-run of an old run
reuses that run's plan. An operator pinned to a commit has no branch to
check, but the pin is a line in their repository, and a re-run there still
carries the old one. So the script is also told which commit of the
operator's repository the run was planned from, and deploys nothing once
that branch has moved.

**The registry check refuses an unknown key in `infra`.** Terraform does
not: converting to the module's object type drops what the type does not
name, so `region` written for `fly_region` made a household in the default
region, which `prevent_destroy` then makes a teardown by hand. The key list
in `deploy_plan.INFRA_KEYS` is held to the module's `variables.tf` by a
test.

**What an operator who is not the owner should hear.** The first of the two
points above changes: they choose what they run, by pinning `app_ref` or
forking, and the template ships pinned. The second does not change for the
households in *their* registry, and no longer involves this repository's
owner at all. Their agents' `image` ideas have no route back here until ADR
0025 is built.

**What this costs:**

- **Private Actions minutes.** 2,000 a month on Free. The hourly run is
  about 720 before it holds anything awake.
- **A failed deploy is retried every hour** while the app is up and behind,
  where before it waited for the next merge.
- **Changed settings wait for a deploy.** Members are staged on Fly, not
  set, so that an apply restarts nobody. They apply at the next deploy.
- **The poke's token expires**, a year at most. Deploys then arrive up to
  an hour late until it is replaced.
- **The Neon provider is a beta**, pinned to one exact version.
- **Managed OAuth for `/mcp` is still a dashboard step.** The Cloudflare
  provider version pinned here has no attribute for it.

**Where it stands.** This repository now holds the planner on its new base,
the deploy script, the module and the template, and its own deploy jobs
call the same script. Those jobs, `deploy/households.json` and `tick.yml`
are still here, on purpose: they go only once the owner's private
repository has run by hand against production and answered "already
deployed". The existing household stays outside Terraform until an import
plans no changes.

### Note on verification

Measured here: the planner and both test files in the fast tier; the deploy
script against stand-ins for `flyctl`, `curl`, `git` and `gh`, with its
mutations each caught; `mount_role.sh` against a real Postgres 16,
including that the role it makes cannot read `kb_chunks` or drop the wiki;
`fly_household.sh` against a stand-in, with its flags read from the pinned
`flyctl`'s own help; the module and template with `terraform validate`
against the real provider schemas, and a plan with invented credentials
that proposed the expected resources for three example households.

Not measured: anything against Fly, Neon, Cloudflare, HCP Terraform or
GitHub's secrets API. No household has been made this way, the poke has
never been sent, and whether Neon's ephemeral connection string resource
behaves as its schema says is known only from the schema. Production has
still never booted on a restricted mount (ADR 0024).


## Amendment: this repository pokes, and no longer deploys

The third amendment left this repository's deploy jobs, its registry and
its hourly timer in place until the owner's private repository had run by
hand against production. It has: started by hand, with production already
running main's head, its plan read this repository's check runs, asked the
app which commit it runs, answered "already deployed" and skipped the
deploy job.

**So the deploy jobs are gone from `ci.yml`, and with them
`deploy/households.json` and `tick.yml`.** What is left is one job,
`notify deploy`, which needs all five checks and starts the private
repository's `deploy` workflow. The registry, the deploy tokens and the
hourly timer are in that repository only. `scripts/deploy_plan.py` has no
default registry and `scripts/tick.sh` no default urls, since neither has
anything here to default to.

What this changes for someone reading a merge:

- **A green run on main means the poke was sent.** Whether the deploy
  passed is a run in a repository the reader may not be able to see. That
  is the price of the logs being private, which was the point.
- **A red `notify deploy` is not a failed deploy.** The merge still deploys
  on the private repository's next hourly run, because the plan's base is
  what the app reports and not what was poked.
- **This repository holds no Fly token.** Its `production` environment and
  the `FLY_API_TOKEN` on it are unused and can be removed. What it holds
  instead can only start a workflow.
- **The hourly timer moved to a private repository.** GitHub documents the
  60-day switch-off of scheduled workflows for public repositories; whether
  it applies to a private one was not checked.

The poke names the private repository's branch, not this commit. The
workflow it starts resolves the commit to deploy from its own
`operator.json`, so a poke cannot be used to deploy a commit of someone's
choosing, only to ask "is there anything to do" sooner than the timer
would.

### Note on verification

Measured: the hand run described above, read from its page by the owner;
the fast tier, including a test that `ci.yml` no longer names `flyctl` or a
Fly token; actionlint and shellcheck on what changed.

Not measured when this was written: the poke itself. No `notify deploy` job
has run, so that the token can start the workflow, and that a poked run
finds the commit's checks already passed, are first tested by the merge
that carries this amendment.

## Amendment: the first apply, and a deploy token narrowed from the operator's

The module's first run against the real services made a household's DNS
record, Access application, Neon project, Fly app, volume and certificate,
and turned up two things the design had wrong.

**Neon will not make a project without an organization id.** `neon_org_id`
was described as needed only for an account with several organizations. It
is required, and the template now asks for it.

**Fly will not issue a deploy token to an organization token.**
`flyctl tokens create deploy` answered "Not authorized to access this
createlimitedaccesstoken", after the app existed and before its settings
were staged. Settings are now staged first. For the token, the script
narrows the organization token itself: `flyctl tokens attenuate` adds
caveats locally, with no request to Fly, and the copy may act on the one
app, use WireGuard and the builder, and otherwise only read, for a year.
The shape follows Fly's own account of a deploy token in
`superfly/macaroon` (`IfPresent` over `Apps` and `FeatureSet`, else read).
It is never narrowed without that app's own numeric id from Fly's listing:
a copy narrowed to nothing would be the organization token under a
household's name. If any of it fails, the run ends red naming the command
to make a deploy token by hand and the secret to store it as.

The cost is that such a token is revoked with the organization token, so
replacing `FLY_ORG_TOKEN` means deleting each household's secret and
applying again. A personal Fly login token in its place would have let Fly
issue real deploy tokens, and was rejected: it can do anything on the
account.

### Note on verification

Measured: the refusal, and that an apply succeeds once a hand-made deploy
token is stored. Read from source, not run: the caveat format, and that the
pinned `flyctl` prints an app's numeric id as `InternalNumericID`. Not
measured at all: that Fly accepts the narrowed token for `flyctl deploy`,
in particular for the remote builder.

## Amendment: the app's numeric id comes from Fly's Machines API

The first run of the narrowed-token path stopped where it was built to:
`flyctl apps list --json` carries no numeric id. The pinned `flyctl` builds
that listing from a struct it fills with a name and a status, so
`InternalNumericID` is always 0, and the script refused to narrow a token to
no app. The amendment above read the field's name from source and missed
that nothing sets it.

`fly_household.sh` now asks `GET /v1/apps/<app>` on Fly's Machines API,
whose answer has `internal_numeric_id`, and narrows only when the answer
names this app and the id is a whole number above zero. The organization
token reaches `curl` as a config line on stdin, never as an argument.

### Note on verification

Measured: the listing gives no id, and the run ended red with the by-hand
instructions and stored nothing. Read from source, not run: that the
Machines API returns `internal_numeric_id` (`fly-go`'s `flaps.App`), and
that it accepts an organization token in an `Authorization` header as
`flyctl` sends it. Still not measured: that Fly accepts the narrowed token
for a deploy.

## Amendment: a household can be deployed by name, and an apply says what it did

Two gaps the throwaway household showed. The planner deploys a household
only when it is behind, so there was no way to deploy one that is up to
date: to apply staged settings through the pipeline, or to find out whether
a new deploy token works. And a successful apply said nothing about what
`fly_household.sh` did, because Terraform suppresses a provisioner's output
when a value handed to it is ephemeral; whether the deploy token had been
narrowed or issued could only be inferred.

The deploy workflow takes a `household` input and passes it to the planner
as `--force`. A household named there is deployed whatever commit it
reports, through `deploy_household.sh` like any other; the rest are still
deployed only if behind. CI must still have passed, a commit that the
branch has left behind is still not deployed, and a timer or a name not in
the registry is refused. Both provisioning scripts write each outcome line
to the run's summary as well as the log.

### Note on verification

Measured: the apply's suppressed output, and that the narrowed token was
stored (the secret appeared after an apply with none present and Fly
refusing to issue one). Not run against GitHub: the workflow input and the
summary lines.

## Amendment: Fly accepts the narrowed deploy token

The two amendments above left one thing unmeasured: whether a deploy token
this repository narrows itself from an organization token is one Fly will
deploy with. It is.

The merge that added the `household` input changed `scripts/deploy_plan.py`,
which is image-relevant, so the operator's deploy run redeployed every
household. The throwaway household's job ran `deploy_household.sh` with the
secret `fly_household.sh` had stored: the narrowed token, with no token
made by hand present. `flyctl deploy --remote-only` built on the remote
builder and the job passed, which it does only when `/healthz` then reports
`kb_mounted`, `transcripts: ready` and the commit it was sent.

So the narrowed token is the path, and the by-hand `fly tokens create
deploy` is what the script's error message offers when narrowing cannot be
done. The caveats stand as written: the copy dies with the organization
token, and after a year.

### Note on verification

Measured: one deploy of one app in one organization, on the remote builder,
with the caveat set in `fly_household.sh` as merged. Also measured in the
same run: the existing household deployed on a deploy token Fly issued, read
from a secret named for the household. Not measured: staging a secret with
the narrowed token (the throwaway household has no `TYPESAFE_API_KEY_<NAME>`
set), and a deploy once the token is near its year.

## Amendment: taking a household down is a script, run by hand

The third amendment left removal to dashboards: take the household out of
the Terraform state, then delete the Fly app, the Neon project, the DNS
record and the Access application by hand. Removing the throwaway household
showed the cost. It was six places and a local Terraform install, and
nothing checked that the thing deleted was the thing meant, in a Neon
console where production's project sits beside it.

**Removal is `deploy/bin/remove_household.sh`, run by a `remove household`
workflow that only a person starts.** What the earlier rule protected is
kept: an apply still never destroys anything, and `prevent_destroy` stays.

- It refuses a household, or a Fly app, the registry still lists. Removing
  the entry is the first step and a person's, and it is what stops
  production being named here by mistake.
- It deletes nothing unless the confirmation reads `remove <name>`. Without
  it the run lists what it found.
- It finds each thing by the name the module gave it (`memory-agent-<name>`,
  `memory-agent <name>`, and the DNS record by the app it points at), never
  by an id someone typed. So it needs no Terraform state, and a near name
  is not a match.
- A listing that fails, comes back empty-handed in another shape, or spans
  more than one page is a failure and not "already gone": for a script that
  deletes, the wrong reading is harmless, but reporting a household gone
  that is still billed is not.
- A failed step does not stop the rest. The run ends red naming what is
  left, and the household stays in the Terraform state until everything
  else has gone.

It costs what any deleting script does: the operator's tokens could always
delete these things, and now one form does it. Nothing keeps a copy of the
wiki first.

### Note on verification

Measured with stubs only: what it refuses, what it deletes and in what
order, and what a failure leaves. Not run against Fly, Neon or Cloudflare:
the API paths and `flyctl apps destroy --yes` are from memory of those
services' documentation, which this session could not open, and whether
each operator token may delete is unknown.

## Amendment: the removal script has taken a real household down

The throwaway household that proved the module was removed with
`deploy/bin/remove_household.sh`, through the template's `remove household`
workflow, in two runs.

The first, with no confirmation, listed one Fly app, one Neon project, one
Access application, one Access policy, one DNS record and the deploy-token
secret, and nothing else. Every id it printed was the id the apply that made
the household had printed, so the look-up by name finds what the module made
and only that. The second, with `remove <name>`, deleted each of them and
ended green. The production household, listed in the registry beside it, was
not touched and could not have been named.

So the API paths and the `flyctl` flag written from memory were right, and
the operator's Fly, Neon, Cloudflare and GitHub tokens, as the template's
README asks for them, may delete what they made.

### Note on verification

Measured: the two runs above, read from the summaries the script wrote.
That each thing is gone is the script's report of each delete succeeding;
no listing was read afterwards from here, which holds none of those tokens.
Not exercised: the script's `terraform state rm`, because the household had
been taken out of the state by hand before the script existed; the
service-token step, because that household had no `/mcp` token; and any
failure path against a real service, since nothing failed.

## Amendment: the existing household is under Terraform, and its import changed what the module assumed

The household made by hand before the module existed has been imported:
its Neon project, DNS record, Access application, both policies and its
service token. A plan with the import blocks still present then read "No
changes", the blocks were removed, and the plan read the same. That was the
last step of the order of work.

**The first plan was not safe to apply, and the plan is what said so.** The
module described a household it had made itself, and Terraform reads a
setting the configuration leaves out as one to clear. Four things came out
of reading it, each now in the module:

1. **Names.** A hand-made household's wiki database and its owner are not
   `kb` and `kb_owner`, and its conversations may live in the same database.
   `infra.neon_database`, `neon_role` and `sessions_database` say so; equal
   names mean no second database is made, and the one that is made carries
   `prevent_destroy`.
2. **Dashboard settings.** The plan would have switched Managed OAuth off
   and cleared the list of identity providers. Those, auto-redirect, the
   cookie setting and a policy's `connection_rules` are `ignore_changes`.
   Only those: any other setting changed in the dashboard is still cleared.
3. **The pooled host.** The household had always reached its database
   through Neon's pooler and the module staged the direct host.
   `infra.neon_pooled` keeps it. The reason the module gave for direct was
   half wrong: `kb.claim_schedule` takes a transaction-level advisory lock,
   which a transaction pooler keeps. The mount role's own URL stays direct.
4. **The service token's version.** The provider defaults
   `client_secret_version` to 1 and never reads it back, so an imported
   token's first plan sets it and no lifecycle setting stops that. A secret
   is replaced when the number goes up. It was applied on the operator's
   word that the token had never been rotated.

**What an import still does that a plan does not show.** The first apply
creates `terraform_data.fly`, so it stages the app's settings again. Fly's
digest of a secret is a function of its value alone (the same value showed
the same digest on two apps), so an unchanged digest after the apply is an
unchanged value, and that was the check before the deploy. Every setting
matched but the two database URLs: Neon's spelling of the URL is not the
string the household ran on, and what differs was not found (issue #127).
The running value was staged back by hand before the deploy.

That hand step went wrong once, and the lesson is general. A command that
read the value from the machine and staged it ran while the machine was
suspended, read nothing, and staged an empty URL. Nothing was deployed on
it. A command that copies a secret must refuse an empty one.

### Consequences

- Removing the household's registry entry now fails the plan, as for any
  other. Its names (`memory-agent <name>`) are the ones
  `remove_household.sh` finds things by, so that script can now take
  production down, behind the registry check and the typed confirmation.
- A later apply that replaces `terraform_data.fly` stages Neon's spelling
  of the database URLs again. Until #127 is settled the digests are
  compared after such an apply and before the deploy.
- Managed OAuth is left as the dashboard has it and no household gets it
  from config (issue #124).
- Production mounts with the restricted role. An earlier paragraph of
  CLAUDE.md said the role did not exist there; it had been made by SQL, a
  member of nothing, before the import, and the module's script left its
  password alone.

### Note on verification

Measured: both plans and the apply, read from the workflow's logs; the
Fly digests before and after, pasted by the operator; that the renamed
application still showed Managed OAuth on with its callback, the one
identity provider and auto-redirect, from the operator's screenshots; that
sign-in and the per-person `/mcp` login worked after the deploy, on the
operator's report. Also measured, by the mistake above: waking a suspended
machine does not apply staged secrets.

Not measured: what differs between Neon's URL and the running one; whether
the service token's secret was replaced (its caller was not tried);
`mount_exposes` on production; whether a cold start, as opposed to a
resume, applies staged secrets.

## Amendment: the database URL an apply stages is spelled as Neon's console spells it

The last amendment left one thing unfound: an import staged database URLs
whose Fly digest was not the running one's, though scheme, role, host and
database matched. It is the order of the two parameters. Neon's API returns
`?channel_binding=require&sslmode=require` and its console shows
`?sslmode=require&channel_binding=require`; a household made by hand was
given the console's. The two strings are the same length and mean the same
thing to the database.

**The module now puts `sslmode` first and keeps every other parameter as
given** (`local.app_uris`), for the app's two URLs. Not because the order
matters to Postgres, but because the digest is the only check an operator
has that an apply staged what the app already runs on, and a spelling
difference made that check fail for a reason that was not a difference. A
URL with no query string, or with a `?` anywhere else, is passed through
untouched. The mount role's URL is left as the API gives it: it is staged
once, when the role is made, and never compared.

### Consequences

- An apply that replaces `terraform_data.fly` on the imported household
  should now leave the database digests as they are. The hand step of
  staging the running value back is no longer expected to be needed, and
  the digest comparison stays as the check that says so.
- It rests on Neon's console keeping its order. If that moves, the digests
  differ again and the comparison catches it before a deploy does.

### Note on verification

Measured: both of Neon's spellings and their lengths, from a temporary
probe in the operator's repository that wrote the URL to a run summary
with the password masked; the running URL's parameters, read by its
operator. The reordering expression was run on six sample URLs, including
both spellings, in a scratch configuration. Not measured: an apply with
this change against the imported household, so that its digests stay
equal is still to be seen.

## Amendment: an operator has one more app, which is not a household

ADR 0032's public sites app is provisioned and deployed from the operator's
repository too, and it is the first thing there that belongs to the
operator and not to one household: `operator.json` may hold a
`public_site` object, `deploy/terraform/modules/public_site` makes the app,
and each household with `infra.tables` stages its own narrow credential on
it (`deploy/bin/table_roles.sh`). The amendment in ADR 0032 has the detail.

Three things this changes here.

- **The planner plans two kinds of target.** The public app is asked which
  commit it runs, as a household is, but diffed against `publicsite/` alone,
  so a change to it restarts nobody's wiki and a change to the wiki app
  does not rebuild it. It is asked for by name as `public-site`, a name the
  registry check now refuses a household when there is such an app, since
  its deploy token is stored as `FLY_API_TOKEN_PUBLIC_SITE`.
- **Isolation between households has one shared process**, as ADR 0032
  already said: the public app holds every household's `site_public`
  credential. Each is execute on a few functions, and each is a separate
  secret, so provisioning one household never reads another's.
- **`mount_role.sh` changed, so the next apply runs it again** for every
  household that has the role. It is written for that: it finds the role,
  finds the app holding its connection string, leaves the password alone
  and says so.

An operator's copy of the workflows gains the public app only when they
copy the template's again: `deploy.yml` passes `--operator operator.json`
to the planner and has a `site deploy` job. Without that the planner
neither checks nor plans a public app, which is the behaviour an existing
operator's repository keeps.

Not measured: any of it against a real account. The first apply with
`public_site` set, and the first with `tables`, are the test.

## Amendment: one address sends each person to their household, and serves none (#115)

An operator with several households had several addresses to hand out, and
each person had to be told theirs. `operator.json` may now hold an `entry`
object. With it, `app.<zone>` (or `entry.hostname`) is the one address
everyone is given: a person signs in there and is redirected to their own
household's address.

**It is an entry point, not a tenant layer.** Each household keeps its own
hostname, its own Access application and its own deployment, and the
hostname is still the tenant key. The entry address answers with a
redirect, a short page or a refusal, and forwards nothing.

### Decision

`deploy/terraform/modules/entry` makes four things, all Cloudflare's: a
Worker (`worker.mjs`, one file, no dependencies, no build step), a custom
domain that puts it on the hostname, an Access application in front of it,
and that application's one policy. The template's `main.tf` instantiates it
once when `operator.json` has `entry`, handing it each provisioned
household's hostname and member addresses.

- **A member of one household** gets a 302 to that household's host with
  the path and query they asked for. Any path, so that a link made for a
  household that used to live at this address still lands. The host comes
  from the table and never from the request, and the result is checked to
  be on it.
- **A member of several** gets a page listing theirs by name, each a link
  carrying the same path. It is built from that person's row alone.
- **Anyone else** gets a 403 with one sentence. A missing token, a bad one
  and an address in no household read the same.
- **`/mcp`** answers 404. A connector's service token or login belongs to
  one household's Access application.

**The Worker verifies the Access token itself**: RS256 against the team's
published keys, then issuer, audience (its own application's), expiry, and
that there is an email at all, which a service token's JWT lacks. Access
has already turned a stranger away, so this is the second check, and it is
what makes a request that arrives some other way a stranger too. The
Worker is kept off `workers.dev` as well.

**The policy is the union of every household's members**, computed from
the same registry values as the table, so adding a member stays one edit.
Only households with an `infra` object are in either: those are the ones
whose members the registry holds.

**Where the addresses are.** The table of address to households is a
`secret_text` binding on the Worker, written by Terraform. It is not in the
Worker's source, which is public, and Cloudflare does not show a secret
again once written. This adds no new holder: Cloudflare already has each
address in a household's Access policy, and the Terraform state already has
them. The Worker logs nothing (`observability` is off), since a log line
there would be about who signed in. One secret holds 5 KB, so the module
refuses a larger table at plan time; a table cut short would refuse some
members without saying which.

**No second sign-in** is expected, because both applications are in one
Access team and the team's session issues the household's token.

### Rejected

- **One hostname for every household**, forwarding each request. One
  Access application would leave each app's `ALLOWED_EMAILS` as the only
  boundary between households; browser storage, the service worker's cache
  and an installed app would be shared on one origin; and streaming, `/mcp`
  and uploads would all have to work through a forwarder.
- **A small extra Fly app.** It needs a third provisioning script, a third
  deploy path and another token, and puts a cold start on the one address
  everyone is given. The Worker needs one more permission on a token the
  operator already has.
- **Cloudflare's App Launcher**, which already shows a person only the
  applications they may enter and needs no code. It is on the team's domain
  and not the operator's, never redirects a person with one household, and
  lists every other Access application in the account.
- **Keeping the path only for `/` and `/1on1`**, as the issue proposed. The
  host is fixed by the table, so the path cannot send anyone elsewhere, and
  keeping it is what makes old links work.

### Consequences

- The operator's Cloudflare token needs Workers Scripts: Edit.
- A household that used to be served at the entry address left a service
  worker and its cache in its members' browsers. That worker passes page
  loads through, so the redirect works with it there, but nothing would
  ever remove it: a browser does not follow a redirect for a service
  worker's script. So the Worker answers `/sw.js` in place with one that
  clears the caches and unregisters itself. An installed app from the old
  address has to be installed again from the household's.
- No household may be named `entry` beside an entry address. Its Access
  application and policy would carry the names this module uses, and
  `deploy/bin/remove_household.sh` deletes by name. The registry check
  refuses it (`ENTRY_NAME`), and the removal script refuses the name
  `entry` while `operator.json` has an entry address.
- A household's hostname is lowercased on its way into the table, since
  the Worker sends nobody to a host that is not lowercase.
- The four dashboard settings the household module leaves alone are per
  application. An operator who chose identity providers or instant sign-in
  for a household has to choose them for the entry application too; the
  module leaves those as set. Managed OAuth is not among them here, since
  nothing at this address takes a connector.
- Removing `entry` from `operator.json` destroys the four resources and
  changes no household. Nothing here has `prevent_destroy`.
- A household's name is now shown to its own members, on the chooser.
- `deploy_plan.py --check --operator operator.json` checks `entry`'s keys
  (`ENTRY_KEYS`, held to the module's `variables.tf` by a test) and refuses
  an entry address that is a household's own. An operator's copy of the
  workflows runs that check only once it passes `--operator`.

### Note on verification

Measured: the Worker's behaviour under Node, which has the same `Request`,
`Response` and WebCrypto, with tokens signed by a key made in the test
(`worker.test.mjs`: redirects, the chooser, every refusal, key rotation,
paths that try to leave the host). The module against the Cloudflare
provider's 5.30.0 schema (`terraform validate`), and what it computes from
a registry against a stand-in provider (`terraform test`: the table, the
policy's members, both refusals). Both run in `deploy checks`.

Not measured: anything against Cloudflare. That the provider uploads
`content` with `main_module` as an ES module, that a custom domain on a
Worker sits behind an Access application on the same hostname, that a
person is not asked to sign in a second time at the household's address,
and that the retiring service worker replaces the old one, are each read
from documentation or reasoned. The first apply with `entry` set is the
test.

## Amendment: the entry address has run against Cloudflare (#115)

The amendment above ended with four things read from documentation and a
first apply as the test. That apply has run, on the one operator with one
household, and the address works.

### Note on verification

Measured, from the apply's own log: all five resources were created in one
run, by a token that had been given `Account / Workers Scripts / Edit` and
nothing else new. `Zone / Workers Routes / Edit`, which the template's
README offers as a fallback, was not needed for the custom domain. The plan
before it showed five to add and nothing to change on the household, and
printed the members' table as `(sensitive value)`.

Reported by the operator, not read here (the address is not reachable from
where this was written): signing in at the entry address landed on the
household's own address, with no second sign-in, and a link to `/1on1`
there opened `/1on1` on the household. That settles three of the four: the provider uploads `content` with `main_module` as a module that
runs, Access sits in front of a Worker's custom domain, and one sign-in
serves both applications in a team.

Still not measured:

- The chooser and the refusal. There is one household, so nobody belongs to
  two, and no address outside it has tried.
- `/mcp` answering 404 against the real Worker, and a link with a query
  string keeping it. Both are in `worker.test.mjs` only.
- The retiring service worker replacing the one the household left at this
  address.
- Whether a later plan shows a change on the `secret_text` binding, since
  Cloudflare does not return a secret's text on read. The next plan with no
  registry change is the test; a change there every time would be noise,
  not a fault.
