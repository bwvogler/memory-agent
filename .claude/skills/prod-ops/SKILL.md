---
name: prod-ops
description: >
  Reach the deployed Fly machine or its volume safely: scripts/fly.sh's
  --write guard and verb allowlist, scripts/mount-kb.sh's read-only-vs-
  writable production mount, reading and changing prod's task ledger, and
  the Google OAuth 7-day re-auth clock. Use when asked to touch production,
  mount the prod knowledge base, look at prod's tasks, or debug a Google
  integration that went quiet.
disable-model-invocation: true
---

# Touch Production Safely

Nothing here is undoable through a savepoint — the volume that holds the bead
ledger, `kb.git`, and per-user scratch is unreplicated (ADR 0009). Every rule
below exists because a version of it already went wrong once.

To only *read* production's database - costs, decisions, a turn, a
conversation - use the `prod-query` skill instead. It needs no ssh, wakes no
machine and cannot write.

## Non-Negotiable Rules

1. **`scripts/fly.sh` is read-only by default.** `tasks add|update|note` and
   mutating `bd` verbs need `--write`, and past the flag there is no
   confirmation and no undo. The deployed ledger is the `tasks` tables in the
   KB database (ADR 0024); `fly.sh tasks` reaches it. `fly.sh bd` now only
   reaches the old per-user volume ledgers, which were imported once and are
   never read again - a write there goes nowhere.
2. **The `--write` guard is a verb allowlist, not a semantic check** — `run`
   and `shell` bypass it entirely, deliberately (they're the documented
   escape hatch, and announce themselves the way `bd sql` does not). Don't
   assume an unlisted verb is safe just because the guard didn't refuse it;
   the guard is only as good as its list.
3. **`scripts/mount-kb.sh --prod` (without `--writable`) is read-only — and on
   macOS, a "successful" write under it is a silent no-op.** The NFS client
   caches the write and reports success; nothing reaches Postgres. `ls`/`cat`
   right after such a write proves nothing.
4. **`--prod --writable` is the one combination that can destroy production
   from a laptop.** It prompts for the database host as confirmation — read
   that prompt, don't reflexively type it.
5. **Never `fly scale count`.** The volume, bead ledger, and savepoints are
   single-machine by design (ADR 0009) — a second machine gets its own copies
   of all three while sharing one knowledge base with the first. `fly deploy`
   updates in place, so every deploy is a short outage; that's expected, not
   a bug to chase.

## Task Recipes

### Do not pull beads from prod

This repo's bead ledger is retired (CLAUDE.md, "The work ledger"). Do not
run `scripts/beads-pull.sh`: it imports into `.beads/` and exports
`.beads/issues.jsonl`, which is no longer committed to. Prod's tasks are read
where they are.

An `image` task there that should be worked becomes a GitHub issue on this
repo. Write it fresh: say what is wrong with the app and where, and name the
task id. Do not paste the task's text, which can quote a household prompt or
a page, into a public issue.

### Look at prod's tasks

```sh
scripts/fly.sh tasks export                 # every task, as JSONL
scripts/fly.sh tasks export --label image   # what the agent filed about the app
```

Touches no local state. The `prod-query` skill reads the same table over
HTTPS without waking the machine. The `image` label is how the deployed
agent marks an idea about the app rather than the wiki.

### Label a prod task as about the app

```sh
scripts/fly.sh --write tasks update <id> --add-label image
```

### Undo an accidental close

Name the status it had, not just "open": an image task goes back to
`deferred`, or it starts showing up in the prod agent's ready list, which
`deferred` exists to prevent.

```sh
scripts/fly.sh --write tasks update <id> --status deferred   # image tasks
scripts/fly.sh --write tasks update <id> --status open       # anything else
```

### Mount the KB from a laptop

```sh
bash scripts/mount-kb.sh --dev              # local docker-compose Postgres
bash scripts/mount-kb.sh --prod             # read-only, whatever .env points at
bash scripts/mount-kb.sh --prod --writable  # the dangerous one — see Rule 4
bash scripts/mount-kb.sh --kill             # unmount AND stop leftover processes
```

Use `--kill`, not a plain `umount` — a bare unmount can leave the process
still holding a database connection (observed running 12 and 21 hours).

### Re-authenticate a Google integration

The clock: a consent screen left in "Testing" mode expires refresh tokens
every 7 days, and nothing schedules the renewal. Run
`scripts/google-auth.sh <path-to-client.json>` on a laptop (needs a browser),
apply the printed `fly secrets set` line, then check `/healthz`'s
`mcp_catalog` block for `"state": "ready"` and a valid `refresh` — `missing`
means the config isn't there at all, which is a different problem from an
expired token.

## Error Handling

- A writing `tasks` command or mutating `bd` verb refuses without `--write`:
  that's the guard working —
  confirm you actually mean it before adding the flag, don't reflexively
  retry with it.
- A `--prod` write "succeeds" but the next mount doesn't show it: check
  whether `--writable` was actually passed (Rule 3).
- `fly.sh` seems to hang: it wakes a suspended machine itself before running
  anything — give the wake a few seconds before assuming it's stuck.

## Notes

- Full reasoning: CLAUDE.md's "The work ledger" section, and
  `docs/decisions/0009` for why exactly one machine.
- Closing a prod task after the code that resolves it has shipped is
  `/ship`: one line in `docs/shipped-beads.jsonl`.
