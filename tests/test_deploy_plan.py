"""scripts/deploy_plan.py: which households a push to main deploys to.

The `plan deploy` job only runs on main, so nothing on a branch exercises it;
these tests are the check. A real throwaway git repository stands in for the
checkout and a dict stands in for GitHub's deployment history.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from app import config as config_module

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "deploy_plan", ROOT / "scripts" / "deploy_plan.py"
)
assert _spec is not None
assert _spec.loader is not None
dp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dp)


def _household(name: str, **over: str) -> dict[str, str]:
    h = {
        "name": name,
        "host": "fly",
        "fly_app": f"app-{name}",
        "environment": f"env-{name}",
        "url": f"https://{name}.example",
        "bead_prefix": name[:4],
    }
    h.update(over)
    return h


def _write(tmp_path: Path, households: list) -> Path:
    path = tmp_path / "households.json"
    path.write_text(json.dumps({"households": households}))
    return path


# --- the registry ----------------------------------------------------------


def test_the_committed_registry_is_valid():
    households = dp.load()
    assert households
    assert any(h["environment"] == "production" for h in households)


def test_the_prefix_rule_is_the_apps_rule():
    assert dp.PREFIX.pattern == config_module.BEADS_PREFIX_PATTERN.pattern
    assert dp.REPO_PREFIX == config_module.REPO_BEADS_PREFIX


@pytest.mark.parametrize(
    ("households", "complaint"),
    [
        ([], "non-empty"),
        ([_household("one", host="pi")], "host"),
        ([_household("one", bead_prefix="img")], "bead_prefix"),
        ([_household("one", bead_prefix="KB")], "bead_prefix"),
        ([_household("one", url="http://one.example")], "https"),
        ([{**_household("one"), "token": "x"}], "unknown fields"),
        ([{k: v for k, v in _household("one").items() if k != "fly_app"}], "missing"),
        ([_household("one"), _household("two", bead_prefix="one")], "bead_prefix"),
        ([_household("one"), _household("two", environment="env-one")], "environment"),
        ([_household("one"), _household("two", fly_app="app-one")], "fly_app"),
        (
            [
                _household("one"),
                _household(
                    "one",
                    fly_app="x",
                    environment="y",
                    url="https://y",
                    bead_prefix="y1",
                ),
            ],
            "name",
        ),
    ],
)
def test_a_wrong_registry_is_refused_whole(tmp_path, households, complaint):
    with pytest.raises(dp.RegistryError, match=complaint):
        dp.load(_write(tmp_path, households))


def test_check_mode_fails_on_a_bad_registry(tmp_path, capsys):
    path = _write(tmp_path, [_household("one", host="pi")])
    args = ["--repo", "o/r", "--sha", "a", "--main-head", "a", "--check"]
    assert dp.main([*args, "--registry", str(path)]) == 1
    assert "::error::" in capsys.readouterr().out


# --- the plan --------------------------------------------------------------


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repository with a helper that commits one file and returns its sha."""
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    git("config", "commit.gpgsign", "false")

    def commit(path: str) -> str:
        f = root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f.read_text() + "x" if f.exists() else "x")
        git("add", "-A")
        git("commit", "-q", "-m", path)
        return git("rev-parse", "HEAD")

    monkeypatch.chdir(root)
    return commit


def _gh(deployed: dict[str, str]):
    """A stand-in for `gh api`, answering from {environment: sha}."""
    ids = {env: str(i) for i, env in enumerate(deployed)}

    def gh(path: str, *_jq: str) -> str:
        if "deployments?environment=" in path:
            env = path.split("environment=", 1)[1].split("&", 1)[0]
            return ids.get(env, "")
        dep = path.split("/deployments/", 1)[1].split("/", 1)[0]
        if "/statuses" in path:
            return "success"
        return next(sha for env, sha in deployed.items() if ids[env] == dep)

    return gh


def _plan(households, sha, deployed, main_head=None):
    targets, notes = dp.plan(households, "o/r", sha, main_head or sha, gh=_gh(deployed))
    return [h["name"] for h in targets], notes


def test_each_household_is_diffed_against_its_own_last_deploy(repo):
    old = repo("app/a.py")
    mid = repo("app/b.py")
    new = repo("docs/notes.md")
    households = [_household("ahead"), _household("behind")]
    # `ahead` already has mid, so only a docs change separates it from new;
    # `behind` is still on old and has never received app/b.py.
    names, _ = _plan(households, new, {"env-ahead": mid, "env-behind": old})
    assert names == ["behind"]


def test_a_household_with_no_deploy_on_record_is_deployed(repo):
    sha = repo("docs/notes.md")
    names, notes = _plan([_household("fresh")], sha, {})
    assert names == ["fresh"]
    assert "no successful deployment" in notes[0]


def test_nothing_image_relevant_skips_and_an_image_change_ships(repo):
    base = repo("app/a.py")
    docs = repo("docs/notes.md")
    assert _plan([_household("one")], docs, {"env-one": base})[0] == []
    app = repo("Dockerfile")
    assert _plan([_household("one")], app, {"env-one": base})[0] == ["one"]


def test_the_registry_alone_is_not_image_relevant(repo):
    base = repo("app/a.py")
    sha = repo("deploy/households.json")
    assert _plan([_household("one")], sha, {"env-one": base})[0] == []


def test_an_already_deployed_commit_is_skipped(repo):
    sha = repo("app/a.py")
    assert _plan([_household("one")], sha, {"env-one": sha})[0] == []


def test_a_base_missing_from_history_deploys(repo):
    sha = repo("app/a.py")
    names, notes = _plan([_household("one")], sha, {"env-one": "f" * 40})
    assert names == ["one"]
    assert "not in history" in notes[0]


def test_a_run_main_has_moved_past_deploys_nothing(repo):
    old = repo("app/a.py")
    new = repo("app/b.py")
    names, notes = _plan([_household("one")], old, {}, main_head=new)
    assert names == []
    assert "moved on" in notes[0]


def test_the_output_is_a_matrix_the_deploy_job_can_read(repo, tmp_path, monkeypatch):
    sha = repo("app/a.py")
    registry = _write(tmp_path, [_household("one")])
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(dp, "_gh", _gh({}))
    args = ["--repo", "o/r", "--sha", sha, "--main-head", sha]
    assert dp.main([*args, "--registry", str(registry)]) == 0
    lines = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert lines["any"] == "true"
    assert [h["fly_app"] for h in json.loads(lines["deploy"])] == ["app-one"]


# --- the app's side of the same rule ----------------------------------------


def _prefix_problems(prefix: str) -> list[str]:
    cfg = config_module.Config(
        anthropic_api_key="k", kb_database_url="postgres://x", beads_prefix=prefix
    )
    return [p for p in cfg.validate() if "BEADS_PREFIX" in p]


def test_the_default_prefix_is_kb_and_valid():
    cfg = config_module.Config(anthropic_api_key="k", kb_database_url="postgres://x")
    assert cfg.beads_prefix == "kb"
    assert _prefix_problems("kb") == []


@pytest.mark.parametrize("prefix", ["img", "K", "kb-2", "9kb", "abcdefghijk"])
def test_a_prefix_the_registry_would_refuse_is_reported(prefix):
    assert _prefix_problems(prefix)
