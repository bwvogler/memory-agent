"""`app/hosthealth.py` and `GET /api/host-health`: judging the Pi's snapshot.

The snapshot is the committed sample in `tests/fixtures/host-health/`, which
`tests/test_pi_host_health.py`'s stubs produced from the real collector and
which holds the drive's real 2026-12-15 readings. Read as it is, it is the
page the Pi should show today: two standing warnings (old firmware, backups on
the SSD) and nothing bad.

What matters most here is what must NOT happen: a drive with history alarming
on numbers it has always had, and an old snapshot shown as current.
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

from app import hosthealth, main
from app.auth import current_identity

SAMPLE = Path(__file__).parent / "fixtures" / "host-health"
# Two minutes after the sample's collected_at.
NOW = datetime(2026, 12, 15, 10, 2, tzinfo=UTC)


@pytest.fixture
def snapshot() -> dict:
    return json.loads((SAMPLE / "host.json").read_text())


@pytest.fixture
def baseline() -> dict:
    return json.loads((SAMPLE / "smart-baseline.json").read_text())


def cards(snapshot, baseline, now=NOW) -> dict[str, hosthealth.Card]:
    return {c.key: c for c in hosthealth.evaluate(snapshot, baseline, now)}


def texts(card: hosthealth.Card) -> str:
    return " | ".join(f["text"] for f in card.findings)


def attribute(snapshot: dict, attr_id: int) -> dict:
    return next(a for a in snapshot["smart"]["attributes"] if a["id"] == attr_id)


# --- the sample, as the Pi is today -------------------------------------------


def test_the_sample_is_two_standing_warnings_and_nothing_bad(tmp_path):
    shutil.copytree(SAMPLE, tmp_path, dirs_exist_ok=True)

    report = hosthealth.read(tmp_path, NOW)

    assert report["status"] == "fresh"
    assert report["state"] == hosthealth.WARN
    states = {c["key"]: c["state"] for c in report["cards"]}
    assert states == {
        "smart": "warn",
        "power": "ok",
        "disks": "ok",
        "backups": "warn",
        "timers": "ok",
        "containers": "ok",
        "system": "ok",
    }
    assert report["age_seconds"] == 120
    assert report["hostname"] == "memory-agent-pi"


def test_a_drive_with_history_is_judged_by_growth_not_by_zero(snapshot, baseline):
    """On 2026-12-15 attribute 187 read 681. That is not an alarm."""
    smart = cards(snapshot, baseline)["smart"]

    assert [f["state"] for f in smart.findings] == ["warn"]  # the firmware only
    rows = {r["label"]: r for r in smart.rows}
    assert rows["Uncorrectable errors (187)"]["value"] == "681 (baseline 681, +0)"
    assert rows["Uncorrectable errors (187)"]["state"] == "ok"


@pytest.mark.parametrize(
    ("attr_id", "expected"), [(5, "bad"), (187, "bad"), (199, "warn")]
)
def test_an_increase_over_the_baseline_is(snapshot, baseline, attr_id, expected):
    attribute(snapshot, attr_id)["raw"] += 3

    smart = cards(snapshot, baseline)["smart"]

    assert smart.state == expected
    assert "up by 3 since the baseline" in texts(smart)
    row = next(r for r in smart.rows if r["label"].endswith(f"({attr_id})"))
    assert row["value"].endswith("+3)")
    assert row["state"] == expected


def test_old_firmware_is_a_standing_warning(snapshot, baseline):
    assert "EXT0DB6Q" in texts(cards(snapshot, baseline)["smart"])

    snapshot["smart"]["firmware"] = "EXT0DB6Q"
    assert cards(snapshot, baseline)["smart"].state == "ok"


def test_a_baseline_for_another_drive_is_not_used(snapshot, baseline):
    baseline["serial"] = "S1DBNSAF000000X"
    baseline["attributes"]["5"] = 0

    smart = cards(snapshot, baseline)["smart"]

    assert "not this one" in texts(smart)
    assert "up by" not in texts(smart)


def test_no_baseline_yet_says_so(snapshot):
    smart = cards(snapshot, None)["smart"]
    assert "No baseline yet" in texts(smart)


def test_a_failed_or_overdue_self_test(snapshot, baseline):
    snapshot["smart"]["self_test"]["passed"] = False
    snapshot["smart"]["self_test"]["status"] = "Completed: read failure"
    assert cards(snapshot, baseline)["smart"].state == "bad"

    snapshot["smart"]["self_test"]["passed"] = True
    snapshot["smart"]["self_test"]["lifetime_hours"] = 41000
    assert "schedule is not running" in texts(cards(snapshot, baseline)["smart"])


def test_smartctl_saying_the_disk_is_failing_is_bad(snapshot, baseline):
    snapshot["smart"]["exit_status"] = 64 | 8
    assert cards(snapshot, baseline)["smart"].state == "bad"


def test_a_section_the_collector_could_not_read_is_unknown_not_ok(snapshot, baseline):
    snapshot["smart"] = {"error": "smartctl could not read /dev/sda (exit 2)"}

    smart = cards(snapshot, baseline)["smart"]

    assert smart.state == "unknown"
    assert smart.as_dict()["error"].startswith("smartctl could not read")


@pytest.mark.parametrize(
    ("mask", "expected", "phrase"),
    [
        ("0x0", "ok", None),
        ("0x50000", "warn", "Under-voltage has happened since boot"),
        ("0x50005", "bad", "Under-voltage now"),
    ],
)
def test_throttled_bits_are_decoded(snapshot, baseline, mask, expected, phrase):
    snapshot["power"]["throttled"] = mask
    power = cards(snapshot, baseline)["power"]
    assert power.state == expected
    if phrase:
        assert phrase in texts(power)


def test_an_unmounted_backup_card_is_bad(snapshot, baseline):
    snapshot["disks"]["backup"] = {"path": "/mnt/backup", "mounted": False, "fs": None}
    disks = cards(snapshot, baseline)["disks"]
    assert disks.state == "bad"
    assert "lands on the SSD" in texts(disks)


def test_a_full_root_filesystem(snapshot, baseline):
    root = snapshot["disks"]["root"]
    root["used"] = int(root["size"] * 0.93)
    assert cards(snapshot, baseline)["disks"].state == "bad"


def test_backups_on_the_ssd_warn_and_on_another_disk_do_not(snapshot, baseline):
    assert "restores nothing" in texts(cards(snapshot, baseline)["backups"])

    snapshot["backups"]["same_filesystem_as_root"] = False
    assert cards(snapshot, baseline)["backups"].state == "ok"


@pytest.mark.parametrize(("hours", "expected"), [(20, "ok"), (30, "warn"), (60, "bad")])
def test_an_old_newest_backup(snapshot, baseline, hours, expected):
    snapshot["backups"]["same_filesystem_as_root"] = False
    stamp = NOW - timedelta(hours=hours)
    snapshot["backups"]["newest"]["name"] = f"{stamp:%Y%m%dT%H%M%SZ}"
    assert cards(snapshot, baseline)["backups"].state == expected


def test_no_backup_at_all_is_bad(snapshot, baseline):
    snapshot["backups"]["newest"] = None
    assert cards(snapshot, baseline)["backups"].state == "bad"


def test_a_failed_backup_unit_is_bad_and_a_failed_deploy_a_warning(snapshot, baseline):
    units = snapshot["timers"]["units"]
    units["memory-agent-deploy"]["service"]["Result"] = "exit-code"
    assert cards(snapshot, baseline)["timers"].state == "warn"

    units["memory-agent-backup"]["service"]["Result"] = "exit-code"
    assert cards(snapshot, baseline)["timers"].state == "bad"


def test_a_timer_that_is_not_installed(snapshot, baseline):
    snapshot["timers"]["units"]["fstrim"]["timer"]["LoadState"] = "not-found"
    assert "fstrim.timer is not installed" in texts(cards(snapshot, baseline)["timers"])


def test_an_unhealthy_container_is_bad(snapshot, baseline):
    snapshot["containers"]["services"][0]["health"] = "unhealthy"
    assert cards(snapshot, baseline)["containers"].state == "bad"


def test_a_changed_boot_order_warns(snapshot, baseline):
    snapshot["system"]["boot_order"] = "0xf41"
    assert "0xf146" in texts(cards(snapshot, baseline)["system"])


# --- staleness: old green numbers are never shown as current -------------------


def test_a_snapshot_older_than_fifteen_minutes_is_withheld(tmp_path):
    shutil.copytree(SAMPLE, tmp_path, dirs_exist_ok=True)

    # NOW is two minutes after the snapshot, so these are 14 and 16 minutes.
    report = hosthealth.read(tmp_path, NOW + timedelta(minutes=12))
    assert report["status"] == "fresh"

    report = hosthealth.read(tmp_path, NOW + timedelta(minutes=14))
    assert report["status"] == "stale"
    assert report["state"] == "bad"
    assert report["cards"] == []
    assert "Collector not running" in report["message"]


def test_a_mounted_directory_with_no_snapshot_points_at_the_timer(tmp_path):
    report = hosthealth.read(tmp_path, NOW)
    assert report["status"] == "missing"
    assert report["state"] == "bad"
    assert "install.sh" in report["message"]


def test_a_host_without_the_directory_is_not_an_error(tmp_path):
    """Fly: no mount, so no directory - and nothing wrong."""
    report = hosthealth.read(tmp_path / "absent", NOW)
    assert report["status"] == "not_collected"
    assert report["state"] == "unknown"
    assert report["cards"] == []


def test_a_garbled_snapshot_is_not_shown(tmp_path):
    (tmp_path / "host.json").write_text("{not json")
    assert hosthealth.read(tmp_path, NOW)["status"] == "unreadable"


def test_evaluate_does_not_mutate_its_input(snapshot, baseline):
    """A notifier will evaluate the same parsed snapshot more than once."""
    before = copy.deepcopy(snapshot)
    hosthealth.evaluate(snapshot, baseline, NOW)
    assert snapshot == before


# --- the route --------------------------------------------------------------


def _route(path: str) -> APIRoute:
    for route in main.app.routes:
        if isinstance(route, APIRoute) and route.path == path:
            return route
    raise AssertionError(f"no route for {path}")


def test_the_api_and_the_page_require_auth():
    for path in ("/api/host-health", "/health"):
        assert current_identity in [d.call for d in _route(path).dependant.dependencies]


def test_the_route_reads_the_configured_directory(monkeypatch, tmp_path):
    shutil.copytree(SAMPLE, tmp_path, dirs_exist_ok=True)
    monkeypatch.setattr(
        main, "config", dataclasses.replace(main.config, host_health_dir=str(tmp_path))
    )
    # The sample is from 2026-12-15; at today's date it is stale, which is
    # still a snapshot that was found and read.
    assert main.host_health()["status"] in ("fresh", "stale")

    monkeypatch.setattr(
        main,
        "config",
        dataclasses.replace(main.config, host_health_dir=str(tmp_path / "absent")),
    )
    assert main.host_health()["status"] == "not_collected"


def test_healthz_is_left_alone():
    """It is unauthenticated; drive serials and error counts are not public."""
    source = inspect.getsource(main.healthz)
    assert "hosthealth" not in source
    assert "host_health" not in source
