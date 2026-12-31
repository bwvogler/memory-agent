"""deploy/bin/deploy_household.sh: the steps that deploy one household.

They used to be steps in ci.yml, where nothing but a merge to main ran them.
As a script they run here, against stand-ins: `flyctl`, `curl` and `git` are
stubs on PATH that record what they were asked and answer from files. Nothing
touches the network.

The stubs record *order* as well as arguments, because most of what this
script protects is ordering: no deploy after the branch has moved, no deploy
without a secret that was meant to go with it.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "deploy" / "bin" / "deploy_household.sh"

SHA = "a" * 40
OTHER = "b" * 40

FLYCTL = """#!/bin/sh
echo "flyctl $*" >> "$CALLS"
case "$1" in
  secrets)
    cat > "$STAGED"
    [ -e "$FAIL_STAGE" ] && exit 1
    ;;
  deploy)
    [ -e "$FAIL_DEPLOY" ] && exit 1
    touch "$DEPLOYED"
    ;;
esac
exit 0
"""

# Answers from one file before the deploy and another after it, so a test can
# say what the new image reports without the old one having said it first.
CURL = """#!/bin/sh
echo "curl" >> "$CALLS"
if [ -e "$DEPLOYED" ]; then cat "$AFTER"; else cat "$BEFORE"; fi
"""

# `gh api .../commits/<ref>` answers the head of the operator's repository,
# from a file, or fails when the file is absent.
GH = """#!/bin/sh
echo "gh $*" >> "$CALLS"
[ -e "$CONFIG_HEAD" ] || exit 1
cat "$CONFIG_HEAD"
"""

# `git ls-remote` answers the first line of a file and then drops it, so the
# branch can be made to move between the script's two looks at it.
GIT = """#!/bin/sh
echo "git $*" >> "$CALLS"
head -n 1 "$HEADS"
if [ "$(wc -l < "$HEADS")" -gt 1 ]; then
  tail -n +2 "$HEADS" > "$HEADS.next" && mv "$HEADS.next" "$HEADS"
fi
"""


def _healthy(**over: object) -> dict[str, object]:
    body: dict[str, object] = {
        "kb_mounted": True,
        "transcripts": "ready",
        "busy": False,
        "commit": SHA,
        "beads_prefix": "sm",
        "ledger_prefixes": ["sm"],
        "search": {"state": "lexical"},
    }
    body.update(over)
    return body


class Stage:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.calls = tmp_path / "calls.log"
        self.staged = tmp_path / "staged"
        self.before = tmp_path / "before.json"
        self.after = tmp_path / "after.json"
        self.heads = tmp_path / "heads"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self.config_head = tmp_path / "config-head"
        stubs = (("flyctl", FLYCTL), ("curl", CURL), ("git", GIT), ("gh", GH))
        for name, body in stubs:
            stub = bin_dir / name
            stub.write_text(body)
            stub.chmod(0o755)
        self.env: dict[str, str] = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "STAGED": str(self.staged),
            "DEPLOYED": str(tmp_path / "deployed"),
            "FAIL_STAGE": str(tmp_path / "fail-stage"),
            "FAIL_DEPLOY": str(tmp_path / "fail-deploy"),
            "BEFORE": str(self.before),
            "AFTER": str(self.after),
            "HEADS": str(self.heads),
            "CONFIG_HEAD": str(self.config_head),
            "FLY_APP": "app-smiths",
            "APP_URL": "https://smiths.example",
            "BEADS_PREFIX": "sm",
            "APP_COMMIT": SHA,
            "FLY_API_TOKEN": "token",
            "HEAD_REF": "main",
            "IDLE_INTERVAL": "0",
            "VERIFY_INTERVAL": "0",
            "VERIFY_TRIES": "2",
        }
        for unset in ("TYPESAFE_API_KEY", "FLY_REGION", "CONFIG_REPO"):
            self.env.pop(unset, None)
        self.before.write_text(json.dumps(_healthy(commit=OTHER)))
        self.after.write_text(json.dumps(_healthy()))
        self.heads.write_text(f"{SHA}\trefs/heads/main\n")

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
            cwd=self.dir,
        )

    def called(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def deploys(self) -> list[str]:
        return [c for c in self.called() if c.startswith("flyctl deploy")]


@pytest.fixture
def stage(tmp_path):
    return Stage(tmp_path)


def test_a_deploy_names_the_app_the_prefix_and_the_commit(stage):
    result = stage.run()
    assert result.returncode == 0, result.stdout + result.stderr
    (deploy,) = stage.deploys()
    assert "-a app-smiths" in deploy
    assert "--env BEADS_PREFIX=sm" in deploy
    assert f"--env APP_COMMIT={SHA}" in deploy


def test_a_commit_the_branch_has_moved_past_is_not_deployed(stage):
    stage.heads.write_text(f"{OTHER}\trefs/heads/main\n")
    result = stage.run()
    assert result.returncode == 1
    assert "roll app-smiths back" in result.stdout
    assert not any(c.startswith("flyctl") for c in stage.called())


def test_a_branch_that_moves_during_the_wait_is_not_deployed(stage):
    stage.heads.write_text(f"{SHA}\trefs/heads/main\n{OTHER}\trefs/heads/main\n")
    result = stage.run()
    assert result.returncode == 1
    assert stage.deploys() == []


def test_a_branch_that_cannot_be_read_is_not_deployed(stage):
    stage.heads.write_text("")
    result = stage.run()
    assert result.returncode == 1
    assert "unreadable" in result.stdout
    assert stage.deploys() == []


def test_a_pinned_commit_has_no_branch_to_check(stage):
    stage.heads.write_text(f"{OTHER}\trefs/heads/main\n")
    result = stage.run(HEAD_REF="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(c.startswith("git") for c in stage.called())
    assert len(stage.deploys()) == 1


CONFIG = {"CONFIG_REPO": "someone/deploy", "CONFIG_REF": "main", "CONFIG_SHA": "c" * 40}


def test_a_pin_that_has_moved_since_the_run_was_planned_is_not_deployed(stage):
    # The commit a pin names cannot move; the pin can. A re-run of an old
    # run in the operator's repository still carries the old one.
    stage.config_head.write_text("d" * 40 + "\n")
    result = stage.run(HEAD_REF="", **CONFIG)
    assert result.returncode == 1
    assert "someone/deploy" in result.stdout
    assert not any(c.startswith("flyctl") for c in stage.called())


def test_a_config_repository_that_cannot_be_read_is_not_deployed(stage):
    result = stage.run(HEAD_REF="", **CONFIG)
    assert result.returncode == 1
    assert "unreadable" in result.stdout
    assert stage.deploys() == []


def test_a_run_planned_from_the_current_config_deploys(stage):
    stage.config_head.write_text("c" * 40 + "\n")
    result = stage.run(HEAD_REF="", **CONFIG)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(stage.deploys()) == 1
    assert "gh api repos/someone/deploy/commits/main --jq .sha" in stage.called()


def test_the_operator_template_switches_the_moved_pin_check_on():
    # The check runs only when CONFIG_REPO is set, since this repository's
    # own deploy job has no such repository. So half of it is these lines of
    # the template, where dropping one loses it with every other test green.
    template = REPO / "deploy" / "operator-template" / ".github" / "workflows"
    workflow = (template / "deploy.yml").read_text()
    for line in (
        "CONFIG_REPO: ${{ github.repository }}",
        "CONFIG_REF: ${{ github.ref_name }}",
        "CONFIG_SHA: ${{ github.sha }}",
        "GH_TOKEN: ${{ github.token }}",
        "run: deploy/bin/deploy_household.sh",
    ):
        assert line in workflow


def test_no_token_fails_before_anything_is_asked_of_fly(stage):
    # The hint is the name of a secret, and the empty token is the test.
    result = stage.run(FLY_API_TOKEN="", TOKEN_HINT="FLY_API_TOKEN_SMITHS")  # noqa: S106
    assert result.returncode == 1
    assert "FLY_API_TOKEN_SMITHS" in result.stdout
    assert "fly tokens create deploy -a app-smiths" in result.stdout
    assert not any(c.startswith("flyctl") for c in stage.called())


def test_an_optional_secret_is_staged_through_stdin_before_the_deploy(stage):
    result = stage.run(TYPESAFE_API_KEY="s3cret")
    assert result.returncode == 0, result.stdout + result.stderr
    assert stage.staged.read_text() == "TYPESAFE_API_KEY=s3cret\n"
    flyctl = [c for c in stage.called() if c.startswith("flyctl")]
    assert flyctl[0] == "flyctl secrets import --stage -a app-smiths"
    assert flyctl[1].startswith("flyctl deploy")
    # Never an argument, and never echoed.
    assert "s3cret" not in "\n".join(stage.called())
    assert "s3cret" not in result.stdout + result.stderr


def test_a_region_is_passed_to_the_deploy_only_when_given(stage):
    assert stage.run().returncode == 0
    assert "--primary-region" not in stage.deploys()[0]
    assert stage.run(FLY_REGION="lhr").returncode == 0
    assert stage.deploys()[-1].endswith("--primary-region lhr")


def test_an_unset_optional_secret_stages_nothing(stage):
    assert stage.run().returncode == 0
    assert not any("secrets" in c for c in stage.called())


def test_a_secret_that_cannot_be_staged_stops_the_deploy(stage):
    Path(stage.env["FAIL_STAGE"]).touch()
    result = stage.run(TYPESAFE_API_KEY="s3cret")
    assert result.returncode == 1
    assert stage.deploys() == []
    assert "s3cret" not in result.stdout + result.stderr


def test_a_failed_deploy_fails(stage):
    Path(stage.env["FAIL_DEPLOY"]).touch()
    assert stage.run().returncode == 1


def test_a_busy_app_is_waited_for_and_then_deployed_anyway(stage):
    stage.before.write_text(json.dumps(_healthy(busy=True)))
    result = stage.run(IDLE_LIMIT="0")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "deploying anyway" in result.stdout
    assert len(stage.deploys()) == 1


def test_an_app_that_does_not_answer_is_deployed_not_waited_for(stage):
    stage.before.write_text("")
    result = stage.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(stage.deploys()) == 1


@pytest.mark.parametrize(
    ("after", "complaint"),
    [
        (_healthy(commit=OTHER), "reports commit"),
        (_healthy(commit=None), "reports commit 'none'"),
        (_healthy(beads_prefix="kb"), "reports bead prefix 'kb'"),
        (_healthy(ledger_prefixes=["sm", "kb"]), "ledgers use"),
        (_healthy(kb_mounted=False), "never reported"),
        (_healthy(transcripts="unavailable"), "never reported"),
    ],
)
def test_a_deploy_that_did_not_come_up_right_fails(stage, after, complaint):
    stage.after.write_text(json.dumps(after))
    result = stage.run()
    assert result.returncode == 1
    assert complaint in result.stdout


def test_unread_ledger_prefixes_warn_and_pass(stage):
    stage.after.write_text(json.dumps(_healthy(ledger_prefixes=None)))
    result = stage.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::" in result.stdout


def test_an_empty_ledger_passes(stage):
    stage.after.write_text(json.dumps(_healthy(ledger_prefixes=[])))
    assert stage.run().returncode == 0
