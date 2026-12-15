"""The Raspberry Pi's own health: reading the collector's snapshot and judging it.

`deploy/pi/host-health.sh` runs on the host as root every five minutes and
writes `host.json`; `deploy/pi/compose.yml` mounts that one directory into
the app read-only. This module turns the snapshot into cards for `/health`.

Every threshold is here, each with its reason beside it, and nowhere else -
not in the collector, not in `static/app.js`. The page paints the states this
module decides, so a notifier that reads the same file through `read()` will
call exactly the same things bad. That notifier is the next step; keep
`evaluate()` free of anything request-shaped so it can.

None of this belongs in `/healthz`, which is unauthenticated: a drive's serial
number and error counts are not for the internet. See the amendment in
`docs/decisions/0022`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

OK = "ok"
WARN = "warn"
BAD = "bad"
# A section the collector could not read. Ranked above ok and below warn: it
# must not read as healthy, but it is not evidence that anything is wrong.
UNKNOWN = "unknown"
_RANK = {OK: 0, UNKNOWN: 1, WARN: 2, BAD: 3}

SNAPSHOT = "host.json"
BASELINE = "smart-baseline.json"

# --- thresholds ---------------------------------------------------------------

# The timer runs every five minutes. Fifteen is three missed runs, so one slow
# smartctl does not flip the page, and old green numbers are never shown as
# current for longer than that.
STALE_AFTER = timedelta(minutes=15)

# SMART counters judged by growth over the baseline the collector recorded the
# first time it ran - never against zero. This drive's old firmware left it
# with history (on 2026-12-15: 5=32, 179=32, 183=32, 187=681, and a clean
# extended self-test), which is not an alarm. An increase is.
SMART_COUNTERS: dict[int, tuple[str, str, str]] = {
    5: (
        "Reallocated sectors",
        BAD,
        "each one is a sector the drive gave up on; more means the flash is "
        "still failing",
    ),
    179: (
        "Used reserved blocks",
        BAD,
        "spares drawn to replace failed blocks; when they run out, writes fail",
    ),
    183: (
        "Runtime bad blocks",
        BAD,
        "blocks that failed in use, not at the factory",
    ),
    187: (
        "Uncorrectable errors",
        BAD,
        "reads the drive could not correct: data that came back wrong or not at all",
    ),
    199: (
        "CRC errors",
        WARN,
        "errors on the link to the USB bridge - usually the cable, the bridge "
        "or power, not the flash",
    ),
}

# Attribute 177 on a Samsung drive: the normalised value counts down from 100
# to the rated end of its write endurance. Twenty left is time to buy the
# replacement; at the drive's own threshold it considers itself worn out.
WEAR_LEVELING_ID = 177
WEAR_WARN_AT = 20
TOTAL_WRITTEN_ID = 241
LBA_BYTES = 512

# The 840 EVO's maximum operating temperature is 70 C. In a case on a shelf it
# should sit well under 50; 55 means airflow is worth a look, 65 is close
# enough to the limit that errors become likelier.
DRIVE_TEMP_WARN_C = 55
DRIVE_TEMP_BAD_C = 65

# smartd runs a short self-test every day at 02:00 and a long one on Sundays.
# Two days of power-on time without one means smartd is not running its
# schedule, and a drive with history is the one whose tests matter.
SELF_TEST_MAX_AGE_HOURS = 48

# EXT0DB6Q is Samsung's fix for the 840 EVO reading old data slowly and with
# errors as charge drifts. Older firmware is a standing warning: it does not
# change, but it explains this drive's history and it is fixable.
MIN_FIRMWARE: dict[str, str] = {"Samsung SSD 840 EVO": "EXT0DB6Q"}

# smartctl's exit status is a bit mask. These two describe the disk itself and
# arrive with a full report; bits 0-2 (could not run) are the collector's
# `error`, and bits 5-7 describe history this drive is known to have.
SMARTCTL_DISK_FAILING = 1 << 3
SMARTCTL_PREFAIL_BELOW_THRESHOLD = 1 << 4

# `vcgencmd get_throttled`. The low bits are true now, the high bits have been
# true at some point since boot. Under-voltage is the one that corrupts disks:
# a Pi 5 with an SSD on USB needs the full 5 A supply, and a sagging one shows
# up as I/O errors that look exactly like a failing drive.
THROTTLE_BITS: list[tuple[int, str, str]] = [
    (0x1, BAD, "Under-voltage now: the power supply is sagging under load"),
    (0x2, WARN, "CPU frequency capped now"),
    (0x4, WARN, "Throttled now"),
    (0x8, WARN, "Soft temperature limit active now"),
    (
        0x10000,
        WARN,
        "Under-voltage has happened since boot; a drive error around the same "
        "time may be the supply, not the drive",
    ),
    (0x20000, WARN, "CPU frequency has been capped since boot"),
    (0x40000, WARN, "Throttling has happened since boot"),
    (0x80000, WARN, "Soft temperature limit has been hit since boot"),
]

# The Pi 5 starts throttling at 80 C and stops at 85 C. 70 is the point to
# check the fan before it gets there.
SOC_TEMP_WARN_C = 70
SOC_TEMP_BAD_C = 80

# Postgres and Dolt both fail writes when the disk fills, and a full SSD also
# wears faster. The backup card fills by design and is pruned by retention, so
# it gets more room before it warns.
ROOT_USE_WARN = 0.80
ROOT_USE_BAD = 0.90
BACKUP_USE_WARN = 0.85
BACKUP_USE_BAD = 0.95

# Nightly at 03:40. 26 hours allows for the run's own length; 50 is a second
# missed night, which is no longer a hiccup.
BACKUP_WARN_AFTER = timedelta(hours=26)
BACKUP_BAD_AFTER = timedelta(hours=50)

# How long after its last firing each timer is overdue, and how bad a failed
# last run is. A failed backup is worse than a failed deploy: the deploy is
# retried in five minutes, the backup tomorrow night.
TIMERS: dict[str, tuple[str, timedelta, str]] = {
    "fstrim": ("TRIM (weekly)", timedelta(days=8), WARN),
    "memory-agent-backup": ("Backup (nightly)", timedelta(hours=26), BAD),
    "memory-agent-deploy": ("Deploy check (5 min)", timedelta(hours=1), WARN),
}

# The value set when the Pi was prepared: NVMe, then USB, then SD, then retry -
# which boots the SSD, since there is no NVMe. A different value means the
# EEPROM was reset or reflashed, and whatever did that may have changed more.
EXPECTED_BOOT_ORDER = "0xf146"

# Nothing refreshes the apt cache on its own here, so its pending-upgrade count
# goes stale with it. A month of that and "0 pending" means nothing.
APT_CACHE_WARN_AFTER = timedelta(days=30)


# --- cards --------------------------------------------------------------------


@dataclass
class Card:
    """One area of the page: rows of facts, and what was found wrong."""

    key: str
    title: str
    rows: list[dict[str, str]] = field(default_factory=list)
    findings: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None

    def row(self, label: str, value: object, state: str = OK) -> None:
        self.rows.append({"label": label, "value": _text(value), "state": state})

    def flag(self, state: str, text: str) -> None:
        self.findings.append({"state": state, "text": text})

    @property
    def state(self) -> str:
        if self.error is not None:
            return UNKNOWN
        return worst([f["state"] for f in self.findings])

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "state": self.state,
            "rows": self.rows,
            "findings": self.findings,
            "error": self.error,
        }


def worst(states: list[str]) -> str:
    return max(states, key=_RANK.__getitem__, default=OK)


def _text(value: object) -> str:
    if value is None:
        return "—"
    return str(value)


def _int(value: object) -> int | None:
    try:
        return int(value)  # ty: ignore[invalid-argument-type]
    except (TypeError, ValueError):
        return None


def _section(snapshot: dict[str, Any], key: str, card: Card) -> dict[str, Any] | None:
    """The snapshot's section, or None with the card marked unknown."""
    data = snapshot.get(key)
    if not isinstance(data, dict):
        card.error = "the collector recorded nothing for this section"
        return None
    if "error" in data:
        card.error = str(data["error"])
        return None
    return data


def ago(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "in the future (clock skew?)"
    if seconds < 90:  # noqa: PLR2004 - "1 min ago" reads oddly below this
        return f"{seconds} s ago"
    minutes = seconds // 60
    if minutes < 90:  # noqa: PLR2004
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 48:  # noqa: PLR2004
        return f"{hours} h ago"
    return f"{hours // 24} days ago"


def human_bytes(n: float | None) -> str:
    if n is None:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":  # noqa: PLR2004
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"  # unreachable; keeps ty sure of the return


def _parse_time(value: object) -> datetime | None:
    """An ISO timestamp, `systemctl --timestamp=unix`'s `@1234`, or epoch int."""
    if value in (None, "", "n/a", "0"):
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, UTC)
    text = str(value)
    if text.startswith("@"):
        try:
            return datetime.fromtimestamp(int(text[1:]), UTC)
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --- the areas ----------------------------------------------------------------


def _firmware_below(model: str, firmware: str) -> str | None:
    for prefix, minimum in MIN_FIRMWARE.items():
        if model.startswith(prefix) and firmware and firmware < minimum:
            return minimum
    return None


def smart_card(snapshot: dict[str, Any], baseline: dict[str, Any] | None) -> Card:
    card = Card("smart", "SSD")
    data = _section(snapshot, "smart", card)
    if data is None:
        return card
    model = str(data.get("model") or "")
    serial = str(data.get("serial") or "")
    firmware = str(data.get("firmware") or "")
    card.row("Model", model)
    card.row("Serial", serial)

    minimum = _firmware_below(model, firmware)
    card.row("Firmware", firmware, WARN if minimum else OK)
    if minimum:
        card.flag(
            WARN,
            f"Firmware {firmware} predates {minimum}, Samsung's fix for this "
            "model reading old data slowly and with errors. A standing "
            "warning: it explains the history, and updating fixes it.",
        )

    passed = data.get("passed")
    card.row(
        "Overall",
        {True: "PASSED", False: "FAILED"}.get(passed, "not reported"),
        BAD if passed is False else OK,
    )
    if passed is False:
        card.flag(BAD, "The drive reports its own overall SMART health as FAILED.")
    status = _int(data.get("exit_status")) or 0
    if status & SMARTCTL_DISK_FAILING:
        card.flag(BAD, "smartctl says the disk is failing.")
    if status & SMARTCTL_PREFAIL_BELOW_THRESHOLD:
        card.flag(BAD, "A pre-failure attribute is at or below its threshold now.")

    hours = _int(data.get("power_on_hours"))
    card.row("Power-on time", None if hours is None else f"{hours:,} h")

    temp = _int(data.get("temperature_c"))
    temp_state = OK
    if temp is not None and temp >= DRIVE_TEMP_BAD_C:
        temp_state = BAD
    elif temp is not None and temp >= DRIVE_TEMP_WARN_C:
        temp_state = WARN
    card.row("Temperature", None if temp is None else f"{temp} °C", temp_state)
    if temp_state != OK:
        card.flag(temp_state, f"Drive at {temp} °C; its limit is 70 °C.")

    _self_test(card, data.get("self_test"), hours)
    _counters(card, data, baseline, serial)
    return card


def _self_test(card: Card, test: object, hours: int | None) -> None:
    if not isinstance(test, dict):
        card.row("Last self-test", "none logged", WARN)
        card.flag(WARN, "No self-test in the drive's log; smartd should run one daily.")
        return
    at = _int(test.get("lifetime_hours"))
    age = None if hours is None or at is None else hours - at
    when = "" if age is None else f", {age} power-on h ago"
    state = OK
    if test.get("passed") is False:
        state = BAD
        card.flag(BAD, f"The last self-test did not pass: {test.get('status')}.")
    elif age is not None and age > SELF_TEST_MAX_AGE_HOURS:
        state = WARN
        card.flag(
            WARN,
            f"The last self-test was {age} power-on hours ago; smartd should "
            "run a short one every day, so its schedule is not running.",
        )
    card.row("Last self-test", f"{test.get('type')}: {test.get('status')}{when}", state)


def _counters(
    card: Card, data: dict[str, Any], baseline: dict[str, Any] | None, serial: str
) -> None:
    attrs = {
        _int(a.get("id")): a
        for a in data.get("attributes") or []
        if isinstance(a, dict)
    }
    base: dict[str, Any] = {}
    if baseline is None:
        card.flag(
            WARN,
            "No baseline yet, so growth cannot be judged. The collector records "
            "one on its first successful read.",
        )
    elif serial and baseline.get("serial") != serial:
        card.flag(
            WARN,
            f"The baseline is for drive {baseline.get('serial')}, not this one. "
            f"Delete {BASELINE} on the Pi so the next run records this drive.",
        )
    else:
        base = baseline.get("attributes") or {}
        card.row("Baseline from", baseline.get("recorded_at"))

    for attr_id, (label, state_if_grown, reason) in SMART_COUNTERS.items():
        attr = attrs.get(attr_id)
        if attr is None:
            continue
        raw = _int(attr.get("raw"))
        before = _int(base.get(str(attr_id)))
        if raw is None or before is None:
            card.row(f"{label} ({attr_id})", raw)
            continue
        delta = raw - before
        state = state_if_grown if delta > 0 else OK
        card.row(
            f"{label} ({attr_id})", f"{raw} (baseline {before}, {delta:+d})", state
        )
        if delta > 0:
            card.flag(state, f"{label} up by {delta} since the baseline: {reason}.")

    wear = attrs.get(WEAR_LEVELING_ID)
    if wear is not None:
        value = _int(wear.get("value"))
        thresh = _int(wear.get("thresh")) or 0
        state = OK
        if value is not None and value <= thresh:
            state = BAD
            card.flag(BAD, "Wear leveling is at the drive's own end-of-life threshold.")
        elif value is not None and value <= WEAR_WARN_AT:
            state = WARN
            card.flag(WARN, f"Wear leveling at {value} of 100: plan a replacement.")
        card.row(
            "Wear leveling (177)",
            f"{value} of 100 ({wear.get('raw')} P/E cycles)",
            state,
        )

    written = attrs.get(TOTAL_WRITTEN_ID)
    if written is not None:
        lbas = _int(written.get("raw"))
        card.row(
            "Total written (241)",
            None if lbas is None else human_bytes(lbas * LBA_BYTES),
        )


def power_card(snapshot: dict[str, Any]) -> Card:
    card = Card("power", "Power and heat")
    data = _section(snapshot, "power", card)
    if data is None:
        return card
    raw = str(data.get("throttled") or "")
    try:
        bits = int(raw, 16)
    except ValueError:
        card.error = f"could not read get_throttled's value: {raw!r}"
        return card
    card.row("Throttled", raw, BAD if bits & 0x1 else (WARN if bits else OK))
    for bit, state, text in THROTTLE_BITS:
        if bits & bit:
            card.flag(state, text + ".")

    temp = data.get("soc_temp_c")
    if isinstance(temp, int | float):
        state = OK
        if temp >= SOC_TEMP_BAD_C:
            state = BAD
        elif temp >= SOC_TEMP_WARN_C:
            state = WARN
        card.row("SoC temperature", f"{temp:.1f} °C", state)
        if state != OK:
            card.flag(state, f"SoC at {temp:.1f} °C; the Pi 5 throttles from 80 °C.")
    else:
        card.row("SoC temperature", None)
    return card


def _usage(card: Card, label: str, fs: object, warn_at: float, bad_at: float) -> None:
    if not isinstance(fs, dict):
        card.row(label, None, UNKNOWN)
        return
    size, used, avail = (_int(fs.get(k)) for k in ("size", "used", "avail"))
    if not size or used is None:
        card.row(label, None, UNKNOWN)
        return
    share = used / size
    state = BAD if share >= bad_at else WARN if share >= warn_at else OK
    card.row(
        label,
        f"{share:.0%} used, {human_bytes(avail)} free of {human_bytes(size)}",
        state,
    )
    if state != OK:
        card.flag(state, f"{label} is {share:.0%} full.")


def disks_card(snapshot: dict[str, Any]) -> Card:
    card = Card("disks", "Disk space")
    data = _section(snapshot, "disks", card)
    if data is None:
        return card
    _usage(card, "/ (SSD)", data.get("root"), ROOT_USE_WARN, ROOT_USE_BAD)
    backup = data.get("backup") or {}
    path = backup.get("path") or "/mnt/backup"
    if backup.get("mounted"):
        _usage(
            card,
            f"{path} (backup card)",
            backup.get("fs"),
            BACKUP_USE_WARN,
            BACKUP_USE_BAD,
        )
    else:
        card.row(f"{path} (backup card)", "not mounted", BAD)
        card.flag(
            BAD,
            f"Nothing is mounted at {path}. fstab mounts the card with nofail, so "
            "the Pi boots without it - and anything written there lands on the "
            "SSD it is meant to protect against.",
        )
    return card


def _stamp_time(name: str) -> datetime | None:
    """backup.sh names each run by its UTC start: 20261215T034000Z."""
    try:
        return datetime.strptime(name, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def backups_card(snapshot: dict[str, Any], now: datetime) -> Card:
    card = Card("backups", "Backups")
    data = _section(snapshot, "backups", card)
    if data is None:
        return card
    directory = data.get("dir")
    card.row("BACKUP_DIR", directory)
    if not data.get("exists"):
        card.flag(BAD, f"{directory} does not exist, so no backup has ever run there.")
        return card

    same_fs = data.get("same_filesystem_as_root")
    if same_fs is True:
        card.row("Where", "on the SSD", WARN)
        card.flag(
            WARN,
            "Backups are on the same disk as the data. They survive a bad deploy "
            "and nothing else: a backup on the drive that died restores nothing. "
            "Set BACKUP_DIR in /etc/default/memory-agent.",
        )
    elif same_fs is False:
        card.row("Where", "a different disk from /")
    else:
        card.row("Where", "could not tell", UNKNOWN)

    newest = data.get("newest")
    if not isinstance(newest, dict):
        card.row("Newest", "none", BAD)
        card.flag(BAD, "No complete backup exists.")
    else:
        at = _stamp_time(str(newest.get("name")))
        state = OK
        if at is None:
            state = UNKNOWN
        elif now - at > BACKUP_BAD_AFTER:
            state = BAD
        elif now - at > BACKUP_WARN_AFTER:
            state = WARN
        when = (
            newest.get("name")
            if at is None
            else f"{at:%Y-%m-%d %H:%M} UTC, {ago(now - at)}"
        )
        card.row("Newest", when, state)
        if state in (WARN, BAD):
            card.flag(
                state, "The newest backup is older than a nightly schedule allows."
            )
        card.row("Size", human_bytes(_int(newest.get("size_bytes"))))
        card.row("Contains", ", ".join(newest.get("files") or []) or "nothing")
    card.row("Kept", data.get("count"))
    partials = _int(data.get("partials")) or 0
    if partials:
        card.row("Unfinished runs", partials, WARN)
        card.flag(
            WARN,
            f"{partials} .partial- director{'y' if partials == 1 else 'ies'} left "
            "behind: a backup run was killed before it finished.",
        )
    return card


def timers_card(snapshot: dict[str, Any], now: datetime) -> Card:
    card = Card("timers", "Timers")
    data = _section(snapshot, "timers", card)
    if data is None:
        return card
    units = data.get("units") or {}
    for unit, (label, overdue_after, failed_state) in TIMERS.items():
        info = units.get(unit) or {}
        timer = info.get("timer") or {}
        service = info.get("service") or {}
        if timer.get("LoadState") != "loaded":
            card.row(label, "not installed", WARN)
            card.flag(WARN, f"{unit}.timer is not installed.")
            continue
        last = _parse_time(timer.get("LastTriggerUSec"))
        result = service.get("Result") or "unknown"
        state = OK
        if result != "success":
            state = failed_state
            card.flag(state, f"{unit}.service's last run ended in '{result}'.")
        if last is None:
            state = worst([state, WARN])
            card.flag(WARN, f"{unit}.timer has never fired.")
        elif now - last > overdue_after:
            state = worst([state, WARN])
            card.flag(
                WARN, f"{unit}.timer last fired {ago(now - last)}; it is overdue."
            )
        when = "never" if last is None else ago(now - last)
        card.row(label, f"{when}, {result}", state)

    smartd = data.get("smartd") or {}
    active = smartd.get("ActiveState")
    card.row("smartd", active, OK if active == "active" else WARN)
    if active != "active":
        card.flag(
            WARN,
            "smartmontools.service is not active, so nothing runs the drive's "
            "self-tests or watches it between page loads.",
        )
    return card


def containers_card(snapshot: dict[str, Any]) -> Card:
    card = Card("containers", "Containers")
    data = _section(snapshot, "containers", card)
    if data is None:
        return card
    services = data.get("services") or []
    if not services:
        card.flag(WARN, "No containers belong to the memory-agent compose project.")
    for svc in services:
        if not isinstance(svc, dict):
            continue
        name = svc.get("service") or svc.get("name")
        state = svc.get("state")
        health = svc.get("health")
        restarts = _int(svc.get("restarts")) or 0
        verdict = OK
        if state != "running" or health == "unhealthy":
            verdict = BAD
            card.flag(BAD, f"{name} is {state}{f' and {health}' if health else ''}.")
        elif health == "starting":
            verdict = WARN
            card.flag(WARN, f"{name} is still starting.")
        if restarts:
            verdict = worst([verdict, WARN])
            card.flag(
                WARN, f"{name} has restarted {restarts} times since it was created."
            )
        text = ", ".join(str(p) for p in (state, health) if p)
        card.row(str(name), text, verdict)
    return card


def system_card(snapshot: dict[str, Any], now: datetime) -> Card:
    card = Card("system", "System")
    data = _section(snapshot, "system", card)
    if data is None:
        return card
    card.row("Host", snapshot.get("hostname"))
    card.row("OS", data.get("os"))
    card.row("Kernel", data.get("kernel"))
    uptime = data.get("uptime_seconds")
    if isinstance(uptime, int | float):
        card.row("Up", ago(timedelta(seconds=uptime)).removesuffix(" ago"))
    else:
        card.row("Up", None)

    pending = _int(data.get("pending_upgrades"))
    refreshed = _parse_time(data.get("apt_lists_updated_at"))
    note = "" if refreshed is None else f" (package lists from {ago(now - refreshed)})"
    stale_cache = refreshed is not None and now - refreshed > APT_CACHE_WARN_AFTER
    card.row(
        "Pending upgrades",
        None if pending is None else f"{pending}{note}",
        WARN if stale_cache else OK,
    )
    if stale_cache:
        card.flag(
            WARN,
            "The package lists are over a month old, so the pending count "
            "means little. Run `sudo apt update` to see what is really due.",
        )

    boot_order = data.get("boot_order")
    wrong = bool(boot_order) and boot_order != EXPECTED_BOOT_ORDER
    card.row("BOOT_ORDER", boot_order, WARN if wrong else OK)
    if wrong:
        card.flag(
            WARN,
            f"BOOT_ORDER is {boot_order}, not the {EXPECTED_BOOT_ORDER} set when "
            "the Pi was prepared; the EEPROM was reset or changed.",
        )
    return card


def evaluate(
    snapshot: dict[str, Any], baseline: dict[str, Any] | None, now: datetime
) -> list[Card]:
    """Every card, judged. Pure: the same snapshot and time give the same answer."""
    return [
        smart_card(snapshot, baseline),
        power_card(snapshot),
        disks_card(snapshot),
        backups_card(snapshot, now),
        timers_card(snapshot, now),
        containers_card(snapshot),
        system_card(snapshot, now),
    ]


# --- reading ------------------------------------------------------------------


def _load(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read(directory: Path, now: datetime | None = None) -> dict[str, Any]:
    """The snapshot in `directory`, judged, or why there is none.

    `status` says which of these it is, and is what a notifier keys on along
    with `state`:

    - `not_collected`: the directory does not exist. That is Fly, or any host
      without `deploy/pi/compose.yml`'s mount - not an error.
    - `missing`: the mount is there and nothing has written to it, which almost
      always means the timer was never installed.
    - `unreadable`: a file is there and is not a snapshot.
    - `stale`: older than STALE_AFTER. Its cards are withheld on purpose; old
      green numbers are worse than none.
    - `fresh`: the cards are current.
    """
    now = now or datetime.now(UTC)
    if not directory.is_dir():
        return {
            "status": "not_collected",
            "state": UNKNOWN,
            "message": "Host health is not collected on this host. It is "
            "written by deploy/pi/host-health.sh on the Raspberry Pi.",
            "cards": [],
        }
    path = directory / SNAPSHOT
    if not path.exists():
        return {
            "status": "missing",
            "state": BAD,
            "message": "Collector not running: there is no snapshot yet. The "
            "timer is probably not installed - run `sudo deploy/pi/install.sh` "
            "on the Pi.",
            "cards": [],
        }
    snapshot = _load(path)
    collected = None if snapshot is None else _parse_time(snapshot.get("collected_at"))
    if snapshot is None or collected is None:
        return {
            "status": "unreadable",
            "state": BAD,
            "message": f"Collector not running properly: {SNAPSHOT} is not a "
            "snapshot this app can read.",
            "cards": [],
        }
    age = now - collected
    common = {
        "collected_at": snapshot.get("collected_at"),
        "age_seconds": int(age.total_seconds()),
        "collector_version": snapshot.get("collector_version"),
        "hostname": snapshot.get("hostname"),
    }
    if age > STALE_AFTER:
        return {
            **common,
            "status": "stale",
            "state": BAD,
            "message": f"Collector not running: the last snapshot is from "
            f"{ago(age)}. Check `systemctl status "
            "memory-agent-host-health.timer` on the Pi.",
            "cards": [],
        }
    cards = evaluate(snapshot, _load(directory / BASELINE), now)
    return {
        **common,
        "status": "fresh",
        "state": worst([c.state for c in cards]),
        "message": None,
        "cards": [c.as_dict() for c in cards],
    }
