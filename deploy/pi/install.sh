#!/usr/bin/env bash
# Install the two systemd timers on a Raspberry Pi: deploys and backups.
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

for tool in docker git curl jq; do
    command -v "$tool" >/dev/null || { echo "need $tool installed first" >&2; exit 1; }
done
if [[ "$user" != root ]] && ! id -nG "$user" | tr ' ' '\n' | grep -qx docker; then
    echo "user '$user' is not in the docker group, so the timers could not run docker." >&2
    echo "    sudo usermod -aG docker $user   (then log out and back in)" >&2
    exit 1
fi

install -d -o "$user" /var/lib/memory-agent /var/backups/memory-agent

for unit in "$here"/memory-agent-*.service "$here"/memory-agent-*.timer; do
    sed -e "s|@REPO_DIR@|$repo|g" -e "s|@USER@|$user|g" "$unit" \
        > "/etc/systemd/system/$(basename "$unit")"
done

systemctl daemon-reload
systemctl enable --now memory-agent-deploy.timer memory-agent-backup.timer

for f in .env app.env; do
    [[ -f "$here/$f" ]] || echo "NOTE: $here/$f does not exist yet; copy it from the .example beside it."
done
echo "installed. Timers:"
systemctl list-timers 'memory-agent-*' --no-pager
