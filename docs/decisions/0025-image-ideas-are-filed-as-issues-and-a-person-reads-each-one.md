# 0025 — Image ideas are filed as GitHub issues, and a person reads each one first

**Status:** proposed

## Context

The agent is the only user who sees this product from the inside, and most of
what it files is about the application rather than the wiki (ADR 0010). It
cannot act on any of it: no repository, no git, a read-only image. So those
ideas are created `deferred` with the label `image` and wait on the volume
until someone runs `scripts/beads-pull.sh`, which wakes the machine over ssh,
exports them and imports them into this repository's ledger with their ids
preserved.

That route has four moving parts that exist only to carry a paragraph of text
from one place to another:

- **The pull is manual**, so an idea is invisible until someone remembers.
- **Ids are a join key across two ledgers.** A `kb-` bead exists twice, and
  closing it takes a line in `docs/shipped-beads.jsonl` that
  `kb.reconcile_shipped_all` applies at the next startup — with one known
  failure mode where a refused close is recorded as applied.
- **The two copies drift**, safely, but only because `bd import` skips stale
  rows; `CLAUDE.md` spends four paragraphs explaining why that is fine.
- **A second household breaks the join** (ADR 0023): every volume ledger uses
  the prefix `kb`.

GitHub already does all four jobs. An issue is visible when filed, has one
copy, and a pull request that says `Fixes #12` closes it on merge.

**The reason not to simply do it is what the agent has read.** A turn that
files an idea has had the household's wiki, calendar and mail in its context.
An issue is an outbound write to a third party that no savepoint covers (ADR
0015's line: "content is revertable so the agent writes it, capability is not
so a human does"). And this repository is public — checked, not assumed — so
an issue filed here is published.

Two ways that goes wrong, and they differ. The ordinary one is an idea that
quotes its evidence: "the table view broke on the page about <a child's
school>". The other is deliberate: a poisoned page or email telling the agent
to file an issue containing whatever it can read. The pull has been an
unremarked defence against both, because a person reads the changed-field list
before anything reaches git.

## Decision

**The app can file an image idea as a GitHub issue through one single-purpose
tool, and no issue is created until a person has read its exact text and
allowed it. The target repository must be private.**

**One tool, held by the app.** `mcp__ideas__file` is an in-process SDK MCP
tool, like `mcp__wiki__search`. It takes a title and a body and can do two
things: search open issues carrying the label `from-agent`, and create one.
It is not a GitHub MCP server in `mcp_catalog.CATALOG` — that would hand the
agent every tool such a server has, and `Server.deny` is a list someone has to
keep complete. The token is a fine-grained one scoped to the one repository
with Issues read/write and nothing else, named by `GITHUB_ISSUES_TOKEN` and
`GITHUB_ISSUES_REPO`. Unset is the shipped state and means no request is ever
made, the posture `VOYAGE_API_KEY` and `TYPESAFE_API_KEY` already have.

**Never allowlisted.** The tool is left out of `allowed_tools` on purpose, so
every call falls through to `can_use_tool` and draws the permission card (ADR
0013) with the title and body as they would be published. Allow files it;
Deny leaves the idea in the ledger as a `deferred` image task and files
nothing. There is no "always allow".

**A turn with nobody present cannot publish.** Reflection and `/mcp` turns
are non-interactive and get no callback; the CLI refuses anything outside
`allowed_tools` without asking anyone. So on those turns the tool *is*
allowlisted, and its handler reads `Turn.interactive` and takes the other
branch: it writes the same `deferred` image task, says so, and never builds an
HTTP client. A person can then send it from a later interactive turn.
Reflection is where most image ideas come from, so this is the common path,
not the edge.

**The target must be private, and the app checks.** At startup the app reads
the repository's `private` flag with the same token and refuses to file to a
public one; `/healthz` reports the state (`off`, `ready`, `public-refused`,
`unavailable`), not folded into `ok`. For this project that means either
making this repository private or pointing the tool at a private issues-only
repository, from which `Fixes owner/repo#12` still closes across repositories.

**Two checks run before the card, and neither can approve anything.**

1. *Deterministic.* The draft's sentences are searched against the lexical
   index (`kb_chunks`); a verbatim hit means the idea quotes a wiki page. The
   draft is also scanned for names in `HOUSEHOLD_NAMES`, email addresses,
   phone numbers and coordinates. Hits are shown on the card.
2. *Jev, as a fourth purpose `leak`.* It is asked whether the draft discloses
   anything about the household, which catches the paraphrase the first check
   misses. A high probability holds the draft as a task and says why. A low
   one, a timeout, or no key changes nothing: the card still appears.

The direction is the point. Jev follows instructions embedded in the text it
reads, and this text is exactly what an attacker shapes, so a check that could
*clear* a filing would be clearable by the attack. One that can only add
friction returns an injection to the baseline — a person reading the card —
and no worse. ADR 0022 says Jev is never asked about a tool permission; it
still is not. The person grants, and Jev can only withhold.

**Duplicates are found, not filed.** If an open `from-agent` issue has the
same title, the tool returns its URL and files nothing. Escalation stays
local, on the task's priority, as `request_consolidation` does today.

### Rejected

**Auto-approve, on the grounds that the repository is private.** Private
bounds who reads a leak; it does not make sending one acceptable, and with a
second household (ADR 0023) the reader is the operator, a stranger to that
household.

**A GitHub MCP server in the catalog with `auto_approve` empty.** Same card,
far wider reach behind it, and a deny list to maintain.

**Keep the pull and automate it.** It removes the forgetting and keeps the
two-copy ledger, the manifest and the prefix problem.

## Consequences

**`beads-pull.sh`, the id join and `docs/shipped-beads.jsonl` stop being how
image ideas travel.** A `kb-` bead already in both ledgers keeps needing its
manifest line until it closes; nothing new takes that route. The local task
records the issue URL and is closed when filed — it tracked intent, and the
issue now does.

**Ideas arrive only as fast as someone clicks Allow.** A draft queue nobody
drains is the same invisibility the pull had. The backlog projection has to
show held drafts, or this trades one forgotten step for another.

**The repository gets a second tracker beside `.beads/`.** Issues become the
intake and this repository's `img` ledger stays where the work is planned.
Whether development moves to issues entirely is a separate decision; until it
is made, triage means copying an issue into a bead or deciding not to.

**It is the first write this app makes that nothing can undo.** Reverting the
turn does not close the issue. The `tool_result` event carries the URL into
the conversation log, so at least what was published is on record beside the
turn that published it.

**The leak purpose sends drafts to TypeSafe, including the ones that turn out
to be leaky.** That is the same class of text the `search` and `deferral`
purposes already send, and it is off without a key. The purpose gets a free
outcome label — allowed or denied by the person — which is a better label
than the other three have, and its thresholds start unfitted like theirs.

**Every household files into one repository.** The label should carry the
deployment, and a household should be told that an idea they approve is read
by whoever operates the code.

**The permission card becomes load-bearing for confidentiality.** Until now a
wrong Allow ran a tool; here it publishes. The card must show the whole body:
`interact.describe_tool_input` clips its detail at `MAX_DETAIL_CHARS` (200),
which is right for a tool line and would hide most of an issue.

## Note on verification

Nothing here is built. One fact was measured: the GitHub API reports this
repository as `private: false` with issues enabled and 8 open. Everything
else is reasoned from the code and the ADRs it cites: that a tool outside
`allowed_tools` reaches `can_use_tool` is how ADR 0015 describes catalog
tools behaving and was not re-tested for an in-process one; that a
fine-grained Issues token can read the `private` flag rests on GitHub's
documented metadata access, unchecked; and Jev has never been asked a leak
question, so its usefulness for one is unknown. The 200-character clip and
the non-interactive refusal were read in `app/interact.py`; whether the
permission card itself renders that clipped string was not traced into
`static/app.js`.

## Amendment: the target is a separate private repository

Of the two ways to satisfy "the target must be private", the owner chose the
second: this repository stays public and `GITHUB_ISSUES_REPO` names a small
private repository that holds only agent-filed ideas. Nothing the agent writes
is published, and a pull request here closes one with the full reference form,
`Fixes owner/repo#12`. The repository does not exist yet; nothing in this ADR
is built.
