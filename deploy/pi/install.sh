#!/usr/bin/env bash
# Install the systemd timers on a Raspberry Pi: deploys, backups, and the
# host-health snapshot the app's /health page reads.
#
# Run once, with sudo, from the checkout the Pi will deploy from - the units
# are written pointing at wherever this file lives, and run as the user who
# invoked sudo. Safe to run again after moving the checkout or pulling a change
# to the unit files.
#
#   sudo deploy/pi/install.sh
#
# This does not start the app. docs/pi-cutover.md has the order to do things in.
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run with sudo: sudo deploy/pi/install.sh" >&2; exit 1; }

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
user="${SUDO_USER:-root}"

for tool in docker git curl jq flock gzip; do
    command -v "$tool" >/dev/null || { echo "need $tool installed first" >&2; exit 1; }
done
# compose.yml uses `depends_on: required: false`, which older Compose rejects
# with an error about the file rather than about its own age.
compose_version="$(docker compose version --short 2>/dev/null || true)"
[[ -n "$compose_version" ]] || { echo "need the Docker Compose plugin (docker compose)" >&2; exit 1; }
if [[ "$(printf '%s\n' 2.20.0 "${compose_version#v}" | sort -V | head -n1)" != 2.20.0 ]]; then
    echo "Docker Compose $compose_version is too old; need 2.20 or newer." >&2
    exit 1
fi
if [[ "$user" != root ]] && ! id -nG "$user" | tr ' ' '\n' | grep -qx docker; then
    echo "user '$user' is not in the docker group, so the timers could not run docker." >&2
    echo "    sudo usermod -aG docker $user   (then log out and back in)" >&2
    exit 1
fi

install -d -o "$user" /var/lib/memory-agent /var/backups/memory-agent
# Root's, and readable by everyone: host-health.sh runs as root and writes it,
# and compose.yml mounts exactly this directory read-only into the app. Made
# here, before the stack starts, because a bind mount of a missing path makes
# Docker create it - root-owned and empty, which would read as "the timer is
# not installed" rather than as the mistake it was.
install -d -o root -m 755 /var/lib/memory-agent/health

# Where the timers' settings live. Created once and never overwritten, which is
# the whole reason it is not the unit files: those are rewritten below on every
# run, so an edit made there lasted until the next `install.sh`.
defaults=/etc/default/memory-agent
if [[ ! -e "$defaults" ]]; then
    cat > "$defaults" <<'DEFAULTS'
# Settings for the memory-agent timers (deploy and backup). KEY=value lines,
# no quotes needed, no `export`. deploy/pi/install.sh never overwrites this.

# Where nightly backups are written. The default is the same SSD as the data,
# which protects against a bad deploy and not against a dead drive. Point it
# at another disk:
#BACKUP_DIR=/mnt/backup/memory-agent

# How many days of backups to keep.
#BACKUP_KEEP_DAYS=14
DEFAULTS
    chmod 644 "$defaults"
fi

for unit in "$here"/memory-agent-*.service "$here"/memory-agent-*.timer; do
    sed -e "s|@REPO_DIR@|$repo|g" -e "s|@USER@|$user|g" "$unit" \
        > "/etc/systemd/system/$(basename "$unit")"
done

systemctl daemon-reload
systemctl enable --now memory-agent-deploy.timer memory-agent-backup.timer memory-agent-host-health.timer

for f in .env app.env; do
    [[ -f "$here/$f" ]] || echo "NOTE: $here/$f does not exist yet; copy it from the .example beside it."
done
echo "installed. Settings are in $defaults. Timers:"
systemctl list-timers 'memory-agent-*' --no-pager
