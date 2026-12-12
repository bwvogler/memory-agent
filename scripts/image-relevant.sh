#!/usr/bin/env bash
# Does a set of changed paths change what is running in production?
#
# Reads one path per line on stdin and exits 0 if any of them matters to the
# named host, 1 if none does. A deploy restarts the one machine the household is
# talking to, so a merge that cannot change it does not get one.
#
# One list, two readers: the `plan deploy` job in .github/workflows/ci.yml and
# deploy/pi/deploy.sh. It was inline in the workflow while there was one host;
# a second copy is exactly where the two would have drifted, and the drift is
# silent - a path missing from one list is a change that merges green and never
# ships there.
#
# The common part is what the Dockerfile COPYs. Each host adds the files only
# it reads: fly.toml for Fly, deploy/pi/ for the Pi's compose stack.
#
# Usage: git diff --name-only A B | scripts/image-relevant.sh <fly|pi>
set -euo pipefail

common='app/|static/|skills/|bootstrap/|scripts/|entrypoint\.sh$|Dockerfile$|requirements\.txt$|docs/shipped-beads\.jsonl$'

case "${1:-}" in
    fly) own='fly\.toml$' ;;
    pi)  own='deploy/pi/' ;;
    *)   echo "usage: scripts/image-relevant.sh <fly|pi>  (paths on stdin)" >&2; exit 2 ;;
esac

grep -qE "^(${common}|${own})"
