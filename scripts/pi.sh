#!/usr/bin/env bash
# Look at the Raspberry Pi deployment and its volume from a laptop.
#
# The Pi twin of scripts/fly.sh, with the same subcommands and the same
# read-only guard, for the same tier: the bead ledger, kb.git, per-user scratch
# and the SDK transcripts, which live on a Docker volume on that one machine
# (docs/decisions/0009, docs/decisions/0022). Use scripts/prod.sh unless you
# specifically mean the Pi - it picks whichever host deploy/target names.
#
# Usage:
#   scripts/pi.sh doctor                  # slug, disk, bd versions
#   scripts/pi.sh bd ready --json         # the deployed ledger
#   scripts/pi.sh run ls -la /work
#   scripts/pi.sh shell                   # interactive
#
# Read-only by default. Anything that mutates the ledger needs --write, because
# that graph sits on an unreplicated volume with no savepoint covering it.
#
# PI_HOST is whatever `ssh` should be given - a Host alias in ~/.ssh/config is
# the intended use, so the address of a machine in someone's house is not
# written into a public repo. PI_CONTAINER matches `container_name` in
# deploy/pi/compose.yml.
set -euo pipefail

HOST="${PI_HOST:-memory-agent-pi}"
CONTAINER="${PI_CONTAINER:-memory-agent}"
SLUG_OVERRIDE="${PI_USER_SLUG:-}"
WRITE=0

log() { printf 'pi.sh: %s\n' "$*" >&2; }
die() { log "FATAL: $*"; exit 1; }

# --- getting a command there intact ------------------------------------------

# Two things differ from fly.sh and one does not. There is nothing to wake: the
# Pi does not suspend. And ssh DOES run a shell on the far side, so quoting is
# possible - but it is one more layer to get wrong (local shell, remote shell,
# docker exec), so this sends the same thing fly.sh does: a Python program
# encoded as a list of byte values, which is digits, commas and brackets and
# needs exactly one pair of single quotes to survive any of them.
#
# Not on stdin, although `docker exec -i ... python3 -` would be shorter:
# stdin stays free for the command itself.
remote_py() {
    local program="$1" encoded
    encoded="$(PROGRAM="$program" python3 -c '
import os
print(",".join(str(b) for b in os.environ["PROGRAM"].encode()))
')"
    ssh "$HOST" "docker exec -i ${CONTAINER} python3 -c 'exec(bytes([${encoded}]).decode())'"
}

# Run an ordinary command, with its argv preserved exactly.
remote_run() {
    local argv
    argv="$(python3 -c '
import sys
print(repr(sys.argv[1:]))
' "$@")"
    remote_py "import subprocess,sys;sys.exit(subprocess.run(${argv}).returncode)"
}

# --- which directory is ours -------------------------------------------------

# Discovered rather than assumed, for fly.sh's reason: bd against a missing
# path exits cleanly with an empty ledger, which reads as "nothing there"
# rather than "wrong place".
slug() {
    [[ -n "$SLUG_OVERRIDE" ]] && { printf '%s\n' "$SLUG_OVERRIDE"; return 0; }

    # </dev/null because ssh reads stdin unless told not to, and this lookup
    # runs first: without it `pi.sh bd import - < file` fed the file to the
    # lookup and left the import an empty stdin.
    local found
    found="$(remote_py '
import os
base = "/work"
print("\n".join(sorted(
    d for d in os.listdir(base)
    if os.path.isdir(os.path.join(base, d, ".beads"))
)))
' </dev/null)"
    found="$(printf '%s' "$found" | tr -d '\r' | sed '/^$/d')"

    [[ -z "$found" ]] && die "no ledger found under /work on $HOST. \
Run: scripts/pi.sh run ls -la /work"
    if [[ "$(printf '%s\n' "$found" | wc -l)" -gt 1 ]]; then
        die "several users have a ledger on $HOST:
$found
Pick one with --user <slug> or PI_USER_SLUG."
    fi
    printf '%s\n' "$found"
}

# --- read-only by default ----------------------------------------------------

GUARD_SELF="scripts/pi.sh"
# shellcheck source=scripts/lib/ledger-guard.sh
source "$(dirname "$0")/lib/ledger-guard.sh"

# --- subcommands -------------------------------------------------------------

cmd_bd() {
    [[ $# -gt 0 ]] || die "usage: scripts/pi.sh bd <args...>"
    check_read_only "$@"   # before any ssh: a refusal should cost nothing
    local dir argv
    dir="/work/$(slug)"
    argv="$(python3 -c 'import sys;print(repr(["bd","-C",sys.argv[1]]+sys.argv[2:]))' "$dir" "$@")"
    # Matches _bd_env() in app/kb.py: bd prompts on a TTY and would hang a
    # headless invocation forever.
    remote_py "import subprocess,sys,os
env = dict(os.environ, BD_NON_INTERACTIVE='1', CI='true')
sys.exit(subprocess.run(${argv}, env=env).returncode)"
}

cmd_doctor() {
    local s
    s="$(slug)"
    printf 'host       %s (container %s)\n' "$HOST" "$CONTAINER"
    printf 'user slug  %s\n' "$s"
    printf 'bd local   %s\n' "$(bd version 2>/dev/null | head -1 || echo 'not installed')"
    printf 'bd pinned  %s (Dockerfile)\n' \
        "$(grep -o 'BEADS_VERSION=[0-9.]*' "$(dirname "$0")/../Dockerfile" | cut -d= -f2)"
    echo
    remote_py '
import os, shutil, subprocess
print("bd remote  " + subprocess.run(["bd","version"],capture_output=True,text=True).stdout.strip())
u = shutil.disk_usage("/work")
print("volume     %.2f GB used of %.2f GB" % (u.used/1e9, u.total/1e9))
print()
print("/work:")
for d in sorted(os.listdir("/work")):
    p = os.path.join("/work", d)
    kind = "ledger" if os.path.isdir(os.path.join(p, ".beads")) else "dir"
    print("  %-34s %s" % (d, kind))
'
    echo
    echo "bd versions must match: bd refuses to open a database written by a"
    echo "newer schema, and a newer local bd would silently upgrade .beads/ here."
    echo
    echo "What is deployed, and when the last backup ran, are on the Pi itself:"
    echo "    ssh $HOST <checkout>/deploy/pi/deploy.sh status"
}

usage() {
    cat >&2 <<'USAGE'
usage: scripts/pi.sh [--write] [--user SLUG] [--host SSH_HOST] <command>

  doctor            slug, volume usage, bd versions local vs deployed
  slug              print the discovered user slug
  bd <args...>      run bd against the deployed ledger (read-only)
  run <cmd...>      run any command in the app container
  shell             interactive session in the app container

The knowledge base is not here - it is in Postgres. See scripts/mount-kb.sh.
USAGE
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --write) WRITE=1; shift ;;
        --user) SLUG_OVERRIDE="${2:-}"; shift 2 ;;
        --host) HOST="${2:-}"; shift 2 ;;
        -h|--help) usage ;;
        *) break ;;
    esac
done

[[ $# -gt 0 ]] || usage
command -v ssh >/dev/null || die "ssh not on PATH"

subcommand="$1"; shift
case "$subcommand" in
    doctor) cmd_doctor ;;
    slug)   slug ;;
    bd)     cmd_bd "$@" ;;
    run)    [[ $# -gt 0 ]] || die "usage: scripts/pi.sh run <cmd...>"
            remote_run "$@" ;;
    shell)  exec ssh -t "$HOST" "docker exec -it ${CONTAINER} bash" ;;
    *)      usage ;;
esac
