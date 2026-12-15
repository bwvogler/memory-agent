#!/usr/bin/env bash
# Write one JSON snapshot of this Raspberry Pi's health for the app to show.
#
# The app's /healthz covers the application. Nothing covered the host, and the
# host here is one SSD - a 2013 Samsung 840 EVO with a history of read errors -
# holding the wiki, the ledger and, until BACKUP_DIR is pointed elsewhere, the
# backups of both. So this exists to make the drive, the power supply, the disk
# space and the backups visible at /health, behind the same login as the rest.
# docs/decisions/0022 has the amendment saying why the page is in the app.
#
# Run every five minutes as ROOT by memory-agent-host-health.timer (see
# install.sh). Root because smartctl needs the raw disk, and that is also why
# this runs on the host and not in the app container, which has neither root
# nor the disk. The container gets the output directory read-only and nothing
# else (deploy/pi/compose.yml).
#
# It only READS. No self-test is started (smartd schedules those), no fstrim,
# no `apt update` - the pending-upgrade count is from whatever cache exists.
#
# Every section is collected independently: a command that fails records an
# `error` for its own section and the snapshot is still written. A collector
# that died on the first missing tool would show the page "collector not
# running" and hide everything it could have reported.
#
# Output, in HEALTH_DIR (default /var/lib/memory-agent/health):
#   host.json            the snapshot; replaced atomically (temp file + mv), so
#                        the app never reads half of one
#   smart-baseline.json  the drive's SMART counters the first time they were
#                        read. Written ONCE and never overwritten: this drive
#                        has history, so its counters are judged by how much
#                        they have grown, not by whether they are zero. Delete
#                        it by hand after replacing the drive.
#
# Judging the numbers is not done here. Thresholds live in one place, in
# app/hosthealth.py, so a notifier reading this same file judges identically.
set -euo pipefail

collector_version=1
health_dir="${HEALTH_DIR:-/var/lib/memory-agent/health}"
backup_dir="${BACKUP_DIR:-/var/backups/memory-agent}"
backup_mount="${BACKUP_MOUNT:-/mnt/backup}"
# The compose project whose containers are reported (deploy/pi/compose.yml).
project=memory-agent
# Prefixes the /proc, /sys, /etc and /var files read below. Only the tests set
# it; on the Pi it is empty and the paths are the real ones.
root="${HOST_ROOT:-}"

log() { printf '%s host-health: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
fail() { printf '%s\n' "$*" >&2; return 1; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# collect NAME FUNCTION: run one section, keep its JSON object or its error.
#
# Each section runs in a subshell with errexit really on, so its first failed
# command ends that section and nothing else - `cmd || fail "why"` stops there
# with the reason on stderr. Not `if "$fn"` or `"$fn" || ...`: bash ignores
# `set -e` inside anything it is testing, and a failed `docker ps` then ran
# straight on and reported an empty list of containers as the truth. A test
# caught exactly that (tests/test_pi_host_health.py).
collect() {
    local name=$1 fn=$2 rc
    set +e
    ( set -e; "$fn" ) > "$work/$name.out" 2> "$work/$name.err"
    rc=$?
    set -e
    if (( rc == 0 )) && jq -e 'type == "object"' "$work/$name.out" >/dev/null 2>&1; then
        mv "$work/$name.out" "$work/$name.json"
    else
        jq -n --arg e "$(tail -c 500 "$work/$name.err")" \
            '{error: (if $e == "" then "failed without saying why" else $e end)}' > "$work/$name.json"
    fi
}

# --- the SSD ----------------------------------------------------------------

root_disk() {
    # The disk holding /, found rather than assumed to be /dev/sda: the device
    # name is whatever order the kernel enumerated USB in this boot.
    # Called as $(root_disk), where errexit is not inherited: return by hand.
    local src parent
    src="$(findmnt -no SOURCE /)" || { fail "findmnt could not name the device holding /"; return 1; }
    [[ -n "$src" ]] || { fail "findmnt named no device for /"; return 1; }
    parent="$(lsblk -no PKNAME "$src" 2>/dev/null | head -n1)" || true
    if [[ -n "$parent" ]]; then printf '/dev/%s\n' "$parent"; else printf '%s\n' "$src"; fi
}

smart() {
    local dev out rc=0
    dev="$(root_disk)" || return 1
    # -d sat is required: smartctl does not recognise this USB bridge
    # (Sabrent, 152d:a578) and refuses the disk without it.
    out="$(smartctl -j -d sat -a "$dev")" || rc=$?
    # smartctl's exit status is a bit mask. Bits 0 and 1 mean it could not
    # read the disk at all; the others describe the disk (failing, past
    # thresholds, errors logged) and come with a full report, which the app
    # judges. A drive with this one's history sets some of them every time.
    if (( rc & 3 )) || ! jq -e '.model_name' >/dev/null 2>&1 <<<"$out"; then
        fail "smartctl could not read $dev (exit $rc): $(jq -r '[.smartctl.messages[]?.string] | join("; ")' <<<"$out" 2>/dev/null)"
        return 1
    fi
    jq --arg dev "$dev" --argjson rc "$rc" '{
        device: $dev,
        exit_status: $rc,
        model: .model_name,
        serial: .serial_number,
        firmware: .firmware_version,
        passed: .smart_status.passed,
        power_on_hours: .power_on_time.hours,
        temperature_c: .temperature.current,
        self_test: ((.ata_smart_self_test_log.standard.table // [])[0]
            | if . == null then null else
                {type: .type.string, status: .status.string, passed: .status.passed,
                 lifetime_hours: .lifetime_hours} end),
        attributes: [.ata_smart_attributes.table[]?
            | select(.id | IN(5, 177, 179, 183, 187, 199, 241))
            | {id, name, value, worst, thresh, raw: .raw.value}]
    }' <<<"$out" || fail "could not parse smartctl's JSON"
}

# --- power and heat ---------------------------------------------------------

power() {
    local throttled temp=""
    throttled="$(vcgencmd get_throttled)" || fail "vcgencmd get_throttled failed"
    temp="$(cat "$root/sys/class/thermal/thermal_zone0/temp" 2>/dev/null)" || temp=""
    # The raw bit mask; app/hosthealth.py decodes it, so the meaning of each
    # bit is written down once.
    jq -n --arg t "${throttled#throttled=}" --arg temp "$temp" '{
        throttled: $t,
        soc_temp_c: (if $temp == "" then null else ($temp | tonumber) / 1000 end)
    }'
}

# --- disk space -------------------------------------------------------------

filesystem() {
    findmnt -J -b -o TARGET,SOURCE,FSTYPE,SIZE,USED,AVAIL --mountpoint "$1"
}

disks() {
    local rootfs backupfs
    rootfs="$(filesystem /)" || fail "findmnt could not describe /"
    # Exit 1 here is an answer, not a failure: nothing is mounted there, and
    # /mnt/backup is then an ordinary directory on the SSD. fstab mounts the
    # card with `nofail`, so a missing card does not stop the boot - and
    # backups would quietly land on the drive they exist to protect against.
    backupfs="$(filesystem "$backup_mount")" || backupfs='{"filesystems": []}'
    jq -n --argjson r "$rootfs" --argjson b "$backupfs" --arg bm "$backup_mount" '{
        root: $r.filesystems[0],
        backup: {path: $bm, mounted: ($b.filesystems | length > 0), fs: $b.filesystems[0]}
    }'
}

# --- backups ----------------------------------------------------------------

backups() {
    local names="" partials=0 newest="" size_kb="" files="" d same_fs=null rootsrc dirsrc
    if [[ ! -d "$backup_dir" ]]; then
        jq -n --arg dir "$backup_dir" '{dir: $dir, exists: false}'
        return
    fi
    # backup.sh publishes a run by renaming `.partial-STAMP` to `STAMP`, a UTC
    # timestamp, so the last name in glob order is the newest complete run and
    # a leftover `.partial-` is a run that was killed.
    for d in "$backup_dir"/*/; do
        [[ -d "$d" ]] || continue
        d="${d%/}"; d="${d##*/}"
        names="$names$d"$'\n'
        newest="$d"
    done
    for d in "$backup_dir"/.partial-*; do
        [[ -e "$d" ]] && partials=$((partials + 1))
    done
    if [[ -n "$newest" ]]; then
        size_kb="$(du -sk "$backup_dir/$newest" | cut -f1)" || size_kb=""
        files="$(ls -1 "$backup_dir/$newest")" || files=""
    fi
    # Same filesystem as / means the backup is on the SSD: it survives a bad
    # deploy and nothing else. backup.sh defaults to exactly that.
    if rootsrc="$(findmnt -no SOURCE -T /)" && dirsrc="$(findmnt -no SOURCE -T "$backup_dir")"; then
        if [[ "$rootsrc" == "$dirsrc" ]]; then same_fs=true; else same_fs=false; fi
    fi
    jq -n --arg dir "$backup_dir" --arg names "$names" --arg newest "$newest" \
        --arg size_kb "$size_kb" --arg files "$files" --argjson partials "$partials" \
        --argjson same_fs "$same_fs" '{
        dir: $dir,
        exists: true,
        count: ($names | split("\n") | map(select(. != "")) | length),
        partials: $partials,
        same_filesystem_as_root: $same_fs,
        newest: (if $newest == "" then null else {
            name: $newest,
            size_bytes: (if $size_kb == "" then null else ($size_kb | tonumber) * 1024 end),
            files: ($files | split("\n") | map(select(. != "")))
        } end)
    }'
}

# --- timers -----------------------------------------------------------------

# systemctl show's KEY=value lines as one JSON object.
unit_props() {
    systemctl show --timestamp=unix "$@" | jq -R -n '
        [inputs | capture("^(?<k>[^=]+)=(?<v>.*)$")] | map({(.k): .v}) | add // {}'
}

timers() {
    local unit t s out="{}"
    for unit in fstrim memory-agent-backup memory-agent-deploy; do
        # The timer says when it last fired; its service says how that went.
        t="$(unit_props -p LoadState -p LastTriggerUSec -p NextElapseUSecRealtime "$unit.timer")" \
            || fail "systemctl show $unit.timer failed"
        s="$(unit_props -p Result -p ActiveState -p ExecMainStatus "$unit.service")" \
            || fail "systemctl show $unit.service failed"
        out="$(jq --arg u "$unit" --argjson t "$t" --argjson s "$s" '. + {($u): {timer: $t, service: $s}}' <<<"$out")"
    done
    s="$(unit_props -p LoadState -p ActiveState smartmontools.service)" \
        || fail "systemctl show smartmontools.service failed"
    jq --argjson s "$s" '{units: ., smartd: $s}' <<<"$out"
}

# --- containers -------------------------------------------------------------

containers() {
    local ids
    ids="$(docker ps -aq --filter "label=com.docker.compose.project=$project")" \
        || fail "docker ps failed"
    if [[ -z "$ids" ]]; then
        jq -n '{services: []}'
        return
    fi
    # shellcheck disable=SC2086 # one argument per container id, on purpose
    docker inspect $ids | jq '{services: [.[] | {
        name: (.Name | ltrimstr("/")),
        service: .Config.Labels["com.docker.compose.service"],
        state: .State.Status,
        health: (.State.Health.Status // null),
        started_at: .State.StartedAt,
        restarts: .RestartCount
    }]}' || fail "docker inspect failed"
}

# --- the system -------------------------------------------------------------

system() {
    local uptime="" kernel="" os="" pending="" apt_cache="" boot_order=""
    # Each of these is independent and none is worth losing the others for.
    uptime="$(cut -d' ' -f1 "$root/proc/uptime" 2>/dev/null)" || uptime=""
    kernel="$(uname -r 2>/dev/null)" || kernel=""
    os="$(sed -n 's/^PRETTY_NAME="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$root/etc/os-release" 2>/dev/null)" || os=""
    # From the existing cache only: `-s` simulates, and nothing here runs
    # `apt update`. The cache's age goes with it, because "0 pending" from a
    # cache nobody has refreshed in a month means nothing.
    if pending="$(apt-get -s -o Debug::NoLocking=true dist-upgrade 2>/dev/null)"; then
        pending="$(grep -c '^Inst ' <<<"$pending" || true)"
    else
        pending=""
    fi
    apt_cache="$(date -r "$root/var/lib/apt/lists" +%s 2>/dev/null)" || apt_cache=""
    boot_order="$(vcgencmd bootloader_config 2>/dev/null | sed -n 's/^BOOT_ORDER=//p' | head -n1)" || boot_order=""
    jq -n --arg uptime "$uptime" --arg kernel "$kernel" --arg os "$os" --arg pending "$pending" \
        --arg apt_cache "$apt_cache" --arg boot_order "$boot_order" '
        def num: if . == "" then null else tonumber end;
        def str: if . == "" then null else . end;
        {
            uptime_seconds: ($uptime | num),
            kernel: ($kernel | str),
            os: ($os | str),
            pending_upgrades: ($pending | num),
            apt_lists_updated_at: ($apt_cache | num),
            boot_order: ($boot_order | str)
        }'
}

# --- assemble ---------------------------------------------------------------

mkdir -p "$health_dir"
for section in smart power disks backups timers containers system; do
    collect "$section" "$section"
done

collected_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
tmp="$health_dir/.host.json.tmp"
jq -n --argjson v "$collector_version" --arg at "$collected_at" --arg host "$(hostname)" \
    --slurpfile smart "$work/smart.json" --slurpfile power "$work/power.json" \
    --slurpfile disks "$work/disks.json" --slurpfile backups "$work/backups.json" \
    --slurpfile timers "$work/timers.json" --slurpfile containers "$work/containers.json" \
    --slurpfile system "$work/system.json" '{
        collector_version: $v,
        collected_at: $at,
        hostname: $host,
        smart: $smart[0],
        power: $power[0],
        disks: $disks[0],
        backups: $backups[0],
        timers: $timers[0],
        containers: $containers[0],
        system: $system[0]
    }' > "$tmp"
# The app container reads this; it is not secret from it, only from the internet
# (which is why none of it is in the unauthenticated /healthz).
chmod 644 "$tmp"
mv -f "$tmp" "$health_dir/host.json"

# The baseline, once. Only from a reading that has a serial, so a failed first
# run cannot record "nothing" as what this drive looked like.
baseline="$health_dir/smart-baseline.json"
if [[ ! -e "$baseline" ]] && jq -e '.serial' >/dev/null 2>&1 < "$work/smart.json"; then
    jq --arg at "$collected_at" '{
        recorded_at: $at,
        model, serial, firmware,
        attributes: (.attributes | map({(.id | tostring): .raw}) | add // {})
    }' "$work/smart.json" > "$baseline.tmp"
    chmod 644 "$baseline.tmp"
    # -n: never replace one that appeared since the check above.
    mv -n "$baseline.tmp" "$baseline" || true
    rm -f "$baseline.tmp"
    log "recorded the SMART baseline in $baseline"
fi

errors="$(jq -r '[to_entries[] | select(.value | type == "object" and has("error")) | .key] | join(", ")' "$health_dir/host.json")"
if [[ -n "$errors" ]]; then
    log "wrote $health_dir/host.json; these sections failed: $errors"
else
    log "wrote $health_dir/host.json"
fi
