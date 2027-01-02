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


# --- the public sites app ----------------------------------------------------

SITE_APP = "sites-app"
SITE_URL = f"https://{SITE_APP}.fly.dev"


def _operator(tmp_path: Path, site: object = None, **more: object) -> Path:
    path = tmp_path / "operator.json"
    data: dict[str, object] = {"app_repo": "someone/app", **more}
    if site is not None:
        data["public_site"] = site
    path.write_text(json.dumps(data))
    return path


def _site(sha, running, main_head=None, event="dispatch", force=()):
    target, why = dp.plan_site(
        {"fly_app": SITE_APP},
        sha,
        main_head or sha,
        fetch=_fetch(running),
        event=event,
        force=frozenset(force),
    )
    return target, why


def test_an_operator_with_no_public_site_has_none(tmp_path):
    assert dp.load_site(_operator(tmp_path), []) is None


def test_the_site_keys_are_the_ones_the_module_reads():
    variables = ROOT / "deploy" / "terraform" / "modules" / "public_site"
    text = (variables / "variables.tf").read_text()
    block = text[text.index('variable "site"') :]
    block = block[block.index("type = object({") : block.index("  })")]
    declared = re.findall(r"^\s+(\w+)\s+=", block, flags=re.MULTILINE)
    assert sorted(set(declared) - {"type"}) == sorted(dp.SITE_KEYS)


def test_what_the_module_stages_is_what_the_public_app_reads():
    # A name spelt differently at either end is a setting nobody is told of.
    main = ROOT / "deploy" / "terraform" / "modules" / "public_site" / "main.tf"
    block = main.read_text()
    block = block[block.index("settings = merge(") : block.index("resource ")]
    staged = set(re.findall(r"\{ ([A-Z_]+)\s+=", block))
    assert {"PUBLIC_URL", "SERVICE_NAME", "CONTACT_EMAIL"} <= staged
    config = (ROOT / "publicsite" / "config.py").read_text()
    for name in staged:
        assert f'"{name}"' in config, name


def test_the_entry_keys_are_the_ones_the_module_reads():
    variables = ROOT / "deploy" / "terraform" / "modules" / "entry" / "variables.tf"
    text = variables.read_text()
    block = text[text.index('variable "entry"') :]
    block = block[block.index("type = object({") : block.index("  })")]
    declared = re.findall(r"^\s+(\w+)\s+=", block, flags=re.MULTILINE)
    assert sorted(set(declared) - {"type"}) == sorted(dp.ENTRY_KEYS)


def _members(name: str = "one", **infra: object) -> dict[str, object]:
    return _household(name, infra={"members": {"a@example.org": "A"}, **infra})


def test_an_operator_with_no_entry_address_has_none(tmp_path):
    assert dp.load_entry(_operator(tmp_path, zone="example.org"), []) is None


def test_the_entry_address_defaults_to_app_on_the_zone(tmp_path):
    households = dp.load(_write(tmp_path, [_members()]))
    operator = _operator(tmp_path, zone="example.org", entry={})
    assert dp.load_entry(operator, households) == "app.example.org"


def test_the_entry_address_can_be_named(tmp_path):
    households = dp.load(_write(tmp_path, [_members()]))
    operator = _operator(
        tmp_path, zone="example.org", entry={"hostname": "start.example.net"}
    )
    assert dp.load_entry(operator, households) == "start.example.net"


def test_an_unknown_key_in_entry_is_refused(tmp_path):
    households = dp.load(_write(tmp_path, [_members()]))
    operator = _operator(tmp_path, zone="example.org", entry={"host": "x.example.org"})
    with pytest.raises(dp.RegistryError, match="host"):
        dp.load_entry(operator, households)


@pytest.mark.parametrize(
    "hostname",
    ["https://app.example.org", "app.example.org/x", "App.example.org", "app", 3, ""],
)
def test_an_entry_address_that_is_not_a_hostname_is_refused(tmp_path, hostname):
    households = dp.load(_write(tmp_path, [_members()]))
    operator = _operator(tmp_path, zone="example.org", entry={"hostname": hostname})
    with pytest.raises(dp.RegistryError, match="hostname"):
        dp.load_entry(operator, households)


def test_an_entry_address_with_no_zone_to_default_from_is_refused(tmp_path):
    households = dp.load(_write(tmp_path, [_members()]))
    with pytest.raises(dp.RegistryError, match="hostname"):
        dp.load_entry(_operator(tmp_path, entry={}), households)


def test_an_entry_address_that_is_a_households_own_is_refused(tmp_path):
    # A household named `app` signs in at app.<zone>, which is the default
    # entry address; and one may be given any hostname.
    operator = _operator(tmp_path, zone="example.org", entry={})
    for household in (_members("app"), _members(hostname="app.example.org")):
        households = dp.load(_write(tmp_path, [household]))
        with pytest.raises(dp.RegistryError, match="own address"):
            dp.load_entry(operator, households)


def test_an_entry_address_that_differs_only_in_case_is_refused(tmp_path):
    households = dp.load(_write(tmp_path, [_members(hostname="App.Example.org")]))
    operator = _operator(tmp_path, zone="example.org", entry={})
    with pytest.raises(dp.RegistryError, match="own address"):
        dp.load_entry(operator, households)


def test_a_household_named_entry_is_refused_beside_an_entry_address(tmp_path):
    # Both would be "memory-agent entry" at Cloudflare, and a household is
    # taken down by that name. With or without an infra object: the removal
    # script asks only for a name.
    operator = _operator(tmp_path, zone="example.org", entry={})
    for extra in ([], [_household("entry")]), ([_members("entry")], []):
        households = dp.load(_write(tmp_path, [_members(), *extra[0], *extra[1]]))
        with pytest.raises(dp.RegistryError, match="named 'entry'"):
            dp.load_entry(operator, households)
    # Without an entry address the name is anyone's.
    households = dp.load(_write(tmp_path, [_members("entry")]))
    assert dp.load_entry(_operator(tmp_path, zone="example.org"), households) is None


def test_an_entry_address_needs_a_household_with_members(tmp_path):
    households = dp.load(_write(tmp_path, [_household("one")]))
    operator = _operator(tmp_path, zone="example.org", entry={})
    with pytest.raises(dp.RegistryError, match="infra"):
        dp.load_entry(operator, households)


def test_the_check_names_the_entry_address_and_nobody_in_it(tmp_path, capsys):
    registry = _write(tmp_path, [_members()])
    operator = _operator(tmp_path, zone="example.org", entry={})
    args = ["--check", "--registry", str(registry), "--operator", str(operator)]
    assert dp.main([*args, "--app-dir", str(ROOT)]) == 0
    out = capsys.readouterr().out
    assert "entry address: app.example.org" in out
    assert "@" not in out


def test_a_handle_means_the_same_to_the_planner_and_the_public_app():
    from publicsite import config as site_config  # noqa: PLC0415 - one test's

    assert dp.HANDLE.pattern == site_config.HANDLE.pattern
    assert dp.RESERVED_HANDLES == site_config.RESERVED
    # And to the module, which cannot import either.
    variables = ROOT / "deploy" / "terraform" / "modules" / "household" / "variables.tf"
    text = variables.read_text()
    assert f'regex("^{dp.HANDLE.pattern}$"' in text
    listed = re.search(r"!contains\(\s*\[([^\]]+)\]", text)
    assert listed is not None
    assert set(re.findall(r'"(\w+)"', listed.group(1))) == dp.RESERVED_HANDLES


@pytest.mark.parametrize(
    ("site", "complaint"),
    [
        ("memory-agent-sites", "must be an object"),
        ({"fly_app": "sites", "host": "x.example"}, "unknown keys"),
        ({"hostname": "sites.example.org"}, "fly_app"),
        ({"fly_app": "Not An App"}, "fly_app"),
        ({"fly_app": "app-one"}, "household 'one'"),
    ],
)
def test_a_wrong_public_site_is_refused(tmp_path, site, complaint):
    # Terraform drops a key its object type does not name, as it does for
    # a household's infra.
    with pytest.raises(dp.RegistryError, match=complaint):
        dp.load_site(_operator(tmp_path, site), [_household("one")])


def test_no_household_may_take_the_public_sites_name(tmp_path):
    # Its deploy token would be stored where the app's is.
    household = _household("public-site", bead_prefix="pubs")
    with pytest.raises(dp.RegistryError, match="public-site"):
        dp.load_site(_operator(tmp_path, {"fly_app": SITE_APP}), [household])
    # Without a public sites app the name is only a name.
    assert dp.load_site(_operator(tmp_path), [household]) is None


def _tables(name: str, **infra: object) -> dict[str, object]:
    return _household(
        name, bead_prefix=name[:4], infra={"members": {}, "tables": True, **infra}
    )


def test_a_handle_defaults_to_the_name_and_only_exists_with_tables():
    assert dp.handle_of(_tables("smiths")) == "smiths"
    assert dp.handle_of(_tables("smiths", site_handle="number-nine")) == "number-nine"
    assert dp.handle_of(_household("smiths", infra={"members": {}})) is None
    assert dp.handle_of(_household("smiths")) is None


@pytest.mark.parametrize(
    ("households", "complaint"),
    [
        ([_tables("a")], "site handle 'a'"),
        ([_tables("preview")], "site handle 'preview'"),
        ([_tables("privacy")], "site handle 'privacy'"),
        ([_tables("smiths", site_handle="The Smiths")], "site handle"),
        ([_tables("one"), _tables("two", site_handle="one")], "'one''s too"),
    ],
)
def test_a_handle_the_public_app_would_not_serve_is_refused(households, complaint):
    with pytest.raises(dp.RegistryError, match=complaint):
        dp.check_handles(households)


def test_a_name_that_is_no_handle_is_fine_without_tables():
    dp.check_handles([_household("a"), _household("preview", bead_prefix="prev")])


def test_the_check_reads_handles_and_the_public_site(tmp_path, capsys):
    registry = _write(tmp_path, [_tables("one"), _tables("two", site_handle="one")])
    assert dp.main(["--check", "--registry", str(registry)]) == 1
    assert "site handle" in capsys.readouterr().out

    registry = _write(tmp_path, [_tables("one")])
    operator = _operator(tmp_path, {"fly_app": SITE_APP, "region": "lhr"})
    args = ["--check", "--registry", str(registry)]
    assert dp.main([*args, "--operator", str(operator)]) == 1
    assert "region" in capsys.readouterr().out
    # An operator's workflow that does not pass the file is not checked on it.
    assert dp.main(args) == 0


def test_the_public_site_is_deployed_only_when_its_own_files_changed(repo):
    first = repo("publicsite/main.py")
    wiki_only = repo("app/main.py")
    target, why = _site(wiki_only, {SITE_URL: first})
    assert target is None
    assert "nothing relevant changed" in why

    changed = repo("publicsite/pages.py")
    target, why = _site(changed, {SITE_URL: first})
    assert target == {
        "name": "public-site",
        "fly_app": SITE_APP,
        "url": SITE_URL,
        "fly_region": "",
        "secret_suffix": "PUBLIC_SITE",
    }
    assert "relevant changes" in why


def test_the_public_sites_deploy_script_does_not_rebuild_it(repo):
    first = repo("publicsite/main.py")
    sha = repo("deploy/bin/deploy_public_site.sh")
    assert _site(sha, {SITE_URL: first})[0] is None


def test_a_change_to_the_public_site_restarts_no_wiki(repo):
    first = repo("app/main.py")
    sha = repo("publicsite/main.py")
    names, _ = _plan([_household("one")], sha, {"one": first})
    assert names == []


def test_a_public_site_already_on_the_commit_is_skipped_unless_asked_for(repo):
    sha = repo("publicsite/main.py")
    assert _site(sha, {SITE_URL: sha})[0] is None
    target, why = _site(sha, {SITE_URL: sha}, force=("public-site",))
    assert target is not None
    assert "asked for" in why


def test_a_public_site_that_does_not_answer_is_not_deployed_by_a_timer(repo):
    sha = repo("publicsite/main.py")
    assert _site(sha, {})[0] is not None
    assert _site(sha, {}, event="schedule")[0] is None


def test_a_new_public_site_reporting_no_commit_is_deployed(repo):
    sha = repo("publicsite/main.py")
    assert _site(sha, {SITE_URL: None})[0] is not None


def test_a_run_main_has_moved_past_deploys_no_public_site(repo):
    old = repo("publicsite/main.py")
    new = repo("publicsite/pages.py")
    asked = ("public-site",)
    assert _site(old, {SITE_URL: None}, main_head=new, force=asked)[0] is None


def test_its_region_is_its_own_or_the_operators():
    assert dp.site_target({"fly_app": "s"}, "ams")["fly_region"] == "ams"
    site = {"fly_app": "s", "fly_region": "lhr"}
    assert dp.site_target(site, "ams")["fly_region"] == "lhr"


def _outputs(tmp_path, monkeypatch, sha, *extra: str) -> dict[str, str]:
    registry = _write(tmp_path, [_household("one")])
    out = tmp_path / "out"
    out.write_text("")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    args = ["--sha", sha, "--main-head", sha, "--app-dir", str(Path.cwd())]
    assert dp.main([*args, "--registry", str(registry), *extra]) == 0
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


def test_the_site_is_an_output_the_deploy_job_can_read(repo, tmp_path, monkeypatch):
    sha = repo("publicsite/main.py")
    monkeypatch.setattr(dp, "_fetch", _fetch({_url("one"): sha}))
    operator = _operator(tmp_path, {"fly_app": SITE_APP}, fly_region="ams")
    lines = _outputs(
        tmp_path,
        monkeypatch,
        sha,
        "--operator",
        str(operator),
        "--default-region",
        "ams",
    )
    assert lines["any"] == "false"
    assert lines["site_any"] == "true"
    site = json.loads(lines["site"])
    assert site["fly_app"] == SITE_APP
    assert site["fly_region"] == "ams"


def test_with_no_public_site_the_output_is_still_an_object(repo, tmp_path, monkeypatch):
    # The workflow reads a field of it in a job that is then skipped.
    sha = repo("publicsite/main.py")
    monkeypatch.setattr(dp, "_fetch", _fetch({_url("one"): sha}))
    for extra in ((), ("--operator", str(_operator(tmp_path)))):
        lines = _outputs(tmp_path, monkeypatch, sha, *extra)
        assert lines["site_any"] == "false"
        assert json.loads(lines["site"]) == {}


def test_the_public_site_can_be_asked_for_by_name_only_if_there_is_one(
    repo, tmp_path, capsys, monkeypatch
):
    sha = repo("publicsite/main.py")
    monkeypatch.setattr(dp, "_fetch", _fetch({_url("one"): sha, SITE_URL: sha}))
    registry = _write(tmp_path, [_household("one")])
    args = ["--sha", sha, "--main-head", sha, "--app-dir", str(Path.cwd())]
    args += ["--registry", str(registry), "--force", "public-site"]
    assert dp.main(args) == 1
    assert "No household named public-site" in capsys.readouterr().out

    operator = _operator(tmp_path, {"fly_app": SITE_APP})
    lines = _outputs(
        tmp_path,
        monkeypatch,
        sha,
        "--operator",
        str(operator),
        "--force",
        "public-site",
    )
    assert lines["site_any"] == "true"
    assert lines["any"] == "false"


def test_the_template_hands_the_planner_operator_json():
    # Without it the public sites app is neither checked nor deployed.
    for name in ("deploy.yml", "infra.yml"):
        text = (TEMPLATE / ".github" / "workflows" / name).read_text()
        assert "--operator operator.json" in text, name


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
