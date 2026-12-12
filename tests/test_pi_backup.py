"""`deploy/pi/backup.sh`, with docker and curl stubbed.

On the Pi this script is the only copy of the wiki's history that is not the
SSD itself, and its failure mode is the quiet one: a run that publishes a
directory looking like every other night's, minus the part that mattered.
Retention then deletes the good ones on schedule. So what is pinned here is
mostly what the script must *refuse* to call a backup.

Nothing here runs Docker. The stub answers the three things the script asks of
it - which services are configured, a pg_dump, a tar of /work - and each answer
can be made to fail.
"""

from __future__ import annotations

import os
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKUP = REPO / "deploy" / "pi" / "backup.sh"

DOCKER_STUB = r"""#!/bin/sh
fx="$FIXTURES"
case "$*" in
  *"config --services"*)
    [ -f "$fx/config-fails" ] && exit 1
    cat "$fx/services"; exit 0 ;;
  *"pg_dump"*)
    for last; do :; done
    [ -f "$fx/pg_dump-fails-$last" ] && exit 1
    printf 'dump of %s\n' "$last"; exit 0 ;;
  *" tar "*)
    cat "$fx/work.tgz"
    exit "$(cat "$fx/tar-status")" ;;
esac
echo "unexpected docker call: $*" >&2
exit 97
"""


class Pi:
    def __init__(self, tmp_path: Path) -> None:
        self.fixtures = tmp_path / "fixtures"
        self.fixtures.mkdir()
        self.out = tmp_path / "backups"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER_STUB)
        (bin_dir / "curl").write_text("#!/bin/sh\necho '{\"busy\": false}'\n")
        for stub in bin_dir.iterdir():
            stub.chmod(0o755)

        work = tmp_path / "work"
        work.mkdir()
        (work / "ledger").write_text("beads\n")
        with tarfile.open(self.fixtures / "work.tgz", "w:gz") as tar:
            tar.add(work, arcname=".")

        self.services("app", "db", "cloudflared")
        self.tar_status(0)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FIXTURES": str(self.fixtures),
            "BACKUP_DIR": str(self.out),
        }

    def services(self, *names: str) -> None:
        (self.fixtures / "services").write_text("".join(f"{n}\n" for n in names))

    def tar_status(self, status: int) -> None:
        (self.fixtures / "tar-status").write_text(f"{status}\n")

    def fail(self, what: str) -> None:
        (self.fixtures / what).touch()

    def run(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BACKUP],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
            check=False,
        )

    def runs(self) -> list[Path]:
        """Published backups: directories without the in-progress prefix."""
        if not self.out.exists():
            return []
        return sorted(d for d in self.out.iterdir() if not d.name.startswith("."))

    def leftovers(self) -> list[Path]:
        if not self.out.exists():
            return []
        return [d for d in self.out.iterdir() if d.name.startswith(".")]


@pytest.fixture
def pi(tmp_path):
    return Pi(tmp_path)


def test_a_full_run_holds_both_databases_and_the_volume(pi):
    result = pi.run()

    assert result.returncode == 0, result.stderr
    (run,) = pi.runs()
    assert sorted(f.name for f in run.iterdir()) == [
        "kb.dump",
        "sessions.dump",
        "work.tgz",
    ]
    assert (run / "kb.dump").read_text() == "dump of kb\n"
    assert pi.leftovers() == []


def test_a_hosted_database_is_skipped_and_said_so(pi):
    """No localdb profile is the one legitimate reason for no dumps."""
    pi.services("app", "cloudflared")

    result = pi.run()

    assert result.returncode == 0, result.stderr
    (run,) = pi.runs()
    assert [f.name for f in run.iterdir()] == ["work.tgz"]
    assert "hosted" in result.stderr


@pytest.mark.parametrize("database", ["kb", "sessions"])
def test_a_configured_database_that_cannot_be_dumped_fails_the_run(pi, database):
    """The defect this file exists for.

    The script used to ask what was *running*, so a database that was down or
    restarting read as "Postgres is hosted" and a volume-only directory was
    published as a complete backup.
    """
    pi.fail(f"pg_dump-fails-{database}")

    result = pi.run()

    assert result.returncode != 0
    assert pi.runs() == [], "a run without its database was published as complete"
    assert pi.leftovers() == []
    assert database in result.stderr


def test_an_unreadable_configuration_is_not_read_as_hosted(pi):
    pi.fail("config-fails")

    result = pi.run()

    assert result.returncode != 0
    assert pi.runs() == []


def test_files_changing_under_tar_keep_the_run_and_warn(pi):
    """tar's exit 1 means "a file changed as we read it", not "failed".

    It happens whenever a turn starts mid-backup, and discarding the run for it
    also discarded two good database dumps.
    """
    pi.tar_status(1)

    result = pi.run()

    assert result.returncode == 0, result.stderr
    (run,) = pi.runs()
    assert (run / "kb.dump").exists()
    assert "WARNING" in result.stderr


def test_changed_files_with_a_damaged_archive_still_fail(pi):
    pi.tar_status(1)
    (pi.fixtures / "work.tgz").write_bytes(b"not gzip at all")

    result = pi.run()

    assert result.returncode != 0
    assert pi.runs() == []


def test_a_real_tar_failure_fails_the_run(pi):
    pi.tar_status(2)

    result = pi.run()

    assert result.returncode != 0
    assert pi.runs() == []
    assert pi.leftovers() == []


def test_the_units_read_settings_from_a_file_install_does_not_overwrite():
    """BACKUP_DIR needs somewhere that survives re-running install.sh.

    The unit files are rewritten from their templates on every install, so the
    first runbook's "edit the installed unit" lasted until the next one.
    """
    pi_dir = REPO / "deploy" / "pi"
    for unit in ("memory-agent-backup.service", "memory-agent-deploy.service"):
        assert (
            "EnvironmentFile=-/etc/default/memory-agent" in (pi_dir / unit).read_text()
        )

    install = (pi_dir / "install.sh").read_text()
    assert 'if [[ ! -e "$defaults" ]]; then' in install
