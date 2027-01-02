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

The steps below make one household by hand. To have them done for you, and
to run several households on your own domain, start a private repository from
[`deploy/operator-template/`](deploy/operator-template/README.md): Terraform
makes the databases, the hostname and the Access application, and a workflow
deploys the app to each household.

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

**Signing in from Claude** (its connector UI, on a phone too) is a toggle on this *same* Application, not a second
one: Edit → Advanced settings → **Managed OAuth**. This is what makes an
unauthenticated non-browser request get a `401` (with a `WWW-Authenticate`
header) instead of a `302` to the hosted login page — Claude's connector
discovery requires the `401` specifically. Add
`https://claude.ai/api/mcp/auth_callback` under **Allowed redirect URIs** in
that same screen — Anthropic's fixed callback for every hosted Claude surface.
`CF_ACCESS_AUD` above does not change; it is still the same Application.

That is all `/mcp/chat` (next) needs: anyone who may use the web app may sign
in there. `/mcp` is separate, because each of its tools starts a turn billed
to your API key with nobody watching, so a person must also be named:

```bash
fly secrets set MCP_OAUTH_EMAILS=alice@example.com,bob@example.com
```

See `docs/decisions/0014`'s amendment for what this does and does not change
about identity.

**Working in the wiki from Claude, on your own subscription.** A person
connected this way can also do the household's wiki work from a chat on
claude.ai or in Claude Code, where no turn is billed to this app's API key.
Every household member can; there is no list to add them to.
That has its own address, `/mcp/chat`: search and read the wiki, the task
list and earlier chats, write and edit pages, file tasks, and have the chat
logged beside the ones held here. Where the household has tables or public
sites, it can read and change those too: each table change is undone from the
Tables view, and a site is only drafted, since publishing stays a click in
the app. Reconnect the connector if it was added before they were turned on,
since a Claude app may keep the tool list it was first given. It carries none of `ingest`, `query`,
`lint` and `reflect`, which stay on `/mcp` and each start a paid turn.

Everyone in the household can read a logged chat, and sees every page
written this way in their app with a Revert button (when the chat's reply
is logged, or within the hour if none comes). A chat and a write are
attributed to whoever signed in, whatever account they use at the other end.

The way in is a plugin, built for your address:

```bash
scripts/build_plugin.py --url https://app.yourdomain.com --out ../wiki-plugin
```

That directory is a marketplace holding one plugin. Push it to a repository
and add the repository in Claude (Customize → Plugins → Add marketplace), or
zip its `plugin/` folder and upload that. Then connect the plugin's server
under Connectors and sign in. In Claude Code, `claude --plugin-dir
../wiki-plugin/plugin` loads it directly; give the sign-in a fixed port and
add its callback (`http://localhost:8765/callback`) to the same Allowed
redirect URIs. The repository can be public: the build writes your address
into it and nothing else, and the address opens nothing without a sign-in on
your allowlist.

The plugin's hooks log each turn, hand the chat the household's guide and
skills with its first message, and put in front of each message the few
wiki pages that may bear on it, as the app does for a message typed there.
**Whether a plugin's hooks run depends on the Claude account**: they did on
an organisation's account and not on a personal one. Without them, or with
a plain connector pointed at `https://app.yourdomain.com/mcp/chat` and no
plugin, reading and writing still work and a write can still be reverted,
but the chat is not logged and no pages are offered: the household sees
what was written and not what was said.

`OUTSIDE_WRITE_IDLE_SECONDS` (120) is how long such a chat holds the wiki
after its last write if its reply has not been logged; messages sent in the
app wait for it. See `docs/decisions/0033` and `0034`.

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

**5. Shape the knowledge base.** The first start writes `memory/AGENT_GUIDE.md`.
It is loaded on every turn; edit it, or ask the agent to.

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

**Everything else is on the Fly volume** — the bead ledger, `kb.git`, per-user
scratch, the SDK transcripts — attached to exactly one machine
(`docs/decisions/0009`). Reach it with:

```bash
scripts/fly.sh doctor            # slug, volume usage, bd versions
scripts/fly.sh tasks export      # the deployed task ledger, as JSONL
scripts/fly.sh run ls -la /work
scripts/fly.sh shell
```

It is read-only by default: `tasks add`, `update` and `note` need `--write`,
because no savepoint covers the task ledger. Two things it
handles that a hand-written `fly ssh` does not — the machine is suspended
(`min_machines_running = 0`, and SSH is not proxy traffic, so it must be woken
over HTTP first), and `flyctl ssh console -C` runs no shell, strips quote
characters and splits on whitespace, so any argument containing a space arrives
mangled unless it is encoded.

This repo's own bead ledger (`.beads/`, `bd`) is retired. Work on the app is
tracked as GitHub issues on this repository; `CLAUDE.md` ("The work ledger")
has the rule and `.beads/MOVED.md` says where each old bead went.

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
deferred work without filing it is blocked too, and offers both places —
wiki content to production's task ledger, app work to a GitHub issue here.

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
  mcp_chat.py        /mcp/chat: the wiki for a chat held in another Claude app
  outside.py         Logging such a chat; outside_writes.py, its wiki writes;
                     outside_data.py, its table and site tools
  session_store.py   Postgres transcript persistence
  main.py            HTTP surface
static/index.html    Minimal chat UI, SSE, per-turn revert button
skills/kb-curator/   Teaches the agent how to tend the knowledge base
plugin/              The Claude plugin that connects to /mcp/chat, before its
                     address is filled in by scripts/build_plugin.py
scripts/             Operational tooling: mount-kb.sh, fly.sh, prod_query.py,
                     kb_guard_hook.py (the laptop-side guards), plus the
                     original Phase 0 de-risking spikes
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
