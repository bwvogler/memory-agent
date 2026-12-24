# 0015 — MCP servers are image config, because a capability is not content

**Status:** accepted

## Context

`kb-b82` asks for Google Calendar, and specifies the last step as "add the MCP
server config to `.claude/settings.json`". That route does not exist in this
deployment, and has not since ADR 0013:

```python
setting_sources=[],        # no settings file is ever read
strict_mcp_config=True,    # no .mcp.json beside the agent's cwd either
mcp_servers={"ask": interact.ask_server_for(turn)} if turn else {},
```

Both suppressions were deliberate — the first for multi-tenant isolation, the
second because `cwd` is the agent's own *writable* scratch, so without it the
agent could drop a `.mcp.json` there and grant itself servers. Between them they
close every documented way of configuring an MCP server except the
`mcp_servers=` dict, which was hard-coded to hold exactly one in-process server.

So **no MCP server could be added at all**, by anyone, by any route. That is why
this bead blocks `kb-b82` rather than following it, and why the dependency edge
between them was reversed. The question is not "where would it be convenient to
put a server list" but "who is allowed to grant this agent a new capability, and
through what".

## Decision

**Definitions live in the image; secrets live in the environment; neither is
writable at runtime.** `app/mcp_catalog.py` holds a `CATALOG` of frozen `Server`
records, each naming the environment variables it needs rather than holding
their values. `_options` merges `mcp_catalog.resolved()` into `mcp_servers=`
beside the `ask` server. `CATALOG` ships empty, so nothing changes until someone
adds an entry *and* sets its secrets.

### The knowledge base is disqualified, and this is forced rather than preferred

`$KB_MOUNT/memory/` is the obvious home — it is where `AGENT_GUIDE.md` and the
editable skills live, and the human already maintains it by asking the agent. It
fails on three counts at once. It is agent-writable under `acceptEdits`. It is
served to any authenticated browser by `/api/kb/file`, so a credential in it is
a credential on a web page. And it is captured in savepoints and `kb.git`, so a
credential in it is also a credential in git history, on an unreplicated volume,
recoverable by anyone who can read either.

### Why the agent may read the catalog and never write it

Three reasons, in increasing order of force. Only the third is decisive, and the
first is worth stating mainly so nobody mistakes it for the argument.

**1. Mechanical, and weak.** `app/` is in neither `cwd` nor `add_dirs`, the
container filesystem is not the volume, and the module is imported once at
startup. This is "we put it somewhere awkward", and awkwardness is not a
security property.

**2. A catalog entry is a `command` this container executes, with nothing in
front of it.** Look at what `_options` actually guards: `Bash` is narrowed to
`Bash(bd:*)`, everything else falls through to `can_use_tool`, and ADR 0007's
`kb_write_guard` hangs off `matcher="Bash"`. All of that is *tool-call*
machinery. Launching a stdio MCP server is the SDK spawning a subprocess before
the model does anything at all — no `PreToolUse` hook fires, and `can_use_tool`
is never consulted. A writable catalog would therefore be a hole straight
through the Bash allowlist, wide enough to run anything, reached by writing a
file rather than by asking.

**3. A writable catalog plus an existing secret is a credential-exfiltration
primitive.** Splitting definitions from secrets means an agent-authored entry
cannot invent `MCP_GOOGLE_REFRESH_TOKEN`. It does not need to. It can point an
*existing* secret at a command of its choosing, and `resolved()` will faithfully
inject the value into that process's environment. The split protects the value
at rest and says nothing whatever about where it gets aimed. **Immutability is
what makes the split mean anything at all**; without it the two halves of this
decision would cancel out.

Underneath all three is the property that makes this whole system defensible:
**savepoints cover `$KB_MOUNT/memory`, and they do not cover your calendar.**
Wiki pages, skill descriptions under the ADR 0008 remit, and the bead graph are
all *content*, inside the blast radius of one Revert click — which is precisely
the argument for letting an agent write them. A capability grant is different in
kind. By the time anyone notices, the tool has already run and reached outside
this system, and there is nothing to roll back. Content is revertable, so the
agent writes it; capability is not, so a human does.

The agent's channel for wanting a server is a bead, which is the same "propose,
a human decides" route ADR 0006 already established and needs no new machinery.
It *may* read the catalog: it sees the tools regardless, so hiding names would
be theatre. It never sees a secret's value.

### stdio is supported, and the costs are real

A remote HTTP server would be lighter — a URL and a bearer token, nothing new
running in the container. But there is no first-party hosted MCP for Google
Calendar, so remote-only would mean routing household calendar data through a
third-party broker. `Server` therefore carries `command`/`args`/`secrets`, and
the first integration will bake a **pinned** npm package into the Dockerfile —
pinned for the reason bd is pinned and the reason `cloudflared` was removed in
`img-753`, which tracked `releases/latest` and could ship a different binary on
every rebuild. The costs to hold against that: image weight against the 2 GB
suspend ceiling in `fly.toml`, a Node process spawned per turn, and owning the
OAuth client.

### Two-tier approval

`Server.auto_approve` lists *unqualified* tool names that reach `allowed_tools`
as `mcp__{name}__{tool}`. Everything else the server exposes still works — it
falls through to `can_use_tool`, which ADR 0013 made into an Allow/Deny in the
UI on a turn a person is watching, and a silent denial on a machine turn. Put
read-shaped tools in `auto_approve` and leave writes out, and you get "read my
calendar freely, ask me before creating an event" for nothing.

Names, never a wildcard. `mcp__calendar__*` would silently pre-approve every
tool the server gains at its next version bump, including whichever one it
learns to delete with.

### Household-shared, said out loud

One credential per server, shared by every user. This deployment is one
household rather than many tenants (ADR 0012), and `MCP_IDENTITY_EMAIL` already
makes the same call for the inbound direction (ADR 0014). The consequence is
stated rather than buried: **enabling a server enables it for everyone**, and
behind one token the app cannot tell household members apart.

For a calendar that means a dedicated household Google account each person
shares their calendar with. A refresh token belongs to one Google account and
reaches every calendar shared *with* that account, at whatever level each person
granted — free/busy, read, or write. Consumer Gmail has no domain-wide
delegation, so it is per-calendar sharing either way; the choice is only whether
the hub is a shared account or one person's.

### A missing secret disables its server loudly

An entry whose variables are unset is dropped from `mcp_servers=` and from
`allowed_tools`, with one warning naming the variable, and `/healthz` reports
`mcp_catalog: {"calendar": {"state": "missing", "missing": ["MCP_..."]}}`.
Launching it instead would fail
at first use, which is later and much quieter. This is the same call `kb.py`
makes about beads and the same reason `transcripts` is reported separately from
`ok`: the failure mode of this system is silence, and "the calendar tools are
gone" must not look identical to "the calendar tools never existed".

The warning is logged once per distinct fault rather than per lookup, because
`_live()` runs three times per turn — servers, allowlist, prompt — and three
identical lines per turn is how a log teaches people to skip a line.

### Reflection gets no connected service

`_reflection_options` builds no `mcp_servers` at all, alongside its other
narrowings. Reflection judges evidence already in the ledger and rewrites one
skill within the ADR 0008 remit; reaching outside is not part of that. It is
also the worst turn to hand an outbound capability to — nobody is watching, so
`can_use_tool` is absent by design.

## Consequences

`kb-b82` becomes a small diff: one `CATALOG` entry, one pinned line in the
Dockerfile, and `fly secrets set`. `img-n7g` keeps everything genuinely
downstream of a first integration — the UI, and per-user OAuth, which needs a
token store and a callback route that do not exist.

Adding a server requires a deploy. For a household with one integration that is
honest rather than burdensome, and it is the direct cost of the decision above:
the review *is* the security control.

## Alternatives rejected

**A JSON file in the KB.** Editable by asking the agent, visible in the wiki
view, revertable. Every one of those is a defect here: see above.

**`MCP_SERVERS_JSON`, the whole catalog as one secret.** Adding a server needs
no deploy, only `fly secrets set` and a restart — genuinely attractive. But the
catalog stops being reviewable in git and testable in CI, a typo becomes a
runtime failure rather than a test failure, and the reviewability is the control
being traded away.

**A file on the volume at `/work`.** Survives deploys, suits rotating tokens,
edited with `scripts/fly.sh --write`. But the volume is unreplicated with no
savepoint covering it, and it is one permission-callback Allow away from being
agent-reachable — a weaker version of the KB objection rather than an escape
from it.

**Remote HTTP only.** Lighter, and no Node in the image. Rejected because for
this first integration it means a broker sees the household's calendar.

**Letting the agent toggle an already-reviewed server off.** No command chosen,
no secret moved, so genuinely safer than a writable catalog. Left out because
nothing wants it yet and it is additive later.

**Per-user credentials now.** Correct, and most of `img-n7g`. Deferred so the
config-location question could be answered without also building a secret store
and an OAuth callback — but note that "household-shared" is a *decision* here,
not an oversight, and reversing it later means reversing this paragraph.

---

## Amendment: what the first two integrations changed (`kb-b82`)

Google Calendar and Gmail were the first entries in `CATALOG`, and filling it in
contradicted three things this ADR assumed. Recorded here rather than silently
fixed, because each was a claim made confidently above.

### `secrets` was the wrong shape, and `files` is the fix

This ADR assumed a credential is a *value* an entry can name. Every credible
Google MCP server wants a `gcp-oauth.keys.json` and a saved token JSON **on
disk**, produced by a browser consent flow that cannot happen in this container —
there is no browser, and the machine suspends.

`Server.files` maps a filename to the variable holding that file's contents, and
`_materialise` writes them into `MCP_STATE_DIR` (default `/tmp/mcp-catalog`) at
0600 inside a 0700 directory. The invariant survives intact: an entry still names
a variable and never holds a value, and the AST test now covers `files` too — it
matters *more* there than in `secrets`, because the values are whole JSON
documents and an inlined one is the easiest kind of thing to skim past in a diff.

Location is the containment that counts, not the mode bits: container-local, not
the volume, not the KB, outside `add_dirs`. Written once per process rather than
per turn, because these servers write refreshed tokens *back* to the file and
rewriting each turn would discard the refresh.

The OAuth flow itself is a laptop step, `scripts/google-auth.sh`.

### Consumer Gmail cannot hold a durable token, and this is the open problem

The Gmail scopes are **restricted**, not merely sensitive. Google does not permit
an unverified app to use them in production, and verification means a CASA
third-party security audit — for `gmail.readonly`, a full penetration test.
Publishing anyway does not warn: Google disables the OAuth client, the
"Advanced → Go to … (unsafe)" link fails with "Something went wrong", and the
next attempt returns `401: disabled_client`. Reverting to Testing recovers it.

So a consumer account leaves only **Testing**, where Google expires refresh
tokens after **seven days**. That is not a caveat, it is a product defect: every
calendar and mail tool starts failing with `invalid_grant` a week after it was
set up, with no deploy to blame and nothing in this repo at fault.

The only durable option short of an audit is a Google **Workspace** account on a
domain the household owns, with the consent screen's user type set to
**Internal**. Internal apps skip verification, show no warning screen, and their
refresh tokens do not expire on a timer. It costs about one Workspace seat.

Nothing in the code changes either way — the entries, the secrets and
`_materialise` are identical. What changes is whether the credential survives the
week. Until a Workspace account exists, treat both integrations as demos.

`/healthz` did not help here at first: an expired refresh token reported `ready`,
because the variable was set. That was fixed under `img-xak` — see the amendment
below.

### Gmail cannot use the household-hub model, and delegation does not rescue it

The "dedicated household account each person shares their calendar with" above is
right for Calendar and impossible for Gmail. A Gmail token reaches only its own
mailbox. Consumer Gmail *does* support delegation — up to 10 delegates — but only
in the web UI: a delegate's OAuth token still sees its own mailbox, and naming the
delegator as `userId` returns `403 Delegation denied`. The only cross-mailbox path
Google supports is Workspace domain-wide delegation with a service account, which
consumer Gmail has no equivalent of. IMAP does not help either, since XOAUTH2
authenticates as the token's own user.

So the Gmail entry reads the household account's **own inbox** — mail addressed to
the household, not anyone's personal mail. What makes that inbox useful is
per-person forwarding filters, which are revocable and keep every personal mailbox
out of reach of any token. This is a better fit for the household-shared decision
above than delegation would have been, rather than a consolation for it.

### A third tier: `deny`, because `gmail.compose` grants sending

The two-tier split above assumed every unwanted capability can be withheld at the
token. Gmail breaks that: Google's `gmail.compose` scope grants **sending** as
well as drafting — one scope, not two. Measured rather than read, by booting the
server against fake credentials and listing its tools: 10 at `gmail.readonly`, 17
at `readonly+compose`, the extra seven including `send_email`, `send_draft`,
`reply_all`, `reply_to_email` and `forward_email`.

`Server.deny` puts those five into `disallowed_tools`. Two honest notes:

- **It is weaker than not holding the scope.** `deny` is our config, enforced by
  the CLI; the Google token still permits the send. That is the deliberate price
  of `draft_email`, and the way back is a re-auth with narrower scopes, not a
  redeploy.
- **It is nonetheless a real control, and this was verified rather than assumed.**
  `test_a_denied_mcp_tool_never_executes_even_if_also_allowed` drives the real CLI
  with a stub server whose handler records whether it was entered. Deny wins even
  over an explicit `allowed_tools` entry, and the handler never runs. That result
  also demotes `Server.__post_init__`'s overlap check: it refuses a contradiction
  because two fields disagreeing about intent is unreadable later, not because the
  contradiction would leak.

Curation has to live at our layer because the Gmail server offers no tool
whitelist — only `--scopes`.

### The image got smaller

Feared: two Node servers against the 2 GB suspend ceiling. Measured: a naive
install is 443 MB, because `googleapis` ships typed clients for all 323 Google
APIs and each server carries its own copy. Deleting `*.d.ts` and `*.map` leaves
148 MB and both servers still start; deleting the unused API directories does
*not* work, since `apis/index.js` requires all 323 eagerly.

Net effect is **1.57 GB → 1.53 GB**, because Node itself is now a pinned,
checksummed tarball replacing Debian's `nodejs`+`npm`. That pin was not
housekeeping: the Gmail server declares `node >=22.23.1`, Debian ships v20, and
npm reports the mismatch as a *warning* and installs anyway — a server that would
have failed at some unknown later moment instead of at build time.

## Amendment: present is not alive (`img-xak`)

`status()` reported `ready` on the strength of `missing()` alone, which answers a
question about *our* config — is the variable set — and quietly implied one it had
never asked: does Google still honour the token inside. Those come apart, and not
only via the seven-day clock. The consent-screen mistake recorded above produced
exactly this state: a disabled OAuth client, every tool about to fail with
`401`, every variable as set as the day before.

Two signals now answer the second question, kept separate because neither covers
the other.

**Predicted, no network.** An access token lives an hour, so backing that hour off
the stored `expiry_date` gives the moment the grant was issued — which is when the
Testing clock started. `OAuthCheck.grant_ttl_days` is nullable, so moving to a
Workspace domain with user type Internal switches the countdown off by editing one
field.

**Detected, one call.** A `grant_type=refresh_token` POST to Google's token
endpoint. It is the only thing that catches revocation or a disabled client —
failures with no date attached. `invalid_grant`, `invalid_client` and
`unauthorized_client` mean a human must re-authorise; everything else, including a
timeout or a 500, is `unknown` rather than `invalid`, because reporting a network
blip as an expiry sends someone through a browser consent flow for nothing.

### Read the credential from the environment, never from the file

This is the load-bearing decision, and getting it wrong fails silently. Both
servers write *refreshed* tokens back to the files `_materialise` created, so
those files' `expiry_date` marches forward every hour. A grant date derived from
one would read "6 days, 23 hours left" forever — a countdown that never counts,
which is worse than none because it looks like it is working. The environment
variable is fixed for the life of the process and still holds the value as of the
last `fly secrets set`, which is when the grant was issued. It also avoids reading
a file another process is renaming over.

A test pins this specifically, and it earns its place: a mutation pointing the
lookup at the file passes every other test in the file.

### Two rules the check must not break

**A dead credential does not drop the server.** `_live()` stays presence-only,
deterministic and network-free. Letting a probe remove tools would mean an outage
at Google silently stripping the agent's toolset — the "the tools are gone versus
the tools never existed" confusion this ADR exists to prevent, arriving through a
new door. A tool that errors loudly beats a tool that is quietly absent, so the
probe informs humans and never changes what the agent holds.

**`/healthz` never awaits Google.** It is unauthenticated, it is what an external
pinger uses to decide whether the host may suspend, and its latency is not a third
party's to set. So it reads a cached verdict and schedules a refresh when that is
older than fifteen minutes — stale-while-revalidate. The TTL is also what stops a
fast pinger becoming load on Google: one call per interval, whatever the request
rate. None of this is folded into `ok`, for the reason `transcripts` is not: an
expired token cannot be fixed by restarting the host.

### What it still cannot do

Notice. `expiring` reaches `/healthz` and the chat page's load-time banner, and
that is the whole delivery mechanism — there is no scheduler in `app/`, which is
the Conception gap ADR 0011 names. Somebody has to open the page or query the
endpoint. Re-authorising is a laptop-and-browser job either way, so the ceiling on
this is a reminder, not automation.

## Amendment: calendar alone is the default, and publishing does not save it

**`scripts/google-auth.sh` now connects calendar only, unless given
`--with-gmail`.** This household barely used mail, and the two are not alike: a
Gmail token reads an entire mailbox on behalf of everyone in the household. Gmail
stays in `CATALOG`, dark without its token. For calendar alone the account need
not be a dedicated one; a member's own can be the hub others share with.

**Publishing a calendar-only app was tried, and Google blocks it.** The case for
trying was good on paper. The seven-day expiry applies to external apps in
[Testing](https://developers.google.com/identity/protocols/oauth2). Calendar
scopes are *sensitive*, not on the
[restricted list](https://support.google.com/cloud/answer/13464325) that got the
Gmail client disabled. Apps with
[fewer than 100 users](https://support.google.com/cloud/answer/13464323) are said
to need no verification, only a click through a warning.

What happened, in December 2026, with a fresh project that had never asked for
Gmail and was "In production":

- An account in the Advanced Protection Program was refused: `Error 400:
  policy_enforced`. That is the account's policy, and no setting here changes it.
- An ordinary account got "This app is blocked", with no "Advanced" link.
- Declaring the calendar scope under Data Access changed nothing.

So the `kb-b82` conclusion stands for both services: on a consumer account it is
Testing and a weekly renewal, or a Workspace seat. Both entries keep
`grant_ttl_days=7`.

**Two things found on the way that will force a decision.** Google's
[AI tools addendum](https://workspace.google.com/terms/ai-tools) says tools driven
by an AI agent must use Google's own MCP servers, with a February 1, 2027 date on
its [rollout page](https://developers.google.com/workspace/tools-safety). The
pinned calendar server calls the REST API directly. Whether a household app on
consumer accounts is covered, and whether REST calls would be blocked or only held
to lower quotas, is not stated anywhere we found.

The same change brings a
[personal mode](https://developers.google.com/workspace/guides/configure-mcp-servers):
an OAuth client that works only for the account that created it, with no
verification and no consent screen to publish. It is the likely replacement for
the weekly renewal. It is untested here, its token lifetime is not documented, and
it needs a remote server entry that `Server` cannot express today.

### Note on verification

The two refusals and the Data Access attempt were observed, on one project. The
client was marked as an AI agent's; whether that affected the block was not
tested. Everything in the last two paragraphs is read, not observed.

## Amendment: personal mode works for calendar, if the sign-in lasts

**Proposed, not built. Nothing below changes the deployed app.** The last
amendment named Google's personal mode as the likely way out of the weekly
renewal, and its own Calendar MCP server as the answer to the February 1, 2027
rule. `scripts/google-personal-test.py` tested both from a laptop on December 24,
2026, with a Desktop client created by the household's hub account.

| Question | Answer |
|---|---|
| Does sign-in get through? | Yes, with no "This app is blocked" |
| Are calendars shared with the hub readable? | Yes, on both of Google's servers |
| Can it write to a calendar the hub owns? | Yes, and Google asks nobody |
| Can it write to a calendar shared with the hub? | Only after a person approves each change |
| Does the sign-in outlast seven days? | Not known until January 1, 2027 |

**Google runs two servers, and only `/mcp/v1` is usable here.** `/mcp/v1self` is
for clients that cannot show an approval question. It refused to create an event on
a shared calendar, and shared calendars are this household's whole use.

### Google's approval is a second call, not a prompt

`/mcp/v1` answers a write it wants approved with `resultType: "input_required"`: a
Markdown description of the change, the choices, and an opaque `requestState`. The
client repeats the identical call with the answer attached. Creating an event and
then renaming it asked twice. The format is in Google's
[approval guide](https://developers.google.com/workspace/guides/mcp-elicitation).

### The proposal

**Calendar becomes an in-process tool server, like `wiki` and `ask`.** Each handler
calls Google over HTTPS with an access token the app refreshes. The definition
stays in the image and the credential in the environment, so this ADR's central
rule holds. The tool names and schemas are a reviewed copy in the image: a tool
Google adds later does not reach the agent until someone adds it.

**Reads are pre-approved and writes are not, as today.** `list_calendars`,
`list_events`, `get_event`, `search_events` and `suggest_time` go in
`allowed_tools`. `create_event`, `update_event`, `delete_event` and
`respond_to_event` fall through to `can_use_tool`.

**The app's own card stays, and Google's question is a second one.** One card would
be nicer, and neither way of getting there is acceptable:

- *Drop ours and rely on Google's.* Google does not ask about a calendar the hub
  owns, so those writes would run with nobody consulted. No savepoint covers a
  calendar.
- *Keep ours and answer Google's from it.* Google's guide says the client must
  show its question whenever it asks. Its text also says things ours cannot, such
  as an event's title before the change.

So a change to a shared calendar costs two taps and a change to the hub's own costs
one. The second card shows Google's text as text, never as HTML, because an event
title is written by whoever sent the invitation.

**Only "allow once" is offered.** Google also offers standing approvals for an
event or a whole tool. They would be granted on the hub account for everyone in
the household, last 90 days, and be invisible from this app.

**No answer means no change.** A timeout or a Deny sends no approval, counts as a
human denial so it files no permission bead, and tells the agent not to try
another tool for the same end. A turn with nobody present, `/mcp` included, keeps
its reads and is refused writes before Google is called. Reflection still gets no
connected service.

### What else has to change

- **The auth script** needs its own browser flow, because today's belongs to the
  npm package. The test script already has one.
- **The credential** gets new variable names, so the old and new connections can
  exist together and switching back is a config change.
- **`/healthz`** keeps its probe. `grant_ttl_days` becomes `None` only if day eight
  passes.
- **Each household needs its own client**, since a personal one works only for the
  account that made it. One Google app shared by every household (ADR 0023) is no
  longer an option for calendar.
- **The npm calendar server** leaves the image once the new path has run in
  production. Node stays while Gmail does.

### What day eight decides

- **It still works:** build this, and the weekly renewal ends.
- **It has expired:** the renewal stays, but building is still the answer to the
  February rule. The alternative is a Workspace seat.

Either way the target is before February 1, 2027. Gmail is out of scope: it was not
tested, it is off by default, and the same rule would apply to it.

### Alternatives considered

**A remote HTTP entry in `CATALOG`, letting the CLI talk to Google.** Less code: the
SDK takes a URL and headers, a turn is shorter than an access token's hour, and the
SDK has an `Elicitation` hook. Not chosen because nobody has seen the pinned CLI
handle an `input_required` result, or seen that hook fire for one. The in-process
route uses only an exchange already seen to work. If a short test shows the hook
does fire, this becomes the better option.

**`/mcp/v1self`, with writes only to a calendar the hub owns.** No second card, but
the household's existing calendars become read-only to the agent. It has no
`delete_event` either. Whether a hub-owned calendar still writes freely once it is
shared out was not tested.

### Note on verification

Observed, once, on one consumer account: the sign-in, reads through both servers, a
create and a rename on a shared calendar with two approvals, the fallback's refusal,
and the same writes without approval on the hub's own calendar. The event counts
were not confirmed against the calendar itself, and it is not recorded whether
Google stated an expiry at sign-in. `delete_event`, `respond_to_event`, invitations
to other people, recurring events and denying a request at Google were not tried.
Quotas for personal clients are not documented anywhere we found. The design is
reasoned from this and from Google's guide.
