"""deploy/bin/deploy_public_site.sh: the steps that deploy the public sites app.

Run against stand-ins, as tests/test_deploy_household.py runs the household's:
`flyctl`, `curl`, `git` and `gh` are stubs on PATH that record what they were
asked and answer from files. Nothing touches the network.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "deploy" / "bin" / "deploy_public_site.sh"

SHA = "a" * 40
OTHER = "b" * 40

GOOGLE = {"GOOGLE_CLIENT_ID": "an-id", "GOOGLE_CLIENT_SECRET": "s3cret"}

FLYCTL = """#!/bin/sh
echo "flyctl $*" >> "$CALLS"
if [ "$1" = secrets ]; then
  [ -e "$FAIL_STAGE" ] && exit 1
  cat >> "$STAGED"
  exit 0
fi
[ -e "$FAIL_DEPLOY" ] && exit 1
touch "$DEPLOYED"
exit 0
"""

# Answers from one file before the deploy and another after it.
CURL = """#!/bin/sh
echo "curl" >> "$CALLS"
if [ -e "$DEPLOYED" ]; then cat "$AFTER"; else cat "$BEFORE"; fi
"""

GH = """#!/bin/sh
echo "gh $*" >> "$CALLS"
[ -e "$CONFIG_HEAD" ] || exit 1
cat "$CONFIG_HEAD"
"""

GIT = """#!/bin/sh
echo "git $*" >> "$CALLS"
cat "$HEADS"
"""


def _healthy(**over: object) -> dict[str, object]:
    body: dict[str, object] = {
        "ok": True,
        "configured": True,
        "commit": SHA,
        "households": 1,
        "api_version": 1,
        "api": {"ready": 1, "mismatched": 0, "unreachable": 0},
    }
    body.update(over)
    return body


class Stage:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.calls = tmp_path / "calls.log"
        self.before = tmp_path / "before.json"
        self.after = tmp_path / "after.json"
        self.heads = tmp_path / "heads"
        self.config_head = tmp_path / "config-head"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stubs = (("flyctl", FLYCTL), ("curl", CURL), ("git", GIT), ("gh", GH))
        for name, body in stubs:
            stub = bin_dir / name
            stub.write_text(body)
            stub.chmod(0o755)
        self.env: dict[str, str] = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "DEPLOYED": str(tmp_path / "deployed"),
            "FAIL_DEPLOY": str(tmp_path / "fail-deploy"),
            "FAIL_STAGE": str(tmp_path / "fail-stage"),
            "STAGED": str(tmp_path / "staged"),
            "BEFORE": str(self.before),
            "AFTER": str(self.after),
            "HEADS": str(self.heads),
            "CONFIG_HEAD": str(self.config_head),
            "FLY_APP": "sites-app",
            "APP_URL": "https://sites-app.fly.dev",
            "APP_COMMIT": SHA,
            "FLY_API_TOKEN": "token",
            "HEAD_REF": "main",
            "VERIFY_INTERVAL": "0",
            "VERIFY_TRIES": "2",
        }
        for unset in ("FLY_REGION", "CONFIG_REPO", "TOKEN_HINT", *GOOGLE):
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

    def called(self, prefix: str) -> list[str]:
        lines = self.calls.read_text().splitlines() if self.calls.exists() else []
        return [c for c in lines if c.startswith(prefix)]


@pytest.fixture
def stage(tmp_path):
    return Stage(tmp_path)


def test_it_builds_from_its_own_directory_and_says_which_commit(stage):
    result = stage.run()
    assert result.returncode == 0, result.stdout + result.stderr
    (deploy,) = stage.called("flyctl deploy")
    # `publicsite` is the build context, so the image holds nothing else.
    assert deploy == (
        f"flyctl deploy publicsite --remote-only -a sites-app --env APP_COMMIT={SHA}"
    )


def test_a_region_is_passed_only_when_there_is_one(stage):
    assert stage.run(FLY_REGION="lhr").returncode == 0
    (deploy,) = stage.called("flyctl deploy")
    assert deploy.endswith("--primary-region lhr")


def test_a_branch_that_has_moved_deploys_nothing(stage):
    stage.heads.write_text(f"{OTHER}\trefs/heads/main\n")
    result = stage.run()
    assert result.returncode == 1
    assert stage.called("flyctl") == []
    assert "roll sites-app back" in result.stdout


def test_a_pinned_commit_has_no_branch_to_check(stage):
    stage.heads.write_text(f"{OTHER}\trefs/heads/main\n")
    result = stage.run(HEAD_REF="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert stage.called("git") == []


def test_an_operator_config_that_has_moved_deploys_nothing(stage):
    stage.config_head.write_text(OTHER)
    config = {"CONFIG_REPO": "someone/deploy", "CONFIG_REF": "main"}
    result = stage.run(CONFIG_SHA=SHA, **config)
    assert result.returncode == 1
    assert stage.called("flyctl") == []

    stage.config_head.write_text(SHA)
    assert stage.run(CONFIG_SHA=SHA, **config).returncode == 0


def test_no_token_says_where_it_was_expected(stage):
    hint = "the repository secret FLY_API_TOKEN_PUBLIC_SITE"
    result = stage.run(FLY_API_TOKEN="", TOKEN_HINT=hint)
    assert result.returncode == 1
    assert hint in result.stdout
    assert stage.called("flyctl") == []


def test_a_deploy_that_fails_is_a_failure(stage):
    (stage.dir / "fail-deploy").touch()
    assert stage.run().returncode != 0


def test_an_app_still_reporting_the_old_commit_is_a_failure(stage):
    stage.after.write_text(json.dumps(_healthy(commit=OTHER)))
    result = stage.run()
    assert result.returncode == 1
    assert "reports commit" in result.stdout


def test_an_app_nobody_can_sign_in_to_is_a_failure_that_says_where_to_look(stage):
    # A new app, before a person has given it the Google client.
    stage.after.write_text(json.dumps(_healthy(configured=False)))
    result = stage.run()
    assert result.returncode == 1
    assert "not configured" in result.stdout
    assert "fly logs -a sites-app" in result.stdout


def test_a_household_a_deploy_behind_is_a_warning_not_a_failure(stage):
    # The wiki app creates the database functions, so the two programs can
    # be a deploy apart.
    api = {"ready": 0, "mismatched": 1, "unreachable": 0}
    stage.after.write_text(json.dumps(_healthy(api=api)))
    result = stage.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::" in result.stdout


def test_an_app_that_never_answers_is_a_failure(stage):
    stage.after.write_text("upstream connect error")
    result = stage.run()
    assert result.returncode == 1
    assert "never answered ok" in result.stdout


def test_the_google_client_is_staged_through_stdin_before_the_deploy(stage):
    result = stage.run(**GOOGLE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (stage.dir / "staged").read_text() == (
        "GOOGLE_CLIENT_ID=an-id\nGOOGLE_CLIENT_SECRET=s3cret\n"
    )
    staged, again, deploy = stage.called("flyctl")
    assert staged == again == "flyctl secrets import --stage -a sites-app"
    assert deploy.startswith("flyctl deploy")
    # Never an argument, and never echoed.
    assert "s3cret" not in stage.calls.read_text()
    assert "s3cret" not in result.stdout + result.stderr


def test_a_client_that_is_not_set_here_stages_nothing(stage):
    # An operator may have set it on Fly by hand, and a deploy must not
    # replace that with an empty value.
    assert stage.run(GOOGLE_CLIENT_ID="", GOOGLE_CLIENT_SECRET="").returncode == 0
    assert stage.called("flyctl secrets") == []


def test_a_client_that_cannot_be_staged_stops_the_deploy(stage):
    (stage.dir / "fail-stage").touch()
    result = stage.run(**GOOGLE)
    assert result.returncode == 1
    assert stage.called("flyctl deploy") == []
    assert "s3cret" not in result.stdout + result.stderr


def test_the_template_hands_the_script_the_client():
    template = REPO / "deploy" / "operator-template" / ".github" / "workflows"
    workflow = (template / "deploy.yml").read_text()
    for name in GOOGLE:
        assert f"{name}: ${{{{ secrets.{name} }}}}" in workflow
