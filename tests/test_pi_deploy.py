"""The Raspberry Pi deployment's own moving parts (`deploy/pi/`).

The Pi deploys itself: a timer runs `deploy/pi/deploy.sh`, which decides from
git and from GitHub's public API whether main has something new for it. Every
branch of that decision ends the same way from the outside - the script exits 0
and prints little - so "it correctly did nothing" and "it wrongly did nothing"
are indistinguishable on the machine. That is the failure these tests are for:
a Pi that quietly stopped deploying looks exactly like a Pi with nothing to do.

Nothing here needs Docker, a network or a Pi. `git` is real and runs against
throwaway repos; `docker` and `curl` are stubs that record how they were called
and answer from files the test writes.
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

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None, reason="deploy.sh needs jq, as it does on the Pi"
)


CI_WORKFLOW = ".github/workflows/ci.yml"


# --- the path filter ---------------------------------------------------------


def relevant(host: str, *paths: str) -> bool:
    result = subprocess.run(
        [str(REPO / "scripts" / "image-relevant.sh"), host],
        input="\n".join(paths) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode in (0, 1), result.stderr
    return result.returncode == 0


@pytest.mark.parametrize("host", ["fly", "pi"])
@pytest.mark.parametrize(
    "path",
    [
        "app/main.py",
        "static/app.js",
        "skills/kb-curator/SKILL.md",
        "bootstrap/skills/lint/SKILL.md",
        "scripts/mount-kb.sh",
        "entrypoint.sh",
        "Dockerfile",
        "requirements.txt",
        "docs/shipped-beads.jsonl",
    ],
)
def test_what_the_image_copies_matters_to_both_hosts(host, path):
    assert relevant(host, "README.md", path)


@pytest.mark.parametrize("host", ["fly", "pi"])
def test_docs_and_tests_deploy_nowhere(host):
    assert not relevant(
        host,
        "README.md",
        "CLAUDE.md",
        "docs/decisions/0022-two-hosts.md",
        "tests/test_pi_deploy.py",
        "requirements-dev.txt",
        "deploy/target",
    )


def test_each_host_ignores_the_other_hosts_own_files():
    """A compose change must not restart Fly, nor a fly.toml change the Pi."""
    assert relevant("fly", "fly.toml")
    assert not relevant("pi", "fly.toml")
    assert relevant("pi", "deploy/pi/compose.yml")
    assert not relevant("fly", "deploy/pi/compose.yml")


def test_the_filter_refuses_to_guess_a_host():
    result = subprocess.run(
        [str(REPO / "scripts" / "image-relevant.sh")],
        input="app/main.py\n",
        capture_output=True,
        text=True,
        check=False,
    )
    # Not 1: a caller reads 1 as "nothing relevant" and would skip a deploy.
    assert result.returncode == 2


# --- deploy.sh ---------------------------------------------------------------

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


class Pi:
    """A pretend Pi: a clone, the origin it pulls from, and recording stubs."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        self.upstream = tmp / "upstream"  # where "merges to main" are made
        self.checkout = tmp / "checkout"  # the Pi's own clone
        self.state = tmp / "state"
        self.fixtures = tmp / "fixtures"
        self.calls = tmp / "calls.log"
        bin_dir = tmp / "bin"
        for d in (self.fixtures, bin_dir):
            d.mkdir()

        # curl answers from files, by which URL it was asked for. A missing
        # runs file is a failed request, like GitHub being unreachable.
        (bin_dir / "curl").write_text(
            "#!/bin/sh\n"
            'for a in "$@"; do url="$a"; done\n'
            f'echo "curl $url" >> "{self.calls}"\n'
            'case "$url" in\n'
            f'  *actions/runs*) [ -f "{self.fixtures}/runs.json" ] || exit 22;'
            f' cat "{self.fixtures}/runs.json" ;;\n'
            f'  *healthz*) cat "{self.fixtures}/healthz.json" 2>/dev/null ;;\n'
            "esac\n"
        )
        # docker succeeds unless the test names a subcommand that should fail.
        (bin_dir / "docker").write_text(
            "#!/bin/sh\n"
            f'echo "docker $*" >> "{self.calls}"\n'
            f'fail="$(cat "{self.fixtures}/docker-fails" 2>/dev/null)"\n'
            'case " $* " in *" $fail "*) [ -n "$fail" ] && exit 1 ;; esac\n'
            "exit 0\n"
        )
        for stub in bin_dir.iterdir():
            stub.chmod(0o755)

        self.env = {
            **os.environ,
            **GIT_ENV,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PI_STATE_DIR": str(self.state),
            "PI_GITHUB_REPO": "someone/memory-agent",
            # No real waiting: one look at /healthz, then give up.
            "PI_IDLE_WAIT_SECONDS": "0",
            "PI_IDLE_POLL_SECONDS": "0",
            "PI_VERIFY_ATTEMPTS": "2",
            "PI_VERIFY_INTERVAL_SECONDS": "0",
        }

        self.git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(tmp, "init", "-q", "-b", "main", str(self.upstream))
        self.git(self.upstream, "remote", "add", "origin", str(self.origin))
        for rel in ("deploy/pi/deploy.sh", "scripts/image-relevant.sh"):
            dest = self.upstream / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / rel, dest)
        (self.upstream / "deploy" / "pi" / "compose.yml").write_text("services: {}\n")
        self.push({"deploy/target": "pi\n", "app/main.py": "one\n"})
        self.git(tmp, "clone", "-q", str(self.origin), str(self.checkout))
        self.healthy()

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=self.env if hasattr(self, "env") else {**os.environ, **GIT_ENV},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def push(self, files: dict[str, str]) -> str:
        """Land a commit on main, as a merge would. Returns its sha."""
        for rel, content in files.items():
            path = self.upstream / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git(self.upstream, "add", "-A")
        self.git(self.upstream, "commit", "-q", "-m", "change")
        self.git(self.upstream, "push", "-q", "origin", "main")
        return self.git(self.upstream, "rev-parse", "HEAD")

    def ci(self, *runs: dict[str, object]) -> None:
        """What GitHub says about CI for main's head.

        With no arguments: one finished, successful run of the CI workflow for
        a push to main. Otherwise each dict is a run, overriding those fields.
        """
        base = {
            "path": CI_WORKFLOW,
            "event": "push",
            "head_branch": "main",
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-01-01T00:00:00Z",
        }
        body = {"workflow_runs": [{**base, **run} for run in (runs or ({},))]}
        (self.fixtures / "runs.json").write_text(json.dumps(body))

    def no_ci_runs(self) -> None:
        (self.fixtures / "runs.json").write_text(json.dumps({"workflow_runs": []}))

    def break_github(self) -> None:
        (self.fixtures / "runs.json").unlink(missing_ok=True)

    def healthy(self, **fields: object) -> None:
        body = {"kb_mounted": True, "transcripts": "ready", "busy": False, **fields}
        (self.fixtures / "healthz.json").write_text(json.dumps(body))

    def deploy(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.checkout / "deploy" / "pi" / "deploy.sh"), *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def log(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def docker(self) -> list[str]:
        return [c for c in self.log() if c.startswith("docker compose")]

    def recorded(self, name: str) -> str:
        path = self.state / name
        return path.read_text().strip() if path.exists() else ""

    def forget_calls(self) -> None:
        self.calls.unlink(missing_ok=True)


@pytest.fixture
def pi(tmp_path):
    return Pi(tmp_path)


def test_a_green_commit_is_built_started_and_recorded(pi):
    head = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()

    result = pi.deploy()

    assert result.returncode == 0, result.stderr
    docker = pi.docker()
    assert any(" build app" in c for c in docker), docker
    assert any(" up -d" in c for c in docker), docker
    # Built before it is started: a failed build must leave the old one running.
    assert docker.index(next(c for c in docker if " build app" in c)) < docker.index(
        next(c for c in docker if " up -d" in c)
    )
    assert pi.recorded("deployed") == head
    assert pi.git(pi.checkout, "rev-parse", "HEAD") == head


def test_nothing_happens_while_fly_is_production(pi):
    """deploy/target is the switch, and it is read from main, not from disk."""
    pi.push({"deploy/target": "fly\n", "app/main.py": "two\n"})
    pi.ci()

    result = pi.deploy()

    assert result.returncode == 0
    assert "not production" in result.stderr
    assert pi.log() == []  # no docker, and no API call either
    assert pi.recorded("deployed") == ""


def test_an_already_deployed_head_costs_nothing(pi):
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.forget_calls()

    result = pi.deploy()

    assert result.returncode == 0
    # This is the every-five-minutes case, so: silent, and no GitHub request.
    assert result.stderr == ""
    assert pi.log() == []


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_ci_that_has_not_finished_is_waited_for_not_failed(pi, status):
    pi.ci({"status": status, "conclusion": None})

    result = pi.deploy()

    assert result.returncode == 0
    assert pi.docker() == []
    # Not marked failed: the next run must look again.
    assert pi.recorded("failed") == ""
    assert "not finished" in result.stderr


def test_a_commit_ci_has_not_started_on_is_not_deployed(pi):
    """The first minute after a merge: GitHub has no run for the commit yet."""
    pi.no_ci_runs()

    result = pi.deploy()

    assert result.returncode == 0
    assert pi.docker() == []
    assert pi.recorded("failed") == ""


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_a_commit_that_failed_ci_is_never_deployed(pi, conclusion):
    pi.ci({"conclusion": conclusion})

    result = pi.deploy()

    assert result.returncode == 0
    assert pi.docker() == []
    assert "FAILED" in result.stderr


def test_only_mains_own_ci_run_decides(pi):
    """One commit can carry several runs, and only one of them is the merge's.

    Measured, not imagined: this branch's own head had two runs of every
    check, a push's and a pull request's. The first version of deploy.sh read
    check runs by name and took whichever came first, so a cancelled run for
    some other branch at the same commit read as "CI failed" - and a green one
    could have passed a commit whose run on main had not.
    """
    pi.ci(
        {"event": "pull_request", "head_branch": "feature", "conclusion": "cancelled"},
        {"head_branch": "feature", "conclusion": "failure"},
        {"path": ".github/workflows/other.yml", "conclusion": "failure"},
        {},  # main's push run of ci.yml: green
    )

    assert pi.deploy().returncode == 0

    assert any(" up -d" in c for c in pi.docker())


@pytest.mark.parametrize(
    "elsewhere",
    [
        {"head_branch": "feature"},
        {"event": "pull_request"},
        {"path": ".github/workflows/other.yml"},
    ],
    ids=["another-branch", "another-event", "another-workflow"],
)
def test_a_green_run_elsewhere_does_not_stand_in_for_mains(pi, elsewhere):
    """Each of the three things that make a run "main's" is checked alone.

    The stand-in is the *newer* run on purpose. With equal timestamps main's
    run sorts last by accident, and dropping any one of the three conditions
    from the filter still passed - which is how this was found.
    """
    pi.ci(
        {"status": "in_progress", "conclusion": None},  # main's: still going
        {**elsewhere, "created_at": "2026-01-02T00:00:00Z"},
    )

    assert pi.deploy().returncode == 0

    assert pi.docker() == []


def test_the_newest_of_mains_runs_wins(pi):
    """A second push run of the same commit replaces the first's answer."""
    pi.ci(
        {"created_at": "2026-01-01T00:00:00Z"},
        {"created_at": "2026-01-02T00:00:00Z", "conclusion": "failure"},
    )

    assert pi.deploy().returncode == 0

    assert pi.docker() == []


def test_an_unreachable_github_is_not_read_as_green(pi):
    pi.break_github()

    result = pi.deploy()

    assert result.returncode == 0
    assert pi.docker() == []


def test_a_home_connection_that_is_down_is_not_a_failed_unit(pi):
    """An outage must not bury real failures under one red run per 5 minutes."""
    pi.ci()
    pi.git(pi.checkout, "remote", "set-url", "origin", str(pi.tmp / "gone.git"))

    result = pi.deploy()

    assert result.returncode == 0
    assert "could not fetch" in result.stderr
    assert pi.docker() == []


def test_a_docs_only_merge_does_not_restart_the_agent(pi):
    pi.ci()
    assert pi.deploy().returncode == 0
    deployed = pi.recorded("deployed")
    pi.forget_calls()
    pi.push({"README.md": "words\n"})

    result = pi.deploy()

    assert result.returncode == 0
    assert pi.log() == []  # decided from the local diff, before any API call
    # The base stays the commit that is really running, so the next diff still
    # starts there. Recording the docs commit would be harmless today and wrong
    # the day the relevance list and a merge disagree.
    assert pi.recorded("deployed") == deployed


def test_an_app_change_after_a_docs_change_is_still_seen(pi):
    """The skipped docs commit must not hide the one behind it."""
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.push({"README.md": "words\n"})
    assert pi.deploy().returncode == 0
    pi.forget_calls()
    head = pi.push({"app/main.py": "three\n"})

    assert pi.deploy().returncode == 0

    assert any(" up -d" in c for c in pi.docker())
    assert pi.recorded("deployed") == head


def test_the_path_list_is_read_from_the_commit_being_deployed(pi):
    """A commit that ADDS a path to the list is the one the old list skips."""
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.forget_calls()
    head = pi.push(
        {
            "scripts/image-relevant.sh": "#!/bin/sh\ngrep -qE '^(newdir/)'\n",
            "newdir/thing": "x\n",
        }
    )
    # scripts/ is relevant to the OLD list too, which would hide the point, so
    # follow it with a commit only the new list cares about.
    assert pi.deploy().returncode == 0
    assert pi.recorded("deployed") == head
    pi.forget_calls()
    head = pi.push({"newdir/thing": "y\n"})

    assert pi.deploy().returncode == 0

    assert pi.recorded("deployed") == head


def test_a_broken_path_filter_is_an_error_not_a_quiet_skip(pi):
    """Exit 1 means "nothing relevant". Nothing else is allowed to."""
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.forget_calls()
    pi.push({"scripts/image-relevant.sh": "#!/bin/sh\nexit 2\n", "app/main.py": "x\n"})

    result = pi.deploy()

    assert result.returncode != 0
    assert "image-relevant.sh" in result.stderr
    assert pi.docker() == []


def test_a_compose_change_is_a_reason_to_deploy_on_the_pi(pi):
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.forget_calls()
    pi.push({"deploy/pi/compose.yml": "services: {app: {}}\n"})

    assert pi.deploy().returncode == 0

    assert any(" up -d" in c for c in pi.docker())


def test_a_failed_build_leaves_the_running_container_alone(pi):
    head = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()
    (pi.fixtures / "docker-fails").write_text("build")

    result = pi.deploy()

    assert result.returncode != 0
    assert not any(" up -d" in c for c in pi.docker())
    assert pi.recorded("failed") == head
    assert pi.recorded("deployed") == ""


def test_an_unhealthy_start_is_reported_and_not_retried_every_run(pi):
    head = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()
    pi.healthy(kb_mounted=False)

    first = pi.deploy()

    assert first.returncode != 0
    assert "kb_mounted" in first.stderr
    assert pi.recorded("failed") == head
    assert pi.recorded("deployed") == ""

    pi.forget_calls()
    second = pi.deploy()

    # Otherwise a broken image is rebuilt and restarted twelve times an hour.
    assert second.returncode == 0
    assert pi.docker() == []
    assert "--force" in second.stderr


def test_force_retries_a_commit_that_failed_here(pi):
    head = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()
    pi.healthy(transcripts="unavailable")
    assert pi.deploy().returncode != 0
    pi.healthy()
    pi.forget_calls()

    result = pi.deploy("--force")

    assert result.returncode == 0, result.stderr
    assert pi.recorded("deployed") == head
    assert pi.recorded("failed") == ""


def test_force_does_not_ship_a_commit_that_failed_ci(pi):
    """--force is for "it failed here", never for "its tests did not pass"."""
    pi.ci({"conclusion": "failure"})

    result = pi.deploy("--force")

    assert result.returncode == 0
    assert pi.docker() == []
    assert "FAILED" in result.stderr


def test_a_rollback_is_not_undone_by_the_next_timer_run(pi):
    """The bug a review reproduced: roll back, and five minutes later the
    timer redeploys the commit you rolled back from."""
    good = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()
    assert pi.deploy().returncode == 0
    bad = pi.push({"app/main.py": "bad\n"})
    pi.healthy(kb_mounted=False)
    assert pi.deploy().returncode != 0
    assert pi.recorded("failed") == bad

    pi.healthy()
    assert pi.deploy("--sha", good).returncode == 0
    assert pi.recorded("deployed") == good
    pi.forget_calls()

    for _ in range(3):
        result = pi.deploy()
        assert result.returncode == 0
        assert pi.docker() == [], "the timer redeployed the bad commit"
    assert "holding" in result.stderr
    assert pi.recorded("deployed") == good
    # And the rollback did not forgive the commit it rolled back from.
    assert pi.recorded("failed") == bad


def test_a_rollback_from_a_healthy_commit_holds_too(pi):
    """Rolled back because it was wrong, not because it failed to start."""
    good = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.push({"app/main.py": "healthy but wrong\n"})
    assert pi.deploy().returncode == 0

    assert pi.deploy("--sha", good).returncode == 0
    pi.forget_calls()

    assert pi.deploy().returncode == 0
    assert pi.docker() == []
    assert pi.recorded("deployed") == good


def test_a_new_commit_releases_a_rollback(pi):
    good = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.push({"app/main.py": "bad\n"})
    assert pi.deploy().returncode == 0
    assert pi.deploy("--sha", good).returncode == 0
    fixed = pi.push({"app/main.py": "fixed\n"})

    assert pi.deploy().returncode == 0

    assert pi.recorded("deployed") == fixed
    assert pi.recorded("hold") == ""


def test_force_releases_a_rollback(pi):
    good = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.ci()
    assert pi.deploy().returncode == 0
    head = pi.push({"app/main.py": "two\n"})
    assert pi.deploy().returncode == 0
    assert pi.deploy("--sha", good).returncode == 0

    assert pi.deploy("--force").returncode == 0

    assert pi.recorded("deployed") == head
    assert pi.recorded("hold") == ""


def test_deploying_mains_head_by_name_holds_nothing(pi):
    """First bring-up is `--sha HEAD`, and must not freeze the timer."""
    head = pi.git(pi.upstream, "rev-parse", "HEAD")

    assert pi.deploy("--sha", head).returncode == 0

    assert pi.recorded("hold") == ""


def test_a_new_commit_clears_an_old_failure(pi):
    pi.ci()
    pi.healthy(kb_mounted=False)
    assert pi.deploy().returncode != 0
    pi.healthy()
    head = pi.push({"app/main.py": "fixed\n"})

    assert pi.deploy().returncode == 0

    assert pi.recorded("deployed") == head
    assert pi.recorded("failed") == ""


def test_sha_deploys_a_named_commit_without_asking_anyone(pi):
    """First bring-up and rollback: before the target flips, or back past CI."""
    first = pi.git(pi.upstream, "rev-parse", "HEAD")
    pi.push({"deploy/target": "fly\n", "app/main.py": "two\n"})
    # No CI fixture: a request for check runs would fail, and must not be made.

    result = pi.deploy("--sha", first)

    assert result.returncode == 0, result.stderr
    assert pi.recorded("deployed") == first
    assert pi.git(pi.checkout, "rev-parse", "HEAD") == first
    assert not any("actions/runs" in c for c in pi.log())


def test_a_busy_agent_is_waited_for_and_then_restarted_anyway(pi):
    """A turn past its own timeout is wedged, and a restart is the cure."""
    pi.ci()
    pi.healthy(busy=True)

    result = pi.deploy()

    assert "still busy" in result.stderr
    assert any(" up -d" in c for c in pi.docker())


def test_a_dirty_checkout_is_refused_rather_than_built_over(pi):
    pi.ci()
    assert pi.deploy().returncode == 0
    pi.push({"app/main.py": "upstream\n"})
    (pi.checkout / "app" / "main.py").write_text("edited in place on the pi\n")
    pi.forget_calls()

    result = pi.deploy()

    assert result.returncode != 0
    assert pi.docker() == []


def test_status_reads_without_deploying(pi):
    pi.ci()

    result = pi.deploy("status")

    assert result.returncode == 0
    assert "deployed here" in result.stdout
    assert pi.docker() == []


# --- the lists that have to agree --------------------------------------------


def workflow() -> str:
    return (REPO / CI_WORKFLOW).read_text()


def job(name: str) -> str:
    """One job's block out of ci.yml, by its key."""
    match = re.search(
        rf"^  {name}:\n(.*?)(?=^  \S|\Z)", workflow(), re.MULTILINE | re.DOTALL
    )
    assert match, f"no job `{name}` in ci.yml"
    return match.group(1)


def test_the_pi_reads_the_workflow_that_actually_exists():
    """deploy.sh asks GitHub for runs of one workflow file, by path.

    A path that matches nothing reads as "CI has not finished" forever: the
    Pi would stop deploying and report only patience.
    """
    declared = re.search(r'ci_workflow="([^"]+)"', (PI / "deploy.sh").read_text())
    assert declared, "deploy.sh no longer names the workflow it waits for"
    assert declared.group(1) == CI_WORKFLOW
    assert (REPO / CI_WORKFLOW).exists()


def test_a_green_workflow_run_means_the_arm64_tier_passed():
    """The Pi trusts the run's overall conclusion, so the tier that ran the
    image on the Pi's architecture has to be part of that run - a matrix leg
    of a job, not something `continue-on-error` or a separate workflow."""
    container = job("container")

    assert "runner: ubuntu-24.04-arm" in container
    assert "runs-on: ${{ matrix.runner }}" in container
    assert "continue-on-error" not in workflow()


def test_the_container_checks_keep_the_names_branch_protection_requires():
    """main requires a check named exactly `pytest --container`.

    The job takes its name from the matrix, so both halves are pinned: the
    job-level line that makes the matrix names the check names, and the names.
    Dropping the first renames both checks to `container (...)` and leaves
    every pull request waiting on one that never reports.
    """
    container = job("container")

    assert re.search(r"^    name: \$\{\{ matrix\.name \}\}$", container, re.MULTILINE)
    assert re.findall(r"^          - name: (.+)$", container, re.MULTILINE) == [
        "pytest --container",
        "pytest --container (arm64)",
    ]


# --- the compose file --------------------------------------------------------


def uncommented(path: Path) -> str:
    return "\n".join(
        line.split(" #", 1)[0]
        for line in path.read_text().splitlines()
        if not line.lstrip().startswith("#")
    )


def test_the_pi_stack_can_never_turn_authentication_off():
    """The dev compose file sets DEV_BYPASS_AUTH=1. This one must not, ever."""
    for name in ("compose.yml", "app.env.example", "env.example"):
        assert "DEV_BYPASS_AUTH" not in uncommented(PI / name), name


def test_the_pi_stack_publishes_one_port_and_only_on_loopback():
    compose = uncommented(PI / "compose.yml")

    assert re.findall(r"ports:.*", compose) == ['ports: ["127.0.0.1:8080:8080"]']


def test_the_tunnel_image_is_pinned_by_digest():
    compose = uncommented(PI / "compose.yml")
    image = re.search(r"image: (cloudflare/cloudflared\S+)", compose)

    assert image, "no cloudflared service"
    assert re.fullmatch(
        r"cloudflare/cloudflared:\d[\w.]*@sha256:[0-9a-f]{64}", image.group(1)
    ), image.group(1)


def test_the_tunnel_token_is_not_given_to_the_app():
    """entrypoint.sh warns when the app sees one; keep that warning honest."""
    assert "TUNNEL_TOKEN" not in uncommented(PI / "app.env.example")
    assert "TUNNEL_TOKEN" in uncommented(PI / "env.example")


def test_the_pi_env_files_are_ignored_by_git_and_by_the_build():
    for name in (".env", "app.env"):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", f"deploy/pi/{name}"], cwd=REPO, check=False
        )
        assert ignored.returncode == 0, f"deploy/pi/{name} could be committed"
    for name in ("env.example", "app.env.example"):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", f"deploy/pi/{name}"], cwd=REPO, check=False
        )
        assert ignored.returncode != 0, f"deploy/pi/{name} is a template and must ship"
    assert "\ndeploy/\n" in (REPO / ".dockerignore").read_text()


def test_the_units_are_templates_install_sh_knows_how_to_fill():
    for unit in PI.glob("memory-agent-*.service"):
        text = unit.read_text()
        assert "ExecStart=@REPO_DIR@/deploy/pi/" in text, unit.name
        # The one exception is deliberate: smartctl needs the raw disk, so the
        # host-health collector runs as root (tests/test_pi_host_health.py).
        user = "root" if unit.name == "memory-agent-host-health.service" else "@USER@"
        assert f"User={user}" in text, unit.name
        script = re.search(r"ExecStart=@REPO_DIR@/(\S+)", text)
        assert script
        assert os.access(REPO / script.group(1), os.X_OK), script.group(1)
        assert (PI / unit.name.replace(".service", ".timer")).exists()
