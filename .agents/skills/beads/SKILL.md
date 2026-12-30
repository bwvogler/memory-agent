---
name: beads
description: This repository no longer uses bd or Beads. Read this before running any bd command here, filing or closing a bead, or looking for the task list - it says where work is tracked instead.
---

# Beads is retired in this repository

Do not run `bd create`, `bd close`, `bd update`, `bd export` or
`scripts/beads-pull.sh` here, and do not commit `.beads/issues.jsonl`. That
file is a frozen record.

- **Work on the app or this repository** is a GitHub issue on this
  repository, closed by the pull request that does it (`Fixes #N`).
  `.beads/MOVED.md` maps each old bead id to its issue.
- **Work on the wiki's content** goes to the deployed task ledger
  (`scripts/fly.sh tasks ...`, the `prod-ops` skill).
- **`.beads/hooks`** is where git's hooks live. Leave the directory alone.

The rule, its limits (the repository is public) and the history are in
`CLAUDE.md` under "The work ledger".
