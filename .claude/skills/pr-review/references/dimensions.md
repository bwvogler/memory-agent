# Review dimensions

One finder per dimension, each with only its own brief. They overlap at the
edges on purpose: a defect two finders reach from different directions is
deduplicated in step 5, and one only a narrow brief would notice is not lost.

Common to every dimension:

- **Only the change.** A defect must be introduced by the diff, or made
  reachable or worse by it. Something already broken on the base branch is
  `pre_existing`, reported for the summary and never inline.
- **A failure scenario or nothing.** Every finding names concrete inputs or
  state and the wrong outcome they produce. "This could be a problem" is not a
  finding.
- **Not lint.** ruff (`ALL`) and ty run in CI. Do not report what they catch.
- **Not taste.** No naming, no style, no "consider refactoring".
- Read `references/lessons.md` first. It lists patterns past retros found to
  be false positives here.

## correctness

Logic in the changed code that gives a wrong result: inverted conditions,
off-by-one, wrong variable, an exception path that skips required work, a
return value callers misread, a regex or parser that accepts or rejects the
wrong thing, state mutated in one branch and not the other.

## async-lifecycle

This codebase's recurring failure is a turn that never ends, or ends without
saying so. Look at every `await`, `try`/`except`/`finally`, task and
subprocess the diff touches:

- can a `CancelledError` or `TimeoutError` land here, and what is skipped if it does?
- is a background task held (`turns.spawn`, `kb._reapers`) or can it be garbage-collected?
- does every path reach a terminal state (`turn.finish`, `turn_done`/`turn_failed`)?
- can a subprocess or lock outlive its caller (`index.lock`, the Dolt lock)?
- does anything wait without a bound?

## silent-failure

`kb.py` and `signals.py` log-and-continue on purpose, which means a broken
path looks identical to a working one. Flag a change that makes a failure
invisible: an exception swallowed where the caller needed to know, a
`None`/empty return indistinguishable from success, a status reported as
healthy when it is not. Also flag a comment, docstring or `CLAUDE.md` claim
the changed code contradicts. In this repo a wrong claim is a bug, because
the next session acts on it.

## conventions

Rules written down in this repo and broken by the diff. Quote the exact rule
and its file. Sources: `CLAUDE.md`, ADRs in `docs/decisions/`, `GUIDE.md`
files, and skill files. Examples: an append into the KB mount, a bd flag only
1.2.x has, a third frontmatter key in a bootstrap skill, a new dependency
without a floor and a cap, a pin bumped in one of the two places it lives.
Only flag a rule that applies to the changed file.
