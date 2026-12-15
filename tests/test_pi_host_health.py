"""`deploy/pi/host-health.sh`, with every host tool stubbed.

The collector's job is to keep writing a snapshot whatever the host is doing,
because the page reads "no snapshot" as "collector not running" and shows
nothing else. So most of what is pinned here is independence: one tool that
fails costs its own section, never the file. The rest is the two promises the
page depends on - the baseline is written once and never again, and the
collector never does anything but read.

Nothing here needs a Pi. smartctl, vcgencmd, findmnt, lsblk, systemctl, docker
and apt-get are stubs that answer from files the test writes and log how they
were called; /proc, /sys and /etc come from HOST_ROOT.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PI = REPO / "deploy" / "pi"
COLLECTOR = PI / "host-health.sh"
SMARTCTL_JSON = Path(__file__).parent / "fixtures" / "host-health" / "smartctl.json"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None, reason="host-health.sh needs jq, as it does on the Pi"
)

# Each stub appends its argv to $FIXTURES/calls, then answers from $FIXTURES.
STUBS = {
    "smartctl": r"""#!/bin/sh
echo "smartctl $*" >> "$FIXTURES/calls"
if [ -f "$FIXTURES/smartctl-fails" ]; then
  echo '{"smartctl": {"messages": [{"string": "Unknown USB bridge"}]}}'
  exit 2
fi
cat "$FIXTURES/smartctl.json"
exit "$(cat "$FIXTURES/smartctl-status" 2>/dev/null || echo 0)"
""",
    "vcgencmd": r"""#!/bin/sh
echo "vcgencmd $*" >> "$FIXTURES/calls"
case "$1" in
  get_throttled) echo "throttled=$(cat "$FIXTURES/throttled")" ;;
  bootloader_config) printf '[all]\nBOOT_UART=1\nBOOT_ORDER=0xf146\n' ;;
  *) exit 1 ;;
esac
""",
    "findmnt": r"""#!/bin/sh
echo "findmnt $*" >> "$FIXTURES/calls"
for last; do :; done
case "$*" in
  "-no SOURCE /") echo /dev/sda2 ;;
  *"-T /") echo /dev/sda2 ;;
  *"-T "*) cat "$FIXTURES/backup-dir-source" ;;
  *"--mountpoint /")
    echo '{"filesystems": [{"target": "/", "source": "/dev/sda2", "fstype": "ext4",
      "size": 245107195904, "used": 31457280000, "avail": 201234567168}]}' ;;
  *"--mountpoint "*)
    [ -f "$FIXTURES/backup-mounted" ] || exit 1
    echo '{"filesystems": [{"target": "'"$last"'", "source": "/dev/mmcblk0p1",
      "fstype": "ext4", "size": 125000000000, "used": 2000000000,
      "avail": 116000000000}]}' ;;
  *) exit 1 ;;
esac
""",
    "lsblk": '#!/bin/sh\necho "lsblk $*" >> "$FIXTURES/calls"\necho sda\n',
    "systemctl": r"""#!/bin/sh
echo "systemctl $*" >> "$FIXTURES/calls"
for unit; do :; done
[ -f "$FIXTURES/units/$unit" ] && { cat "$FIXTURES/units/$unit"; exit 0; }
case "$unit" in
  *.timer) printf '%s\n' LoadState=loaded LastTriggerUSec=@1797300000 \
             NextElapseUSecRealtime=@1797300300 ;;
  *) printf '%s\n' Result=success ActiveState=inactive ExecMainStatus=0 \
       LoadState=loaded ;;
esac
""",
    "docker": r"""#!/bin/sh
echo "docker $*" >> "$FIXTURES/calls"
if [ -f "$FIXTURES/docker-fails" ]; then
  echo "Cannot connect to the Docker daemon" >&2; exit 1
fi
case "$1" in
  ps) printf 'aaa\nbbb\n' ;;
  inspect) cat <<'JSON'
[{"Name": "/memory-agent", "RestartCount": 0,
  "Config": {"Labels": {"com.docker.compose.service": "app"}},
  "State": {"Status": "running", "StartedAt": "2026-12-15T09:00:00Z",
            "Health": {"Status": "healthy"}}},
 {"Name": "/memory-agent-db-1", "RestartCount": 0,
  "Config": {"Labels": {"com.docker.compose.service": "db"}},
  "State": {"Status": "running", "StartedAt": "2026-12-15T09:00:00Z"}}]
JSON
  ;;
  *) exit 97 ;;
esac
""",
    "apt-get": r"""#!/bin/sh
echo "apt-get $*" >> "$FIXTURES/calls"
echo 'NOTE: simulation'
echo 'Inst libc6 [2.41-1] (2.41-2 Debian:13.8)'
echo 'Inst curl [8.1] (8.2 Debian:13.8)'
echo 'Conf libc6'
""",
}


class Host:
    def __init__(self, tmp_path: Path) -> None:
        self.fixtures = tmp_path / "fixtures"
        (self.fixtures / "units").mkdir(parents=True)
        self.out = tmp_path / "health"
        self.backups = tmp_path / "backups"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in STUBS.items():
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)

        root = tmp_path / "root"
        (root / "proc").mkdir(parents=True)
        (root / "proc" / "uptime").write_text("93784.12 350000.00\n")
        thermal = root / "sys" / "class" / "thermal" / "thermal_zone0"
        thermal.mkdir(parents=True)
        (thermal / "temp").write_text("48250\n")
        (root / "etc").mkdir()
        (root / "etc" / "os-release").write_text(
            'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\n'
        )
        (root / "var" / "lib" / "apt" / "lists").mkdir(parents=True)

        shutil.copy(SMARTCTL_JSON, self.fixtures / "smartctl.json")
        (self.fixtures / "smartctl-status").write_text("64\n")
        (self.fixtures / "throttled").write_text("0x0\n")
        (self.fixtures / "backup-dir-source").write_text("/dev/sda2\n")
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FIXTURES": str(self.fixtures),
            "HEALTH_DIR": str(self.out),
            "BACKUP_DIR": str(self.backups),
            "BACKUP_MOUNT": str(tmp_path / "mnt-backup"),
            "HOST_ROOT": str(root),
        }

    def touch(self, name: str) -> None:
        (self.fixtures / name).touch()

    def unit(self, name: str, text: str) -> None:
        (self.fixtures / "units" / name).write_text(text)

    def run(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [COLLECTOR],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
            check=False,
        )

    def snapshot(self) -> dict:
        return json.loads((self.out / "host.json").read_text())

    def baseline(self) -> dict:
        return json.loads((self.out / "smart-baseline.json").read_text())

    def calls(self) -> list[str]:
        path = self.fixtures / "calls"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def _sections_with_errors(snapshot: dict) -> list[str]:
    return [k for k, v in snapshot.items() if isinstance(v, dict) and "error" in v]


def test_a_full_run_writes_every_section(host):
    result = host.run()

    assert result.returncode == 0, result.stderr
    snap = host.snapshot()
    assert _sections_with_errors(snap) == []
    assert snap["collector_version"] == 1
    assert snap["collected_at"].endswith("Z")
    assert set(snap) >= {
        "smart",
        "power",
        "disks",
        "backups",
        "timers",
        "containers",
        "system",
    }
    assert [f.name for f in host.out.iterdir() if f.name.startswith(".")] == []


def test_smart_keeps_what_the_page_judges(host):
    host.run()
    smart = host.snapshot()["smart"]

    assert smart["device"] == "/dev/sda"
    assert smart["firmware"] == "EXT0BB6Q"
    assert smart["serial"] == "S1DBNSADB86411M"
    # A drive with history sets bit 6 (errors logged) on every read; that is a
    # report, not a failure to read.
    assert smart["exit_status"] == 64
    assert smart["self_test"]["type"] == "Extended offline"
    assert smart["self_test"]["lifetime_hours"] == 41221
    raw = {a["id"]: a["raw"] for a in smart["attributes"]}
    assert raw == {
        5: 32,
        177: 68,
        179: 32,
        183: 32,
        187: 681,
        199: 0,
        241: 24117248130,
    }


def test_the_disk_is_found_from_root_and_read_through_the_bridge(host):
    host.run()

    (smartctl,) = [c for c in host.calls() if c.startswith("smartctl")]
    # -d sat is required: smartctl refuses this USB bridge without it.
    assert smartctl == "smartctl -j -d sat -a /dev/sda"


def test_the_baseline_is_written_once_and_never_again(host):
    host.run()
    first = host.baseline()
    assert first["serial"] == "S1DBNSADB86411M"
    assert first["attributes"]["5"] == 32
    assert first["attributes"]["187"] == 681

    smart = json.loads((host.fixtures / "smartctl.json").read_text())
    for attr in smart["ata_smart_attributes"]["table"]:
        if attr["id"] == 5:
            attr["raw"]["value"] = 40
    (host.fixtures / "smartctl.json").write_text(json.dumps(smart))
    host.run()

    assert host.baseline() == first
    assert {a["id"]: a["raw"] for a in host.snapshot()["smart"]["attributes"]}[5] == 40


def test_an_unreadable_disk_costs_only_its_own_section(host):
    host.touch("smartctl-fails")

    result = host.run()

    assert result.returncode == 0, result.stderr
    snap = host.snapshot()
    assert _sections_with_errors(snap) == ["smart"]
    assert "Unknown USB bridge" in snap["smart"]["error"]
    assert snap["power"]["throttled"] == "0x0"
    # Never "nothing" recorded as what the drive looked like.
    assert not (host.out / "smart-baseline.json").exists()
    assert "smart" in result.stderr


def test_a_dead_docker_daemon_costs_only_containers(host):
    host.touch("docker-fails")

    result = host.run()

    assert result.returncode == 0, result.stderr
    snap = host.snapshot()
    assert _sections_with_errors(snap) == ["containers"]
    assert "Docker daemon" in snap["containers"]["error"]


def test_power_reports_the_raw_mask_and_the_soc_temperature(host):
    (host.fixtures / "throttled").write_text("0x50000\n")
    host.run()

    power = host.snapshot()["power"]
    assert power == {"throttled": "0x50000", "soc_temp_c": 48.25}


def test_an_unmounted_backup_card_is_said_so(host):
    host.run()
    assert host.snapshot()["disks"]["backup"]["mounted"] is False

    host.touch("backup-mounted")
    host.run()
    backup = host.snapshot()["disks"]["backup"]
    assert backup["mounted"] is True
    assert backup["fs"]["source"] == "/dev/mmcblk0p1"
    assert host.snapshot()["disks"]["root"]["target"] == "/"


def test_backups_name_the_newest_complete_run(host):
    for name in ("20261213T034000Z", "20261214T034000Z", ".partial-20261215T034000Z"):
        (host.backups / name).mkdir(parents=True)
    (host.backups / "20261214T034000Z" / "kb.dump").write_bytes(b"x" * 5000)
    (host.backups / "20261214T034000Z" / "work.tgz").write_bytes(b"y")

    host.run()

    backups = host.snapshot()["backups"]
    assert backups["count"] == 2
    assert backups["partials"] == 1
    assert backups["newest"]["name"] == "20261214T034000Z"
    assert backups["newest"]["files"] == ["kb.dump", "work.tgz"]
    assert backups["newest"]["size_bytes"] >= 5000
    assert backups["same_filesystem_as_root"] is True


def test_a_backup_on_another_disk_is_told_apart(host):
    host.backups.mkdir()
    (host.fixtures / "backup-dir-source").write_text("/dev/mmcblk0p1\n")

    host.run()

    backups = host.snapshot()["backups"]
    assert backups["same_filesystem_as_root"] is False
    assert backups["newest"] is None


def test_a_missing_backup_dir_is_not_an_error(host):
    host.run()
    assert host.snapshot()["backups"]["exists"] is False


def test_timers_and_containers_and_system(host):
    host.unit(
        "memory-agent-backup.service",
        "Result=exit-code\nActiveState=failed\nExecMainStatus=1\n",
    )
    host.run()
    snap = host.snapshot()

    units = snap["timers"]["units"]
    assert set(units) == {"fstrim", "memory-agent-backup", "memory-agent-deploy"}
    assert units["memory-agent-backup"]["service"]["Result"] == "exit-code"
    assert units["fstrim"]["timer"]["LastTriggerUSec"] == "@1797300000"
    assert snap["timers"]["smartd"]["LoadState"] == "loaded"

    services = {s["service"]: s for s in snap["containers"]["services"]}
    assert services["app"]["health"] == "healthy"
    assert services["db"]["health"] is None

    system = snap["system"]
    assert system["uptime_seconds"] == 93784.12
    assert system["os"] == "Debian GNU/Linux 13 (trixie)"
    assert system["pending_upgrades"] == 2
    assert system["boot_order"] == "0xf146"
    assert isinstance(system["apt_lists_updated_at"], int)


def test_the_collector_only_reads(host):
    """No self-test started, no fstrim, no `apt update`."""
    host.run()
    calls = host.calls()

    assert calls, "the stubs recorded nothing; the test is not measuring anything"
    for call in calls:
        argv = call.split()
        if argv[0] == "smartctl":
            assert "-t" not in argv
            assert "--test" not in " ".join(argv)
        if argv[0] == "apt-get":
            assert "-s" in argv
            assert "update" not in argv
        if argv[0] == "systemctl":
            assert argv[1] == "show"
        if argv[0] == "docker":
            assert argv[1] in ("ps", "inspect")
    # fstrim is never stubbed, so a call would run the real one: check the
    # source instead. It appears only as a unit name and in comments.
    code = [
        ln
        for ln in COLLECTOR.read_text().splitlines()
        if not ln.lstrip().startswith("#")
    ]
    assert not [ln for ln in code if re.search(r"(^|[;&|(]\s*)fstrim\b", ln.strip())]
    assert not [ln for ln in code if re.search(r"apt(-get)?\s+update", ln)]


# --- the units, install.sh and compose.yml ---------------------------------


def test_the_unit_runs_the_collector_as_root_with_the_shared_settings():
    service = (PI / "memory-agent-host-health.service").read_text()
    assert "User=root" in service
    assert "EnvironmentFile=-/etc/default/memory-agent" in service
    assert "ExecStart=@REPO_DIR@/deploy/pi/host-health.sh" in service

    timer = (PI / "memory-agent-host-health.timer").read_text()
    assert "OnUnitInactiveSec=5min" in timer


def test_install_enables_the_timer_and_makes_the_directory():
    install = (PI / "install.sh").read_text()
    (enable,) = [ln for ln in install.splitlines() if "systemctl enable --now" in ln]
    assert "memory-agent-host-health.timer" in enable
    assert "install -d -o root -m 755 /var/lib/memory-agent/health" in install


def test_compose_mounts_only_the_health_directory_read_only():
    compose = (PI / "compose.yml").read_text()
    binds = [
        ln.strip().removeprefix("- ")
        for ln in compose.splitlines()
        if ln.strip().startswith("- /")
    ]
    assert binds == ["/var/lib/memory-agent/health:/var/lib/memory-agent/health:ro"]
