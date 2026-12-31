---
name: ship
description: >
  Close a task in prod's ledger after the code that resolves it has shipped:
  verify the id against prod and append the docs/shipped-beads.jsonl manifest
  line. This repo's own bead ledger is retired, so there is no `bd close` and
  no export. Use when asked to ship or close out a prod task, or right after
  merging a change that resolves one.
argument-hint: "[task-id]"
arguments: [id]
disable-model-invocation: true
---

# Ship a change that resolves a prod task

This repo's bead ledger (`.beads/`) is retired: do not run `bd close` or
`bd export`, and do not commit `.beads/issues.jsonl`. An `img-` id has no
copy in prod and needs nothing from this skill. Work on the app is a GitHub
issue on this repo, closed by its pull request's `Fixes #N`; `.beads/MOVED.md`
says which issue an old bead id became.

What is left is the manifest. A task in prod's ledger (usually a `kb-` id) is
closed by a line in `docs/shipped-beads.jsonl`, applied by
`reconcile_shipped` at the next deploy's startup.

## Rules

1. **Verify `$id` against prod first**: `scripts/fly.sh tasks export`, or the
   `prod-query` skill. A wrong id is not caught downstream:
   `reconcile_shipped` records whatever id it is given as applied and never
   retries, silently.
2. **`docs/shipped-beads.jsonl` is append-only.** Never edit an existing line.

## Steps

1. Confirm the task exists in prod and is open.
2. Append one line to `docs/shipped-beads.jsonl`:
   ```json
   {"id": "kb-xxx", "summary": "<what shipped, present tense>. See docs/decisions/NNNN.", "commit": "<short sha>"}
   ```
   Match the shape of the existing entries: the summary ends with an ADR
   pointer when the change has one.
3. Stage `docs/shipped-beads.jsonl` with the change. The task closes when the
   commit deploys.

## Rescuing an id already recorded as applied

If an id is in the manifest and its task is still open in prod (a wrong id
was fixed by hand, or the manifest was edited), `reconcile_shipped` will not
retry it. Two commands against prod's ledger, and the second is the one that
matters, since a hand close writes no note:

```sh
scripts/fly.sh --write tasks update <id> --status closed --reason "shipped by hand"
scripts/fly.sh --write tasks note <id> "<manifest summary> (commit <sha>)"
```

## Notes

- Full reasoning: CLAUDE.md's "The work ledger" section, and
  `docs/decisions/0010` for why ids are shared with prod at all.
- The `prod-ops` skill covers reaching prod's ledger for anything else.
