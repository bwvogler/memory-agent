# Prompt: a host-health dashboard for the Raspberry Pi deployment

The brief this repository's `/health` page was built from, kept beside the
other `docs/pi-*-agent-prompt.md` files so the reasons travel with the work.
It was given to a Claude Code session working in this repository, with no
access to the Pi; everything it says was measured on the Pi is quoted from the
session that prepared it. What was built is in `deploy/pi/host-health.sh`,
`app/hosthealth.py` and the amendment to `docs/decisions/0022`.

---

memory-agent can now run on a Raspberry Pi 5 as well as on Fly. The Pi support (`deploy/pi/`, `docs/pi-cutover.md`, `docs/pi-setup.md`) is on the branch `claude/zealous-sagan-jtv2sz` and is not merged into `main` yet. Branch from it, and say so in the PR so it can be rebased after that branch lands.

I want a page that shows me, at a glance, whether the Pi itself is healthy: the drive, power, disk space, backups. The app's existing `/healthz` covers the application; nothing covers the host.

## The design (already decided)

The page lives inside the app, at `/health`, behind the same login as everything else. On the Pi the app is reached only through a Cloudflare Tunnel and protected by an existing Cloudflare Access application, so an in-app page needs no new hostname, tunnel route or Access policy. A separate `health.` hostname or an off-the-shelf monitor (Netdata, Beszel) was considered and rejected: another door to keep locked, privileged host access for SMART, and no view of app-specific signals like backups.

Three parts:

1. A collector on the host. `deploy/pi/host-health.sh`, run by `memory-agent-host-health.service` + `.timer` every 5 minutes as root (`smartctl` needs it; the app container has neither root nor the disk). It writes one JSON snapshot atomically (temp file + `mv`) to `/var/lib/memory-agent/health/host.json`. Follow the pattern of `memory-agent-backup.service`/`.timer` and `backup.sh`: `@REPO_DIR@` placeholders filled by `install.sh`, settings via `EnvironmentFile=-/etc/default/memory-agent`, `set -euo pipefail`, and the same comment style explaining why. Add the timer to `install.sh`'s `systemctl enable --now` line.
2. A read-only bind mount of `/var/lib/memory-agent/health` into the `app` service in `deploy/pi/compose.yml`. Only that directory, `:ro`. Nothing else of the host.
3. In the app: an authenticated `GET /api/host-health` that reads the file and returns it with its age, and a `/health` view in the existing web UI (`static/`, Material 3 tokens in `app.css`, icons via `ICONS`/`icon()` in `app.js`, no build step, no new frontend dependency).

## What the snapshot holds

Collect each item independently; one failing command records an error for that item and never aborts the snapshot.

- SSD SMART: `smartctl -j -d sat -a <dev>`. `-d sat` is required: smartctl does not recognise the Sabrent USB bridge (152d:a578) and refuses without it. Find the device from the root filesystem rather than hardcoding `/dev/sda`. Keep model, serial, firmware, overall health, power-on hours, temperature, the most recent self-test result and its age, and attributes 5 (Reallocated_Sector_Ct), 177 (Wear_Leveling_Count), 179, 183 (Runtime_Bad_Block), 187 (Uncorrectable_Error_Cnt), 199 (CRC_Error_Count), 241 (Total_LBAs_Written).
- Power and heat: `vcgencmd get_throttled` (decode the bits: under-voltage now vs since boot) and the SoC temperature.
- Disk space on `/` and `/mnt/backup`, and whether `/mnt/backup` is actually a mountpoint (`findmnt`), not just an empty directory.
- Backups: the newest directory under `BACKUP_DIR`, its time and size, and whether `BACKUP_DIR` is on the same filesystem as `/`. That last one is a warning in itself: `backup.sh` defaults to the SSD, and a backup on the drive that died restores nothing.
- Timers: last run and result of `fstrim.timer`, `memory-agent-backup.timer`, `memory-agent-deploy.timer`; whether `smartmontools.service` is active.
- Containers: state and health of the compose services.
- System: uptime, kernel, OS release, pending apt upgrades (count only, from what is already cached; never run `apt update`), and `BOOT_ORDER`.
- `collected_at` and a collector version, so the page can tell stale from fresh.

## How the page reads

- One card per area with a clear ok / warning / bad state. Thresholds live in one place in Python (not split between server and JS), each with its reason beside it.
- SMART counters are judged against a baseline, not against zero. This drive has history from old firmware. On 2026-12-15 it read: firmware EXT0BB6Q; attribute 5 = 32, 179 = 32, 183 = 32, 187 = 681; a clean extended self-test. Those are not alarms; an increase is. Store the baseline in a file in `/var/lib/memory-agent/health/` that the collector writes the first time and never overwrites, and show the delta. Flag firmware older than EXT0DB6Q as a standing warning.
- The page reports its own staleness: a snapshot older than 15 minutes turns the whole page to "collector not running" rather than showing old green numbers. A missing file is the same state, with a message that the timer is probably not installed.
- Render every value with `textContent`; host command output is untrusted, like everything else the UI draws.

## Rules

- Never put any of this in `/healthz`. It is unauthenticated, and drive serials and error counts are not public. Leave `/healthz` exactly as it is.
- `/api/host-health` uses the same auth dependency as the other `/api/` routes. On Fly, where there is no file, it answers that host health is not collected on this host, and the page says so. It is not an error.
- No new Python or JS dependency, nothing new installed on the host (`smartctl`, `vcgencmd`, `jq`, `findmnt` are all present).
- The collector only reads: no self-tests started, no `fstrim`, no `apt update`.
- Follow `CLAUDE.md`: ruff `ALL` and ty pass; fast-tier tests for the new code (see `tests/test_pi_backup.py` and `tests/test_pi_deploy.py` for how Pi scripts are tested without a Pi); a browser check of the page with the `browser-test` skill; an ADR, or an amendment to the Pi one, via the `adr` skill, saying why the page is in-app and why `/healthz` was left alone.
- Push notifications are out of scope, but keep the snapshot and threshold logic reusable: the next step is a small notifier that reads the same file and pushes on a state change.

## Facts about the live Pi

- Raspberry Pi OS (Debian 13.8 trixie), aarch64, kernel 6.18.65+rpt-rpi-2712, page size 16384.
- Root is `/dev/sda2` on a Samsung SSD 840 EVO 250GB behind the bridge above, at 5000M with `uas`. `/dev/disk/by-id/ata-Samsung_SSD_840_EVO_250GB_S1DBNSADB86411M` is a stable path.
- `BOOT_ORDER=0xf146`. `throttled=0x0`.
- A 119 GiB SD card is ext4 labelled `backup`, mounted at `/mnt/backup` via fstab with `nofail`. `/mnt/backup/memory-agent` exists, owned by the login user. `BACKUP_DIR` is not yet pointed at it.
- `smartd` watches the SSD with `-d sat`: short test daily 02:00, long test Sundays 03:00. Its alerts go nowhere yet.
- Docker 29.10.2, Compose v5.8.1. The stack has not been started.

## Done looks like

A PR against `claude/zealous-sagan-jtv2sz` with the collector, unit files, `install.sh` change, compose mount, endpoint, page, tests, docs and ADR, and all four CI checks green. The PR description gives the exact commands to run on the Pi to install the timer and see the first snapshot, plus a screenshot of the page rendered from a sample snapshot showing one warning state.
