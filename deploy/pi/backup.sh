#!/usr/bin/env bash
# Back up what this Raspberry Pi holds that exists nowhere else.
#
# On Fly the knowledge base was in a hosted Postgres with its own backups, and
# only the volume was at risk. Here both are on one SSD in someone's house, so
# this is not optional: without it a dead drive is the whole wiki. Run nightly
# by memory-agent-backup.timer (see install.sh).
#
# Writes one directory per run under BACKUP_DIR:
#   kb.dump, sessions.dump   pg_dump custom format (skipped only when no local
#                            database is configured, i.e. Postgres is hosted)
#   work.tgz                 the /work volume: every bead ledger, kb.git and
#                            its savepoints, per-user scratch
#
# THIS IS NOT YET A BACKUP. BACKUP_DIR defaults to the same SSD as the data.
# Point it at another disk in /etc/default/memory-agent (install.sh creates
# that file and never overwrites it), or copy the newest directory somewhere else
# (rclone, rsync to a laptop) - a copy on the drive that died restores nothing.
# deploy/pi/.env and app.env are not included: they are secrets, and belong in
# a password manager rather than in a tarball.
#
# Restoring is in docs/pi-cutover.md.
set -euo pipefail

repo="$(cd "$(dirname "$0")/../.." && pwd)"
backup_dir="${BACKUP_DIR:-/var/backups/memory-agent}"
keep_days="${BACKUP_KEEP_DAYS:-14}"
app_url="${PI_APP_URL:-http://127.0.0.1:8080}"

log() { printf '%s backup: %s\n' "$(date -Is)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }
compose() { docker compose -f "$repo/deploy/pi/compose.yml" "$@"; }

# A ledger is an embedded Dolt database and kb.git is a git repo; a tar taken
# while a turn is writing either can catch them mid-write. Wait for idle, but
# not forever - an imperfect backup tonight beats none.
deadline=$(( $(date +%s) + 600 ))
while [[ "$(curl -sS --max-time 10 "$app_url/healthz" 2>/dev/null | jq -r '.busy | tostring' 2>/dev/null)" == true ]]; do
    if (( $(date +%s) >= deadline )); then
        log "WARNING: still busy after 10 minutes; backing up anyway."
        break
    fi
    sleep 20
done

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
tmp="$backup_dir/.partial-$stamp"
mkdir -p "$tmp"
trap 'rm -rf "$tmp"' EXIT

# Whether a local database is *meant* to exist is read from the configuration
# (the localdb profile in deploy/pi/.env), never from what happens to be
# running. It was read from `compose ps` once, so a database that was down,
# restarting, or simply unreachable for a moment looked exactly like "Postgres
# is hosted": the run wrote only the volume, called itself complete, and
# retention then aged out the last good dumps. Captured rather than piped into
# `grep -q`, which under pipefail turns an early match into a failure.
services="$(compose config --services)" \
    || die "could not read the compose configuration; is deploy/pi/.env in place?"
if grep -qx db <<<"$services"; then
    for database in kb sessions; do
        compose exec -T db pg_dump -U postgres -Fc "$database" > "$tmp/$database.dump" \
            || die "pg_dump of '$database' failed. Nothing was written; the previous backups are untouched."
        [[ -s "$tmp/$database.dump" ]] || die "pg_dump of '$database' wrote nothing."
    done
else
    log "no local database configured (no localdb profile); assuming Postgres is hosted and has its own backups."
fi

# tar exits 1 for "a file changed as we read it" and 2 for a real failure. The
# first is expected whenever a turn starts mid-backup, and throwing the whole
# run away for it would also throw away two good database dumps. So 1 is kept,
# loudly, provided the archive is intact; anything else fails the run.
tar_rc=0
compose exec -T app tar -C /work -czf - . > "$tmp/work.tgz" || tar_rc=$?
if (( tar_rc == 1 )); then
    gzip -t "$tmp/work.tgz" || die "tar reported changed files and the archive is damaged."
    log "WARNING: files under /work changed while being read (a turn was writing). \
The archive is intact but a ledger or kb.git in it may be mid-write; tomorrow's run supersedes it."
elif (( tar_rc != 0 )); then
    die "tar of /work failed with status $tar_rc. Nothing was written; the previous backups are untouched."
fi
[[ -s "$tmp/work.tgz" ]] || die "tar of /work wrote nothing."

# Renamed into place only when every step succeeded, so a directory without the
# .partial- prefix is always a complete run.
mv "$tmp" "$backup_dir/$stamp"
trap - EXIT
log "wrote $backup_dir/$stamp ($(du -sh "$backup_dir/$stamp" | cut -f1))"

find "$backup_dir" -mindepth 1 -maxdepth 1 -type d -mtime "+$keep_days" -exec rm -rf {} +
