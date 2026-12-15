#!/usr/bin/env bash
# Reach whichever machine is production, without having to remember which.
#
# There are two supported hosts and exactly one is live (docs/decisions/0022).
# deploy/target is the committed answer - `fly` or `pi` - and this hands every
# argument to the matching script, which share subcommands and the read-only
# guard:
#
#   scripts/prod.sh doctor
#   scripts/prod.sh bd ready --json
#   scripts/prod.sh --write bd create "..."
#
# PROD_TARGET overrides the file for one invocation, which is how you look at
# the host you just moved away from. Asking the wrong host is not harmless in
# the way it sounds: the stale one still answers, with a ledger that stopped
# recording on the day of the cutover.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
target="${PROD_TARGET:-$(tr -d '[:space:]' < "$here/../deploy/target")}"

case "$target" in
    fly) exec "$here/fly.sh" "$@" ;;
    pi)  exec "$here/pi.sh" "$@" ;;
    *)   echo "prod.sh: FATAL: deploy/target says '$target'; expected fly or pi" >&2
         exit 1 ;;
esac
