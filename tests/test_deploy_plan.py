"""scripts/deploy_plan.py: which households a commit deploys to.

The deploy jobs only run on main, or in an operator's private repository, so
nothing on a branch exercises the planner; these tests are the check. A real
throwaway git repository stands in for the checkout and a dict stands in for
what each household's /healthz reports.
"""

from __future__ import annotations

import asyncio
import dataclasses
import http.server
import importlib.util
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest

from app import config as config_module
from app import main as main_module

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "deploy" / "operator-template"
_spec = importlib.util.spec_from_file_location(
    "deploy_plan", ROOT / "scripts" / "deploy_plan.py"
)
assert _spec is not None
assert _spec.loader is not None
dp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dp)


def _household(name: str, **over: object) -> dict[str, object]:
    h: dict[str, object] = {
        "name": name,
        "host": "fly",
        "fly_app": f"app-{name}",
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


def test_this_repository_holds_no_registry():
    # The registry names households, and this repository and its logs are
    # public. It lives in each operator's private repository.
    assert not (ROOT / "deploy" / "households.json").exists()
    with pytest.raises(SystemExit):
        dp.main(["--check"])


def test_main_deploys_only_by_poking_the_operators_repository():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "flyctl" not in workflow
    assert "FLY_API_TOKEN" not in workflow
    job = workflow[workflow.index("  notify-deploy:\n") :]
    for name in ("lint", "types", "test", "container", "deploy-checks"):
        assert name in job[job.index("needs:") : job.index("\n", job.index("needs:"))]
    assert "environment: deploy-notify" in job
    assert "actions/workflows/deploy.yml/dispatches" in job


def test_the_templates_registry_is_valid():
    households = dp.load(TEMPLATE / "households.json")
    assert households
    # An operator starting from the template is not the one the shipped
    # manifest's ids belong to, so its example must pass with nothing claimed.
    dp.check_prefixes(households, ROOT / dp.MANIFEST, set())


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
        (
            [
                _household("one", environment="e"),
                _household("two", environment="e"),
            ],
            "environment",
        ),
        ([_household("one", environment="")], "environment"),
        ([_household("one", infra="eu")], "infra"),
        ([_household("one"), _household("two", fly_app="app-one")], "fly_app"),
        (
            [
                _household("one"),
                _household(
                    "one",
                    fly_app="x",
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
    assert dp.main(["--check", "--registry", str(path)]) == 1
    assert "::error::" in capsys.readouterr().out


def test_an_environment_and_infra_are_optional(tmp_path):
    infra = {"members": ["a@example.com"]}
    path = _write(
        tmp_path,
        [_household("one", environment="e", infra=infra), _household("two")],
    )
    one, two = dp.load(path)
    assert one["infra"] == infra
    assert "environment" not in two


def test_a_secret_suffix_is_a_legal_secret_name_and_unique_per_name():
    assert dp.secret_suffix("first") == "FIRST"
    assert dp.secret_suffix("the-smiths-2") == "THE_SMITHS_2"


# --- the shipped manifest's prefixes ----------------------------------------


def _manifest(tmp_path: Path, *ids: str) -> Path:
    path = tmp_path / "docs" / "shipped-beads.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ['{"_comment": "ignored"}', "not json"]
    lines += [json.dumps({"id": i, "summary": "s", "commit": "c"}) for i in ids]
    path.write_text("\n".join(lines) + "\n")
    return path


def test_a_prefix_the_manifest_closes_ids_under_must_be_claimed(tmp_path):
    manifest = _manifest(tmp_path, "kb-068", "kb-3cl")
    theirs = [_household("one", bead_prefix="kb")]
    with pytest.raises(dp.RegistryError, match="another household"):
        dp.check_prefixes(theirs, manifest, set())
    dp.check_prefixes(theirs, manifest, {"kb"})
    dp.check_prefixes([_household("one", bead_prefix="sm")], manifest, set())


def test_no_manifest_refuses_nothing(tmp_path):
    households = [_household("one", bead_prefix="kb")]
    dp.check_prefixes(households, tmp_path / "absent", set())


def test_this_repositorys_manifest_names_kb():
    # The rule above is only worth having if the real file is read the way
    # the test's file is.
    assert "kb" in dp.manifest_prefixes(ROOT / dp.MANIFEST)


def test_the_planner_refuses_an_unclaimed_manifest_prefix(tmp_path, capsys):
    _manifest(tmp_path, "kb-068")
    registry = _write(tmp_path, [_household("one", bead_prefix="kb")])
    args = ["--check", "--registry", str(registry), "--app-dir", str(tmp_path)]
    assert dp.main(args) == 1
    assert "another household" in capsys.readouterr().out
    assert dp.main([*args, "--own-prefix", "kb"]) == 0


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


def _fetch(running: dict[str, str | None]):
    """A stand-in for /healthz, answering from {url: commit}.

    A url that is absent does not answer; one mapped to None answers without
    saying which commit it runs.
    """

    def fetch(url: str) -> dict[str, object] | None:
        if url not in running:
            return None
        return {"ok": True, "commit": running[url]}

    return fetch


def _url(name: str) -> str:
    return f"https://{name}.example"


def _plan(households, sha, running, main_head=None, event="dispatch", force=()):
    targets, notes = dp.plan(
        households,
        sha,
        main_head or sha,
        fetch=_fetch({_url(name): commit for name, commit in running.items()}),
        event=event,
        force=frozenset(force),
    )
    return [h["name"] for h in targets], notes


def test_a_household_asked_for_by_name_is_deployed_though_up_to_date(repo):
    sha = repo("app/a.py")
    households = [_household("one"), _household("two")]
    running = {"one": sha, "two": sha}
    assert _plan(households, sha, running)[0] == []
    names, notes = _plan(households, sha, running, force=["two"])
    # Only the one named: the other is still left alone.
    assert names == ["two"]
    assert "because it was asked for" in notes[1]
    assert "already deployed" in notes[0]


def test_asking_by_name_does_not_deploy_a_commit_main_has_left_behind(repo):
    old = repo("app/a.py")
    new = repo("app/b.py")
    names, _ = _plan(
        [_household("one")], old, {"one": old}, main_head=new, force=["one"]
    )
    assert names == []


def _registry(tmp_path, *names):
    path = tmp_path / "households.json"
    path.write_text(json.dumps({"households": [_household(n) for n in names]}))
    return path


def test_an_unknown_name_or_a_timer_asking_by_name_is_refused(tmp_path, capsys):
    registry = _registry(tmp_path, "one")
    base = ["--registry", str(registry), "--sha", "a" * 40, "--main-head", "a" * 40]
    assert dp.main([*base, "--force", "onee"]) == 1
    assert "No household named onee" in capsys.readouterr().out
    assert dp.main([*base, "--force", "one", "--event", "schedule"]) == 1
    assert "timer" in capsys.readouterr().out


def test_an_empty_name_asks_for_nothing(tmp_path, capsys, monkeypatch):
    # What a poke and the timer pass: the workflow has no input to give.
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(dp, "plan", lambda *_a, **kw: ([], [repr(kw["force"])]))
    registry = _registry(tmp_path, "one")
    code = dp.main(
        [
            "--registry",
            str(registry),
            "--sha",
            "a" * 40,
            "--main-head",
            "a" * 40,
            "--force",
            "",
            "--event",
            "schedule",
        ]
    )
    assert code == 0
    assert "frozenset()" in capsys.readouterr().out


def test_each_household_is_diffed_against_the_commit_it_runs(repo):
    old = repo("app/a.py")
    mid = repo("app/b.py")
    new = repo("docs/notes.md")
    households = [_household("ahead"), _household("behind")]
    # `ahead` already has mid, so only a docs change separates it from new;
    # `behind` is still on old and has never received app/b.py.
    names, _ = _plan(households, new, {"ahead": mid, "behind": old})
    assert names == ["behind"]


def test_a_household_that_reports_no_commit_is_deployed(repo):
    sha = repo("docs/notes.md")
    names, notes = _plan([_household("fresh")], sha, {"fresh": None})
    assert names == ["fresh"]
    assert "does not report" in notes[0]


def test_an_app_that_does_not_answer_is_deployed_by_a_merge_not_a_timer(repo):
    sha = repo("docs/notes.md")
    names, notes = _plan([_household("down")], sha, {})
    assert names == ["down"]
    assert "did not answer" in notes[0]
    names, notes = _plan([_household("down")], sha, {}, event="schedule")
    assert names == []
    assert "timer" in notes[0]


def test_a_timer_still_deploys_what_a_lost_poke_left_behind(repo):
    base = repo("app/a.py")
    sha = repo("app/b.py")
    names, _ = _plan([_household("one")], sha, {"one": base}, event="schedule")
    assert names == ["one"]


def test_nothing_image_relevant_skips_and_an_image_change_ships(repo):
    base = repo("app/a.py")
    docs = repo("docs/notes.md")
    assert _plan([_household("one")], docs, {"one": base})[0] == []
    app = repo("Dockerfile")
    assert _plan([_household("one")], app, {"one": base})[0] == ["one"]


def test_the_deploy_machinery_is_not_image_relevant(repo):
    # Editing how a deploy is done, or the template an operator starts from,
    # must not restart every household.
    base = repo("app/a.py")
    repo("deploy/bin/deploy_household.sh")
    repo("deploy/terraform/modules/household/main.tf")
    sha = repo("deploy/operator-template/households.json")
    assert _plan([_household("one")], sha, {"one": base})[0] == []


def test_an_already_deployed_commit_is_skipped(repo):
    sha = repo("app/a.py")
    assert _plan([_household("one")], sha, {"one": sha})[0] == []


def test_a_base_missing_from_history_deploys(repo):
    sha = repo("app/a.py")
    names, notes = _plan([_household("one")], sha, {"one": "f" * 40})
    assert names == ["one"]
    assert "not in history" in notes[0]


def test_a_run_main_has_moved_past_deploys_nothing(repo):
    old = repo("app/a.py")
    new = repo("app/b.py")
    names, notes = _plan([_household("one")], old, {}, main_head=new)
    assert names == []
    assert "moved on" in notes[0]


def test_the_checkout_need_not_be_the_working_directory(repo, tmp_path, monkeypatch):
    base = repo("app/a.py")
    sha = repo("app/b.py")
    checkout = Path.cwd()
    monkeypatch.chdir(tmp_path)
    targets, _ = dp.plan(
        [_household("one")],
        sha,
        sha,
        fetch=_fetch({_url("one"): base}),
        git=dp.git_in(checkout),
    )
    assert [h["name"] for h in targets] == ["one"]


def _serve(status: int, body: bytes):
    """A local server answering every GET with `status` and `body`."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002 - the base class's name
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_healthz_is_read_even_when_it_answers_503():
    # An unmounted KB answers 503 with a JSON body, and that body still says
    # which commit is running. Read as unreachable, such an app would be
    # redeployed by every merge and never by the timer. A real server,
    # because the handling is in `_get` and a stand-in for it would skip it.
    server = _serve(503, b'{"commit": "abc"}')
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        assert dp.deployed(url) == (True, "abc")
    finally:
        server.shutdown()
        server.server_close()


def test_an_unknown_key_in_infra_is_refused(tmp_path):
    # Terraform drops a key its object type does not name, so `region` for
    # `fly_region` made the household in the default region without a word.
    infra = {"members": {"a@example.org": "A"}, "region": "lhr"}
    with pytest.raises(dp.RegistryError, match="region"):
        dp.load(_write(tmp_path, [_household("one", infra=infra)]))


def test_the_infra_keys_are_the_ones_the_module_reads():
    variables = ROOT / "deploy" / "terraform" / "modules" / "household" / "variables.tf"
    text = variables.read_text()
    block = text[text.index("infra = object({") :]
    block = block[: block.index("})")]
    declared = re.findall(r"^\s+(\w+)\s+=", block, flags=re.MULTILINE)
    assert sorted(declared) == sorted(dp.INFRA_KEYS)


def test_an_app_that_never_answers_is_unreachable(monkeypatch):
    def refuse(_url, _headers=None):
        raise OSError("connection refused")

    monkeypatch.setattr(dp, "_get", refuse)
    monkeypatch.setattr(dp, "FETCH_PAUSE_SECONDS", 0)
    assert dp.deployed("https://one.example") == (False, "")


def test_the_output_is_a_matrix_the_deploy_job_can_read(repo, tmp_path, monkeypatch):
    sha = repo("app/a.py")
    infra = {"members": ["someone@example.com"]}
    household = _household("one-two", bead_prefix="onet", infra=infra)
    registry = _write(tmp_path, [household])
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(dp, "_fetch", _fetch({}))
    args = ["--sha", sha, "--main-head", sha, "--app-dir", str(Path.cwd())]
    assert dp.main([*args, "--registry", str(registry)]) == 0
    text = out.read_text()
    lines = dict(line.split("=", 1) for line in text.splitlines())
    assert lines["any"] == "true"
    (target,) = json.loads(lines["deploy"])
    assert target["fly_app"] == "app-one-two"
    assert target["secret_suffix"] == "ONE_TWO"  # noqa: S105 - a name, not a secret
    # A job's outputs are printed in its log, and `infra` holds addresses.
    assert "someone@example.com" not in text


def test_a_provisioned_household_is_deployed_to_the_region_of_its_volume(repo):
    # A first deploy creates the machine. Left to fly.toml's region it finds
    # no volume there and makes a second one, away from the database.
    sha = repo("app/a.py")
    named = _household("named", infra={"members": {}, "fly_region": "lhr"})
    default = _household("default", bead_prefix="dflt", infra={"members": {}})
    by_hand = _household("byhand", bead_prefix="hand")
    targets, _ = dp.plan(
        [named, default, by_hand], sha, sha, fetch=_fetch({}), default_region="ams"
    )
    assert {t["name"]: t["fly_region"] for t in targets} == {
        "named": "lhr",
        "default": "ams",
        # Made by hand, so fly.toml's region is its maker's choice.
        "byhand": "",
    }


# --- CI's verdict, for a caller outside CI ----------------------------------


def _checks(**conclusions: str):
    names = {
        "ruff": "ruff",
        "ty": "ty",
        "fast": "pytest (fast)",
        "container": "pytest --container",
        "deploy": "deploy checks",
    }

    def checks(_repo: str, _sha: str) -> dict[str, str]:
        return {names[k]: v for k, v in conclusions.items()}

    return checks


ALL_GREEN = {
    "ruff": "success",
    "ty": "success",
    "fast": "success",
    "deploy": "success",
}


def test_ci_is_green_only_when_all_four_jobs_passed():
    green = _checks(**ALL_GREEN, container="success")
    assert dp.ci_green("o/r", "abc", green)[0] is True
    for missing in (
        _checks(**ALL_GREEN),
        _checks(**ALL_GREEN, container="failure"),
        _checks(**ALL_GREEN, container=""),
    ):
        ok, why = dp.ci_green("o/r", "abc", missing)
        assert ok is False
        assert "pytest --container" in why


def _runs(*runs: tuple[str, str | None]):
    body = {"check_runs": [{"name": n, "conclusion": c} for n, c in runs]}
    return lambda _url, _headers=None: json.dumps(body).encode()


@pytest.mark.parametrize("order", [1, -1])
def test_a_name_passes_only_if_every_run_of_it_passed(monkeypatch, order):
    # A commit that heads a pull request has a push suite and a pull request
    # suite, so every job is there twice, in an order the response does not
    # promise. Keeping one per name kept the older.
    runs = [("ruff", "success"), ("ty", "success"), ("ty", "failure")][::order]
    monkeypatch.setattr(dp, "_get", _runs(*runs))
    assert dp._check_runs("o/r", "abc") == {"ruff": "success", "ty": "failure"}


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("silent", ["cancelled", "skipped"])
def test_a_cancelled_run_of_another_branch_does_not_veto_a_green_one(
    monkeypatch, order, silent
):
    # CI cancels a branch's run when the branch is pushed again. A branch
    # pushed while it points at main's head leaves that run on main's
    # commit, where counted it would say main's own run never passed.
    runs = [("ty", "success"), ("ty", silent)][::order]
    monkeypatch.setattr(dp, "_get", _runs(*runs))
    assert dp._check_runs("o/r", "abc") == {"ty": "success"}


def test_a_cancelled_run_hides_neither_a_failure_nor_a_run_still_going(monkeypatch):
    monkeypatch.setattr(dp, "_get", _runs(("ty", "cancelled"), ("ty", "failure")))
    assert dp._check_runs("o/r", "abc") == {"ty": "failure"}
    monkeypatch.setattr(dp, "_get", _runs(("ty", "cancelled"), ("ty", None)))
    assert dp._check_runs("o/r", "abc") == {"ty": ""}


def test_a_name_with_only_cancelled_runs_did_not_pass(monkeypatch):
    monkeypatch.setattr(dp, "_get", _runs(("ty", "cancelled")))
    assert dp.ci_green("o/r", "abc")[0] is False
    assert dp._check_runs("o/r", "abc") == {"ty": "cancelled"}


def test_a_run_still_going_is_not_a_pass(monkeypatch):
    monkeypatch.setattr(dp, "_get", _runs(("ty", "success"), ("ty", None)))
    assert dp._check_runs("o/r", "abc") == {"ty": ""}


def test_a_response_that_is_not_check_runs_is_an_error(monkeypatch):
    monkeypatch.setattr(dp, "_get", lambda _u, _h=None: b'{"message": "Not Found"}')
    with pytest.raises(OSError, match="Not Found"):
        dp._check_runs("o/r", "abc")


def test_the_required_checks_are_the_workflows_job_names():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    for name in dp.REQUIRED_CHECKS:
        assert f"name: {name}\n" in workflow


def test_ci_that_cannot_be_read_deploys_nothing(repo, tmp_path, monkeypatch):
    sha = repo("app/a.py")
    registry = _write(tmp_path, [_household("one")])

    def unreadable(_repo, _sha):
        raise OSError("rate limited")

    monkeypatch.setattr(dp, "_check_runs", unreadable)
    monkeypatch.setattr(dp, "_fetch", _fetch({}))
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    args = ["--sha", sha, "--main-head", sha, "--app-dir", str(Path.cwd())]
    args += ["--registry", str(registry), "--require-ci", "--repo", "o/r"]
    assert dp.main(args) == 0
    assert "any=false" in out.read_text()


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


def _healthz(monkeypatch, commit: str) -> dict:
    cfg = dataclasses.replace(main_module.config, app_commit=commit)
    monkeypatch.setattr(main_module, "config", cfg)
    return json.loads(bytes(asyncio.run(main_module.healthz()).body))


def test_healthz_reports_the_commit_the_deploy_passed(monkeypatch):
    assert _healthz(monkeypatch, "abc123")["commit"] == "abc123"


def test_healthz_reports_no_commit_rather_than_an_empty_one(monkeypatch):
    # The planner reads a missing commit as "unknown, deploy". An empty
    # string would mean the same, but `null` is what the other fields here
    # use for "not told".
    assert _healthz(monkeypatch, "")["commit"] is None
