# memory-agent

A cheap, secure, self-hosted endpoint that puts a coding agent in front of a
versioned knowledge base — with atomic undo on every turn.

You send it a message. A Claude Code agent picks it up, reads and writes a
knowledge base that lives in Postgres but looks like a filesystem, and streams
its answer back. Every turn is checkpointed, so any change the agent makes to
your knowledge is one click from being reverted.

Infrastructure runs around **$1–3/month**. The front end and auth are free.

```
Browser ──► Cloudflare (Access at the edge, free — no tunnel)
                  │  verified Google identity, as a signed JWT
                  ▼
            Fly.io Machine  ($1-3/mo, suspended when idle)
              ├─ FastAPI: turn queue, SSE stream
              ├─ Claude Agent SDK ──► claude CLI subprocess
              └─ /mnt/kb ──FUSE──► TigerFS
                                      │
                                      ▼
                              Postgres (free tier)
```

## Why this shape

Three decisions do most of the work, and each is written up in `docs/decisions/`:

**The knowledge base is a filesystem first, and a search index second.**
TigerFS mounts Postgres as a versioned filesystem, so the agent uses the file
tools it is already good at — `ls`, `cat`, `grep`, Read, Write — and that is
still what the wiki *is*: the directory tree is the hierarchy, and Glob and
Grep see everything, as of this instant. Alongside it there is one ranking
tool, `mcp__wiki__search` — Voyage AI embeddings in pgvector, fused with
Postgres full-text search by reciprocal rank fusion. It ranks; it never lists,
and it is never the only way to see what exists. Every chunk is keyed by file
id and content hash and checked against the live row on every read, so a stale
result is invisible rather than wrong. Semantic ranking is off until you set
`VOYAGE_API_KEY`; full-text ranking needs nothing. See `docs/decisions/0020`.

**Every turn's cost is recorded, and a cheap model may give a second
opinion.** `GET /api/costs` reports tokens and dollars by week and by kind of
turn, read off the agent runtime's own figures. Separately, and off until you
set `TYPESAFE_API_KEY`, three decisions a blunt rule makes today — whether a
failure is worth a self-improvement turn, which search results are relevant,
whether a reply really left work undone — can be put to TypeSafe's Jev, a
model that answers typed questions with probabilities for a small fraction of
a cent. It advises and is logged; it changes nothing until you list a purpose
in `JEV_ENFORCE`, and `GET /api/decisions` is the evidence for doing so. See
`docs/decisions/0022`.

**Every turn gets a savepoint.** The agent is checkpointed before it touches
anything, so a bad write is one atomic undo away — and TigerFS undo is itself
reversible. This is what makes "let an agent write to my knowledge base" a
reviewable idea rather than a reckless one. The honest caveat: a revert rolls
back the files, not the search index — though a reverted file drops out of
search the instant it is rewritten, and the next indexing pass re-indexes it
as reverted.

**Auth is Cloudflare Access, so there is almost no auth code.** Google SSO,
policy as "allow emails ending in `@yourdomain.com`", free for 50 users. The
origin *does* keep a public `.fly.dev` hostname — see "Why there is no tunnel
here" — so `app/auth.py` verifies the JWT signature rather than trusting the
header Cloudflare injects.

## Status: working scaffold, two unverified spots

Honest labelling, because you are going to deploy this.

**Verified:** every design claim in `docs/` is cited to primary sources. All
Python compiles, `fly.toml` and `docker-compose.yml` parse, shell scripts pass
`bash -n`. Smoke-tested by executing the modules that have no SDK dependency:
mount detection, the control-surface probe, the guard that refuses to start if
scratch space is inside the knowledge base, event replay from a cursor, busy
tracking, SSE escaping, and identity slugging. The auth flow follows
Cloudflare's documented JWT verification requirements rather than trusting a
header.

**Not verified — the author had no live TigerFS mount or Fly account:**

1. **The savepoint/undo write syntax** in `app/kb.py`. The dot-directories are
   documented; the exact gesture for *creating* a savepoint is inferred. All of
   it is confined to one file, and `scripts/spike-fuse.sh` prints the real
   control surface so you can confirm and fix in one place.
2. **Exact SDK option names** in `app/agent.py` (`add_dirs`, `permission_mode`,
   the `system_prompt` preset shape). These drift between SDK releases; they are
   all set in one function.

Run the two Phase 0 spikes before anything else. They exist precisely to fail
fast:

```bash
scripts/spike-fuse.sh "$KB_DATABASE_URL"     # can this host mount at all?
scripts/spike-latency.sh /mnt/kb             # is the database close enough?
```

That second one is the number that decides whether this whole design is pleasant
or miserable. TigerFS turns every `ls` and `grep` into SQL, and an agent
exploring a knowledge base is *extremely* chatty at the filesystem layer. If the
container and the database are in different regions, the agent will feel broken
and you will blame the model.

## Quickstart, local

```bash
cp .env.example .env          # set ANTHROPIC_API_KEY
export ANTHROPIC_API_KEY=sk-ant-...
docker compose up --build
open http://localhost:8080
```

`docker-compose.yml` grants `SYS_ADMIN` and `/dev/fuse`. Without those the mount
fails and nothing works — the same requirement that rules out several managed
hosts in production. `DEV_BYPASS_AUTH=1` is set for local use only; it disables
authentication completely and the app logs an error at startup saying so.

## Deploy

There are two supported hosts and exactly one is live at a time:
`deploy/target` holds the word `fly` or `pi`, and CI, the Pi and the laptop
scripts all read it (`docs/decisions/0022`). The steps below are Fly, the
original and still the default. [Deploy to a Raspberry Pi](#deploy-to-a-raspberry-pi)
is the other; the Cloudflare Access setup in step 4 is the same for both.

**1. Postgres.** Any provider, free tier is fine. Note its region.

**2. Fly.** Same region as the database.

```bash
fly launch --no-deploy            # edit primary_region in fly.toml to match
fly volumes create memory_agent_work --size 5
fly secrets set \
  ANTHROPIC_API_KEY=sk-ant-... \
  KB_DATABASE_URL=postgres://... \
  SESSION_DATABASE_URL=postgres://... \
  ALLOWED_EMAIL_DOMAINS=yourdomain.com
fly deploy
```

If your users aren't on a domain you control — personal addresses, a handful
of named collaborators — set `ALLOWED_EMAILS` instead (or as well; the two are
OR'd):

```bash
fly secrets set ALLOWED_EMAILS=alice@example.com,bob@example.com
```

Allowlisting a domain you don't own (`gmail.com`, `icloud.com`) admits everyone
who has ever used that provider, not the people you meant. See
`docs/decisions/0005-explicit-email-allowlist.md`.

**3. A hostname, and a certificate for it.** Access applications only exist on a
hostname in a zone on your Cloudflare account, so you need a domain there before
anything below works. The order matters, because Fly validates ownership over
DNS and cannot do that through Cloudflare's proxy:

```bash
# a. In Cloudflare DNS: CNAME app -> <your-app>.fly.dev, proxy DISABLED (grey cloud)
fly certs add app.yourdomain.com
fly certs check app.yourdomain.com      # wait for Issued
# b. Now enable the proxy (orange cloud), and set SSL/TLS to Full (strict)
```

Proxy the record before the certificate exists and you get Cloudflare 526s;
leave it grey afterwards and every request bypasses Access, because Access runs
at the edge and an unproxied record never reaches it.

**4. Cloudflare Access.** First an identity provider, then the application —
in that order, because the application form does not survive navigating away
from it. Zero Trust → Integrations → Identity providers → Add new. Since June
2026 new accounts get the **Cloudflare** identity provider by default and
One-time PIN is no longer added automatically; add OTP explicitly if your users
are on addresses you don't control, since the Cloudflare provider only admits
members of your Cloudflare account. Google works for any Google account but
needs a GCP OAuth client whose authorized origin is
`https://<team>.cloudflareaccess.com` and whose redirect URI is that plus
`/cdn-cgi/access/callback` — your application hostname appears nowhere in it.

Then Access → Applications → Add → self-hosted, with the *public hostname*
destination (not the private-hostname or private-IP options, which are for
tunnels). Path empty, so `/api/*` and `/mcp` are covered too. Give it a policy
per kind of caller:

* **Allow**, Include → Emails listing exact addresses, for people.
* **Service Auth**, Include → Service Token, for `/mcp`. It must be its own
  policy: Access evaluates Service Auth before the identity policies, and a
  token in an Allow policy is sent toward a login it cannot complete.

Copy the **AUD tag** from the application and your team domain:

```bash
fly secrets set \
  CF_ACCESS_TEAM_DOMAIN=yourteam.cloudflareaccess.com \
  CF_ACCESS_AUD=<aud-tag>
```

**Real per-person OAuth login for `/mcp`** (so Claude's own connector UI can
reach it from a phone) is a toggle on this *same* Application, not a second
one: Edit → Advanced settings → **Managed OAuth**. This is what makes an
unauthenticated non-browser request get a `401` (with a `WWW-Authenticate`
header) instead of a `302` to the hosted login page — Claude's connector
discovery requires the `401` specifically. Add
`https://claude.ai/api/mcp/auth_callback` under **Allowed redirect URIs** in
that same screen — Anthropic's fixed callback for every hosted Claude surface.
`CF_ACCESS_AUD` above does not change; it is still the same Application.
Then:

```bash
fly secrets set MCP_OAUTH_EMAILS=alice@example.com,bob@example.com
```

See `docs/decisions/0014`'s amendment for what this does and does not change
about identity.

**Why there is no tunnel here.** Cloudflare's own advice is to enforce Access at
a tunnel ingress as well as at the application. That advice does not survive
this `fly.toml`: the tunnel would run *inside* the machine,
`auto_stop_machines = "suspend"` with `min_machines_running = 0` stops it along
with everything else, and the only thing that wakes the machine is the Fly proxy
receiving a request on the route the tunnel was meant to replace. Suspended, the
tunnel is down and nothing can bring it back.

So there is no tunnel: `cloudflared` is not in the image and `entrypoint.sh`
does not start one. A leftover `TUNNEL_TOKEN` secret is warned about at startup
rather than ignored, because a token sitting in `fly secrets list` looks exactly
like a tunnel that is running. If you want one anyway, set
`min_machines_running = 1`, accept the bill, and put `cloudflared` back — but
the app-layer JWT check in `app/auth.py` is what actually protects this, which
is why it verifies signatures rather than trusting a header.

The same edge-termination fact bit a different way once: Fly terminates TLS
and forwards plain HTTP to this machine, and `entrypoint.sh` used to run
`uvicorn` with no `--proxy-headers` flag, so it never learned that and built
an absolute redirect URL as `http://`, not `https://` — silently breaking any
client that refuses a same-origin scheme downgrade (which is exactly how
Claude's OAuth-bearing connector traffic behaved). Fixed with `--proxy-headers
--forwarded-allow-ips='*'` — `*` rather than a fixed IP because only Fly's own
proxy can reach this machine at all, so there is no untrusted peer for a
forwarded header to lie to.

The consequence to know: `<your-app>.fly.dev` stays publicly routable and Access
cannot cover it. That is safe — it returns 403 without a valid token — but it
means `DEV_BYPASS_AUTH` is the only thing standing between a fresh deploy and an
open knowledge base. Never set it in production. `fly secrets list` is worth
reading after every deploy for exactly that reason.

**5. Seed the knowledge base.** Create `memory/CLAUDE.md` in the mount. The
agent reads it at the start of every session.

## Deploy to a Raspberry Pi

The same image, on a machine at home: a Pi 5 with its storage on an SSD.
`deploy/pi/` is the whole of it, and `docs/pi-cutover.md` is the step-by-step
runbook, including how to move an existing Fly deployment's data across and
how to go back. What differs from Fly, and why:

| | Fly | Raspberry Pi |
|---|---|---|
| Postgres | hosted, same region | on the Pi (`localdb` profile); hosted still works, slowly |
| Requests arrive via | Fly's proxy, public `.fly.dev` origin | a Cloudflare Tunnel; the origin listens on loopback only |
| A merge deploys by | CI running `fly deploy` | the Pi pulling main on a timer, once CI is green |
| Idle cost | suspends, bills storage | always on |
| Backups | the database provider's, plus an unreplicated volume | yours: `deploy/pi/backup.sh`, nightly |
| Reach the ledger with | `scripts/fly.sh` | `scripts/pi.sh` |

```bash
# on the Pi, from a clone of this repo
cp deploy/pi/env.example deploy/pi/.env          # compose: profiles, db password, tunnel token
cp deploy/pi/app.env.example deploy/pi/app.env   # the app: what `fly secrets` holds
sudo deploy/pi/install.sh                        # the deploy and backup timers
deploy/pi/deploy.sh --sha HEAD                   # first start
```

**The Pi deploys itself, and nothing reaches into it.** This repository is
public, and a self-hosted Actions runner on a public repository lets a fork's
pull request run code on it - here, inside a home network. So
`deploy/pi/deploy.sh` runs from a systemd timer and asks instead: every five
minutes it deploys main's head if `deploy/target` says `pi`, CI passed for that
exact commit (including the arm64 container tier), and something
image-relevant changed. It waits for a running turn first, exactly as the CI
job does. `deploy/pi/deploy.sh status` says what is running; a failed deploy is
a failed `memory-agent-deploy` unit in `journalctl`, not a red check anywhere.

**Why there is a tunnel here** when the section below explains why there is
none on Fly: a Pi does not suspend, so a tunnel started beside the app stays
up. It runs as its own pinned container and is given the token there; the app
container still never sees a `TUNNEL_TOKEN`. The app's port is published on
`127.0.0.1` only, so unlike `<app>.fly.dev` there is no public origin for
Access to fail to cover.

**The backup is not optional and is not finished by default.** The wiki, the
ledger and the savepoints are all on one SSD. `backup.sh` writes a dated
directory of two database dumps and the volume every night - onto that same
SSD until you set `BACKUP_DIR` in `/etc/default/memory-agent` to another disk
or copy the directories elsewhere. A run that cannot dump a database it is
configured to have fails rather than publishing a partial backup.

## What to check after deploying

**Streaming actually streams.** Cloudflare and `cloudflared` will happily buffer
`text/event-stream` and deliver a whole turn in one lump at the end. The app
sets the three headers that prevent it, but this has regressed more than once —
make it a post-deploy smoke test, not a one-time check.

**`/healthz` reports `kb_mounted: true`.** A knowledge base that is not mounted
produces no errors anywhere. The agent just quietly knows nothing.

**`/healthz` reports every configured MCP server as `ready`.** `mcp_catalog`
lists outbound servers (`app/mcp_catalog.py`) and gives each a `state`:

| `state` | meaning |
|---|---|
| `missing` | a credential variable is unset; `missing` names which. The server is dropped from the agent's toolset entirely, which from the outside is indistinguishable from never having configured it — this field is the difference. |
| `ready` | present, and nothing known is wrong |
| `expiring` | the stored grant is predicted to die within two days; `days_left` says when |
| `expired` | Google rejected the grant. Someone has to re-authorise. |

A server with an OAuth credential also carries `refresh`: `valid` once Google has
confirmed the grant, `invalid` once it has rejected it, `unknown` if the check
could not be completed, and `unchecked` before the first check of a fresh
process. That last one matters — `ready` and `refresh: unchecked` means "present,
and nobody has asked yet", which is not the same claim as `refresh: valid`.

The check never blocks the endpoint: `/healthz` reads a cached verdict and
schedules a refresh at most once every fifteen minutes, so a fast pinger does not
become load on Google. None of it is folded into `ok` — an expired token is not a
reason to restart the host, because no restart would fix it. See
`docs/decisions/0015`.

Today that is `calendar` and `gmail`, both pointing at one household Google
account. They report `missing MCP_…` until you run `scripts/google-auth.sh` and
set the three secrets it prints, and an unconfigured server changes nothing about
a turn.

**On a consumer `@gmail.com` account these are demos, not features.** Gmail's
scopes are *restricted*, so an unverified app cannot use them in production —
publishing gets the OAuth client disabled (`401: disabled_client`), and the only
remaining status, Testing, expires refresh tokens after **seven days**. The fix
is a Google Workspace account on a domain you own with the consent screen set to
user type **Internal**: no verification, no warning screen, no timer. Roughly one
seat. No code changes either way. See `docs/decisions/0015`.

`/healthz` does see this, which it did not always: `mcp_catalog` counts the seven
days down as `expiring` with a `days_left`, and reports `expired` once Google
actually refuses the grant. The chat page says so too, on load, since
re-authorising is a chore somebody has to remember and nothing here schedules a
reminder. What neither can do is fix it — that needs a browser and a person, so
re-run `scripts/google-auth.sh` and set the secrets it prints.

Gmail reads the household account's **own inbox** and cannot read anyone else's —
a Gmail token reaches only its own mailbox, and delegation is a web-UI feature the
API refuses. Forwarding filters are how you decide what it sees. The agent can
draft mail; the five tools that would *send* it are refused outright.

## Working against the deployed machine

State is split across two tiers, and only one of them is reachable from a
laptop by default.

**The knowledge base is in Postgres**, so it needs no special access — mount it
locally and browse it with ordinary tools:

```bash
bash scripts/mount-kb.sh --dev    # the throwaway Postgres from docker compose
bash scripts/mount-kb.sh --prod   # whatever .env points at
```

`.env` usually points at the *same* database the deployed machine writes to. If
so, everything under the mountpoint is production: an editor save lands there
with no review and no deploy in between. That is why `--prod` has to be said out
loud, and why the script prints which host it mounted every time.

**Everything else is on the machine's volume** — the bead ledger, `kb.git`,
per-user scratch, the SDK transcripts — attached to exactly one machine
(`docs/decisions/0009`). Reach it with:

```bash
scripts/prod.sh doctor            # slug, volume usage, bd versions
scripts/prod.sh bd ready --json   # the deployed ledger
scripts/prod.sh run ls -la /work
scripts/prod.sh shell
```

`prod.sh` reads `deploy/target` and hands everything to `scripts/fly.sh` or
`scripts/pi.sh`, which take the same subcommands; call one of those directly
only when you mean that host whichever is live (`PROD_TARGET=fly scripts/prod.sh
...` does the same for one call). `pi.sh` reaches the Pi as `ssh
memory-agent-pi` unless `PI_HOST` says otherwise - a `Host` alias in
`~/.ssh/config`, so the machine's address stays out of the repository.

All of them are read-only by default: `bd close` and friends need `--write`,
because that graph sits on an unreplicated volume and no savepoint covers it.
Two things `fly.sh` handles that a hand-written `fly ssh` does not — the
machine is suspended (`min_machines_running = 0`, and SSH is not proxy traffic, so it must be woken
over HTTP first), and `flyctl ssh console -C` runs no shell, strips quote
characters and splits on whitespace, so any argument containing a space arrives
mangled unless it is encoded.

Keep local `bd` on the version the `Dockerfile` pins. bd refuses to open a
database written by a newer schema, and this repo now has a `.beads` of its own
— a newer local bd would upgrade it in place. `scripts/prod.sh doctor` prints
both versions side by side.

## Curating the wiki with Claude Code

There are two ways to change the production wiki. Calling the deployed app over
MCP (`mcp__kb-prod__*`, the `run-reflection` skill) runs a real turn with every
piece of machinery around it, using the deployed model on the API key. Mounting
the KB and editing it from a Claude Code session instead uses *that* session's
model and puts this repo's source on the same task — something the deployed
agent cannot have, since it runs from a read-only image with no repo.

The second way used to leave every guard in `app/guards.py` behind, because
those are Python callables living inside the app's process. It no longer does:
`.claude/settings.json` wires `scripts/kb_guard_hook.py` into Claude Code's own
`PreToolUse` and `Stop` hooks, which *import* the same hazard list and deferral
detector rather than restating them. See `docs/decisions/0019`.

**1. Mount, in your own terminal** — not through the agent:

```bash
bash scripts/mount-kb.sh --prod              # read-only; no prompt
bash scripts/mount-kb.sh --prod --writable   # asks you to type the database host
```

Two reasons it has to be your terminal rather than a tool call. `--writable`
refuses without a TTY, deliberately, so an agent cannot talk itself into a
writable production mount. And the script leaves `tigerfs` holding its output
pipe, so a foreground mount from anything that waits on that pipe never returns.
Leave it running; it holds the database connection.

**2. In Claude Code, in this repo:** invoke the `kb-direct` skill, then say what
you want done. It is `disable-model-invocation: true`, so it only loads when you
ask for it by name.

**3. When finished:** `bash scripts/mount-kb.sh --kill`.

While a mount is live, four things hold without anyone remembering them: a shell
append into the mount is refused; a write to an *unmounted* mountpoint is refused
(it would silently create an ordinary local file that looks just like the wiki);
a write to a *read-only* mount is refused, naming the database, because that one
reports success and reaches nothing; and the first write opens
`savepoint:laptop-<session-id>` over the whole workspace. Ending a turn having
deferred work without filing a bead is blocked too, and offers both ledgers —
wiki content to the volume, app work to this repo's `.beads`.

What this route does *not* give you, and what the skill makes the agent say
rather than leave you to discover: no signal bead, no conversation event, no
`AGENT_GUIDE.md` in the prompt, and no Revert button in the web UI. Undo is
local git instead:

```bash
git --git-dir=work/kb.git --work-tree=mnt/kb/memory log --oneline
git --git-dir=work/kb.git --work-tree=mnt/kb/memory reset --hard <sha>
```

For a change that wants the deployed machinery but not the deployed model,
mount `--prod` read-only, draft with Claude Code, and hand the finished text to
`mcp__kb-prod__ingest` so the write itself happens inside a real turn.

## Layout

```
app/
  auth.py            Cloudflare Access JWT verification (signature, aud, iss)
  agent.py           Agent SDK wrapper; explicit memory loading; savepoint/turn
  kb.py              Mount health, savepoints, undo, operation log
  turns.py           Detached turns with replayable event buffers
  mcp_catalog.py     Outbound MCP servers: defined in the image, keyed from env
  session_store.py   Postgres transcript persistence
  main.py            HTTP surface
static/index.html    Minimal chat UI, SSE, per-turn revert button
skills/kb-curator/   Teaches the agent how to tend the knowledge base
scripts/             Operational tooling: mount-kb.sh, prod.sh (and the
                     fly.sh / pi.sh it picks between), beads-pull.sh,
                     kb_guard_hook.py (the laptop-side guards), plus the
                     original Phase 0 de-risking spikes
deploy/              target: which host is production, `fly` or `pi`.
                     pi/: the Raspberry Pi's compose stack, its self-deploy
                     and backup scripts and their systemd timers
.claude/             Claude Code's own config for this repo — skills, and the
                     settings.json wiring the guard hook. Dead in production:
                     the app sets setting_sources=[]
docs/                Architecture, hosting comparison, ADRs
```

## Adapting it

**Slack instead of a web UI.** Genuinely worth considering: Slack is already a
secure, authenticated, mobile front end, and it deletes the entire Pages +
Access + SSE + buffering third of this system. The compute layer is unchanged.

**A different host.** `docs/hosting-comparison.md` has the full table with
citations. Short version: Modal VM Sandboxes for a true $0 (recurring free
credits, but `vm_runtime` is experimental and disk does not persist), Cloudflare
Containers for a flat $5 (but ephemeral disk, so rehydrate every wake). Cloud
Run, Railway and Render cannot do this at all.

**No FUSE at all.** If the latency spike comes back ugly, write a thin MCP
server over the same Postgres schema. You lose `ls`/`grep` ergonomics and the
undo semantics, but you can host anywhere — including Anthropic's Managed
Agents — and each tool call becomes one round trip instead of hundreds.

## Licence

MIT. See `LICENSE`.
