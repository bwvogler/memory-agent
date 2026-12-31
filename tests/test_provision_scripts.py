"""deploy/bin/fly_household.sh and mount_role.sh: what Terraform runs on Fly.

Neither can be tried against Fly from a test, so `flyctl` and `gh` are stubs
that answer from files and record what they were asked. That proves the part
that matters most about a provisioning script - it adds what is missing and
leaves alone what is there - and not that Fly accepts the commands, whose
flags were checked by hand against the pinned flyctl's own --help.

mount_role.sh is different: its work is SQL, so it runs against a real
Postgres. One is started for the test when `initdb` is installed and the test
is not root (which `initdb` refuses), or `TEST_POSTGRES_URL` names one to use;
otherwise the test is skipped.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

REPO = Path(__file__).resolve().parent.parent
FLY = REPO / "deploy" / "bin" / "fly_household.sh"
MOUNT = REPO / "deploy" / "bin" / "mount_role.sh"
GRANTS = REPO / "scripts" / "kb-mount-role.sql"

# Answers `<noun> list` from $STATE/<noun>.json, so a test decides what
# already exists, and records every call and whatever it was sent on stdin.
# A file named $STATE/<noun>-list-fails makes that listing fail,
# $STATE/import-fails makes staging fail, $STATE/token-refused makes Fly
# refuse to make a deploy token, and $STATE/attenuate-fails makes narrowing
# one fail. A secret that was staged is listed afterwards, as Fly lists it.
# `curl` stands in for Fly's Machines API: it answers from $STATE/app.json,
# fails without one, and keeps what it was sent on stdin in $STATE/curl-config.
FLYCTL = """#!/bin/sh
echo "flyctl $*" >> "$CALLS"
case "$1 $2" in
  "apps list"|"volumes list"|"certs list"|"secrets list")
    [ -e "$STATE/$1-list-fails" ] && exit 1
    if [ -e "$STATE/$1.json" ]; then cat "$STATE/$1.json"; else echo "[]"; fi
    ;;
  "tokens create")
    if [ -e "$STATE/token-refused" ]; then echo "Not authorized" >&2; exit 1; fi
    echo "FlyV1 made-token"
    ;;
  "tokens attenuate")
    cat > "$STATE/caveats"
    [ -e "$STATE/attenuate-fails" ] && exit 1
    echo "FlyV1 narrowed-token"
    ;;
  "secrets import")
    if [ -e "$STATE/import-fails" ]; then cat > /dev/null; exit 1; fi
    cat > "$STATE/staged"
    name=$(head -n 1 "$STATE/staged" | cut -d= -f1)
    printf '[{"Name": "%s"}]' "$name" > "$STATE/secrets.json"
    ;;
esac
exit 0
"""

CURL = """#!/bin/sh
echo "curl $*" >> "$CALLS"
cat > "$STATE/curl-config"
[ -e "$STATE/app.json" ] || exit 22
cat "$STATE/app.json"
"""

GH = """#!/bin/sh
echo "gh $*" >> "$CALLS"
case "$1 $2" in
  "secret list") [ -e "$STATE/gh-fails" ] && exit 1; cat "$STATE/secrets" ;;
  "secret set") cat > "$STATE/secret-$3" ;;
esac
exit 0
"""


class Fly:
    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in (("flyctl", FLYCTL), ("gh", GH), ("curl", CURL)):
            stub = bin_dir / name
            stub.write_text(body)
            stub.chmod(0o755)
        for noun in ("apps", "volumes", "certs"):
            (tmp_path / f"{noun}.json").write_text("[]")
        (tmp_path / "secrets").write_text("")
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "STATE": str(tmp_path),
            "FLY_APP": "app-smiths",
            "FLY_ORG": "personal",
            "FLY_REGION": "iad",
            "FLY_API_TOKEN": "org-token",
            "APP_HOSTNAME": "smiths.example.org",
            "DEPLOY_REPO": "someone/deploy",
            "SECRET_SUFFIX": "SMITHS",
            "APP_SECRETS": "ALLOWED_EMAILS=a@example.org\nKB_DATABASE_URL=postgres://s3cret@db/kb",
        }

    def has(self, noun: str, *rows: dict[str, str]) -> None:
        (self.state / f"{noun}.json").write_text(json.dumps(list(rows)))

    def described(self, **app: object) -> None:
        (self.state / "app.json").write_text(json.dumps(app))

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(FLY)],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def calls(self, prefix: str = "") -> list[str]:
        path = self.state / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        return [c for c in lines if c.startswith(prefix)]


@pytest.fixture
def fly(tmp_path):
    return Fly(tmp_path)


def test_a_new_household_gets_an_app_a_volume_a_certificate_and_a_token(fly):
    result = fly.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert fly.calls("flyctl apps create") == [
        "flyctl apps create app-smiths --org personal"
    ]
    (volume,) = fly.calls("flyctl volumes create")
    assert "memory_agent_work" in volume
    assert "--region iad" in volume
    assert "--size 5" in volume
    assert fly.calls("flyctl certs add") == [
        "flyctl certs add smiths.example.org -a app-smiths"
    ]
    (token,) = fly.calls("flyctl tokens create")
    assert token.startswith("flyctl tokens create deploy -a app-smiths")
    # Stored without a trailing newline, under the name the deploy job reads.
    stored = (fly.state / "secret-FLY_API_TOKEN_SMITHS").read_text()
    assert stored == "FlyV1 made-token"


@pytest.mark.parametrize("noun", ["apps", "volumes", "certs"])
def test_a_listing_that_fails_creates_nothing(fly, noun):
    # Read as "not there", a failed volume listing made a second volume and
    # exited 0; the app and the certificate only failed later by luck.
    fly.has("apps", {"Name": "app-smiths"})
    fly.has("volumes", {"name": "memory_agent_work"})
    fly.has("certs", {"Hostname": "smiths.example.org"})
    (fly.state / f"{noun}-list-fails").touch()
    result = fly.run()
    assert result.returncode != 0
    created = ("apps create", "volumes create", "certs add", "tokens create")
    assert [c for c in fly.calls() if c.split(" ", 1)[1].startswith(created)] == []


@pytest.mark.parametrize("noun", ["apps", "volumes", "certs"])
@pytest.mark.parametrize("listing", ["NAME  STATE\nsomething  ok\n", ""])
def test_a_listing_that_is_not_a_json_list_creates_nothing(fly, noun, listing):
    # A table printed where JSON was asked for, or nothing at all, is not
    # "nothing exists". jq exits 0 for the second, having printed nothing.
    fly.has("apps", {"Name": "app-smiths"})
    fly.has("volumes", {"name": "memory_agent_work"})
    fly.has("certs", {"Hostname": "smiths.example.org"})
    (fly.state / f"{noun}.json").write_text(listing)
    result = fly.run()
    assert result.returncode != 0
    created = ("apps create", "volumes create", "certs add", "tokens create")
    assert [c for c in fly.calls() if c.split(" ", 1)[1].startswith(created)] == []


def test_what_already_exists_is_left_alone(fly):
    fly.has("apps", {"Name": "app-smiths"})
    fly.has("volumes", {"name": "memory_agent_work"})
    fly.has("certs", {"Hostname": "smiths.example.org"})
    (fly.state / "secrets").write_text("OTHER\nFLY_API_TOKEN_SMITHS\n")
    result = fly.run()
    assert result.returncode == 0, result.stdout + result.stderr
    for made in ("apps create", "volumes create", "certs add", "tokens create"):
        assert fly.calls(f"flyctl {made}") == []
    assert fly.calls("gh secret set") == []


def test_another_households_app_and_token_are_not_this_ones(fly):
    fly.has("apps", {"Name": "app-smiths-2"})
    (fly.state / "secrets").write_text("FLY_API_TOKEN_SMITHS_2\n")
    assert fly.run().returncode == 0
    assert len(fly.calls("flyctl apps create")) == 1
    assert len(fly.calls("flyctl tokens create")) == 1


def test_secrets_that_cannot_be_listed_mint_no_second_token(fly):
    (fly.state / "gh-fails").touch()
    result = fly.run()
    assert result.returncode != 0
    assert fly.calls("flyctl tokens create") == []


def test_a_refused_deploy_token_is_narrowed_from_the_organization_token(fly):
    # Measured: an organization token may create the app and may not ask Fly
    # for a deploy token. It can be narrowed locally to the one app.
    (fly.state / "token-refused").touch()
    # Measured too: flyctl's listing carries no numeric id, so it is not read.
    fly.has("apps", {"Name": "app-smiths", "InternalNumericID": 111})
    fly.described(name="app-smiths", internal_numeric_id=555)
    before = int(time.time())
    result = fly.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert (fly.state / "secret-FLY_API_TOKEN_SMITHS").read_text() == (
        "FlyV1 narrowed-token"
    )
    assert "narrowed-token" not in result.stdout + result.stderr
    scope, window = json.loads((fly.state / "caveats").read_text())
    apps, features = scope["body"]["ifs"]
    assert scope["type"] == "IfPresent"
    assert scope["body"]["else"] == "r"
    assert apps == {"type": "Apps", "body": {"apps": {"555": "rwcdC"}}}
    assert set(features["body"]["features"]) == {"wg", "builder"}
    assert window["type"] == "ValidityWindow"
    year = 365 * 24 * 3600
    assert before + year <= window["body"]["not_after"] <= time.time() + year


def test_the_token_reaches_the_machines_api_on_stdin_only(fly):
    (fly.state / "token-refused").touch()
    fly.described(name="app-smiths", internal_numeric_id=555)
    sent = "FlyV1 fm2_org-token"
    result = fly.run(FLY_API_TOKEN=sent)
    assert result.returncode == 0, result.stdout + result.stderr
    (call,) = fly.calls("curl")
    assert call.endswith("https://api.machines.dev/v1/apps/app-smiths")
    assert "org-token" not in call
    assert (fly.state / "curl-config").read_text() == (
        f'header = "Authorization: {sent}"\n'
    )
    assert "org-token" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "app",
    [
        None,
        {"name": "app-smiths"},
        {"name": "app-smiths", "internal_numeric_id": 0},
        {"name": "app-smiths", "internal_numeric_id": "5a"},
        {"name": "app-jones", "internal_numeric_id": 111},
        [{"name": "app-smiths", "internal_numeric_id": 555}],
    ],
)
def test_a_token_is_never_narrowed_without_this_apps_own_id(fly, app):
    # Narrowed to no app, or to another household's, the copy would be the
    # organization token under a household's name.
    (fly.state / "token-refused").touch()
    if app is not None:
        (fly.state / "app.json").write_text(json.dumps(app))
    result = fly.run()
    assert result.returncode != 0
    assert fly.calls("flyctl tokens attenuate") == []
    assert fly.calls("gh secret set") == []
    assert "fly tokens create deploy -a app-smiths" in result.stderr
    assert "FLY_API_TOKEN_SMITHS" in result.stderr
    assert (fly.state / "staged").exists()


def test_a_token_that_cannot_be_narrowed_says_how_to_make_one(fly):
    (fly.state / "token-refused").touch()
    (fly.state / "attenuate-fails").touch()
    fly.described(name="app-smiths", internal_numeric_id=555)
    result = fly.run()
    assert result.returncode != 0
    assert fly.calls("gh secret set") == []
    assert "fly tokens create deploy -a app-smiths" in result.stderr

    (fly.state / "secrets").write_text("FLY_API_TOKEN_SMITHS\n")
    again = fly.run()
    assert again.returncode == 0, again.stdout + again.stderr
    assert len(fly.calls("flyctl tokens create")) == 1


def test_a_run_says_what_it_did_on_the_summary_page(fly):
    # Terraform hides this script's output on a successful apply.
    (fly.state / "token-refused").touch()
    fly.described(name="app-smiths", internal_numeric_id=555)
    summary = fly.state / "summary.md"
    result = fly.run(GITHUB_STEP_SUMMARY=str(summary))
    assert result.returncode == 0, result.stdout + result.stderr
    text = summary.read_text()
    assert "narrowed from the organization token" in text
    assert "FLY_API_TOKEN_SMITHS" in text
    assert "narrowed-token" not in text
    assert "s3cret" not in text


def test_nothing_is_ever_deleted(fly):
    fly.has("apps", {"Name": "app-smiths"})
    fly.run()
    destructive = ("destroy", "delete", "remove", "unset", "revoke")
    assert not [c for c in fly.calls() if any(word in c for word in destructive)]


def test_settings_are_staged_through_stdin_and_never_shown(fly):
    result = fly.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert fly.calls("flyctl secrets") == [
        "flyctl secrets import --stage -a app-smiths"
    ]
    assert (fly.state / "staged").read_text() == fly.env["APP_SECRETS"] + "\n"
    assert "s3cret" not in "\n".join(fly.calls())
    assert "s3cret" not in result.stdout + result.stderr
    assert "made-token" not in result.stdout + result.stderr


def test_a_household_with_no_hostname_or_deploy_repo_gets_neither(fly):
    result = fly.run(APP_HOSTNAME="", DEPLOY_REPO="", APP_SECRETS="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert fly.calls("flyctl certs") == []
    assert fly.calls("gh") == []
    assert fly.calls("flyctl secrets") == []


# --- mount_role.sh, against a real Postgres ----------------------------------


def _psql(url: str, *statements: str) -> subprocess.CompletedProcess[str]:
    args = ["psql", url, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
    for statement in statements:
        args += ["-c", statement]
    return subprocess.run(args, capture_output=True, text=True, check=False)


def _with_database(url: str, name: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{name}"))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """The URL of a Postgres to make throwaway databases in."""
    given = os.environ.get("TEST_POSTGRES_URL")
    if given:
        yield given
        return
    initdb = shutil.which("initdb") or next(
        (str(p) for p in Path("/usr/lib/postgresql").glob("*/bin/initdb")), None
    )
    if not initdb or not shutil.which("psql"):
        pytest.skip("no Postgres server installed, and TEST_POSTGRES_URL is not set")
    if os.geteuid() == 0:
        pytest.skip("initdb will not run as root; set TEST_POSTGRES_URL instead")
    data = tmp_path_factory.mktemp("pg")
    pwfile = data / "pw"
    pwfile.write_text("ownerpw\n")
    cluster = data / "cluster"
    pg_ctl = str(Path(initdb).with_name("pg_ctl"))
    init = [initdb, "-D", str(cluster), "-U", "postgres", "--auth=scram-sha-256"]
    subprocess.run([*init, f"--pwfile={pwfile}"], check=True, capture_output=True)
    options = f"-p 54917 -k {data} -c listen_addresses=127.0.0.1"
    start = [pg_ctl, "-D", str(cluster), "-o", options, "-l", str(data / "log")]
    subprocess.run([*start, "-w", "start"], check=True, capture_output=True)
    try:
        yield "postgresql://postgres:ownerpw@127.0.0.1:54917/postgres?sslmode=disable"
    finally:
        stop = [pg_ctl, "-D", str(cluster), "-m", "immediate", "stop"]
        subprocess.run(stop, check=False, capture_output=True)


class Mount:
    PASSWORD = "pw with %40 & /"  # noqa: S105 - every character a URL must escape

    def __init__(self, server: str, tmp_path: Path) -> None:
        name = f"t{uuid.uuid4().hex[:12]}"
        made = _psql(server, f"CREATE DATABASE {name}")
        assert made.returncode == 0, made.stderr
        self.server = server
        self.url = _with_database(server, name)
        self.state = tmp_path
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "flyctl"
        stub.write_text(FLYCTL)
        stub.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "STATE": str(tmp_path),
            "KB_OWNER_URL": self.url,
            "MOUNT_ROLE_PASSWORD": self.PASSWORD,
            "GRANTS_SQL": str(GRANTS),
            "FLY_APP": "app-smiths",
            "PGCONNECT_TIMEOUT": "5",
        }

    def start_the_app(self) -> None:
        """What TigerFS creates at its first mount, and a table beside it."""
        made = _psql(
            self.url,
            "CREATE SCHEMA tigerfs",
            "CREATE TABLE tigerfs.memory (id int, body text)",
            "CREATE VIEW public.memory AS SELECT * FROM tigerfs.memory",
            "CREATE TABLE public.kb_chunks (id int)",
        )
        assert made.returncode == 0, made.stderr

    def described(self, **app: object) -> None:
        (self.state / "app.json").write_text(json.dumps(app))

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(MOUNT)],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def staged(self) -> str:
        path = self.state / "staged"
        return path.read_text().strip() if path.exists() else ""


@pytest.fixture
def mount(server, tmp_path):
    m = Mount(server, tmp_path)
    yield m
    # A role is per server and cannot be dropped while it holds grants, so
    # the database goes first.
    _psql(server, f"DROP DATABASE {urlsplit(m.url).path.lstrip('/')} WITH (FORCE)")
    _psql(server, "DROP ROLE IF EXISTS kb_mount")


def test_the_role_cannot_be_made_before_the_app_has_started(mount):
    result = mount.run()
    assert result.returncode == 1
    assert "let it start once" in result.stdout
    made = _psql(mount.url, "SELECT 1 FROM pg_roles WHERE rolname = 'kb_mount'")
    assert made.stdout == ""
    assert mount.staged() == ""


def test_a_database_that_does_not_answer_is_not_called_an_unstarted_app(mount):
    result = mount.run(KB_OWNER_URL="postgresql://postgres:x@127.0.0.1:1/kb")
    assert result.returncode != 0
    assert "let it start once" not in result.stdout


def test_the_staged_url_logs_in_as_a_role_that_sees_only_the_wiki(mount):
    mount.start_the_app()
    result = mount.run()
    assert result.returncode == 0, result.stdout + result.stderr
    name, _, url = mount.staged().partition("=")
    assert name == "KB_MOUNT_DATABASE_URL"
    seen = _psql(url, "SELECT current_user", "SELECT count(*) FROM public.memory")
    assert seen.stdout.split() == ["kb_mount", "0"]
    assert "permission denied" in _psql(url, "SELECT * FROM public.kb_chunks").stderr
    assert "must be owner" in _psql(url, "DROP TABLE tigerfs.memory").stderr
    # The owner's password is not the role's, and neither was printed.
    assert "ownerpw" not in url
    assert Mount.PASSWORD not in result.stdout + result.stderr
    assert "ownerpw" not in result.stdout + result.stderr


def test_a_second_run_changes_no_password_and_stages_nothing(mount):
    mount.start_the_app()
    assert mount.run().returncode == 0
    _, _, url = mount.staged().partition("=")
    (mount.state / "staged").unlink()
    result = mount.run(MOUNT_ROLE_PASSWORD="a-different-one")  # noqa: S106
    assert result.returncode == 0, result.stdout + result.stderr
    assert mount.staged() == ""
    # The app that is running still holds the first URL, and it still works.
    assert _psql(url, "SELECT current_user").stdout.strip() == "kb_mount"


def test_a_role_that_inherited_something_is_refused(mount):
    mount.start_the_app()
    made = _psql(
        mount.url,
        "CREATE ROLE kb_mount LOGIN PASSWORD 'x' IN ROLE pg_read_all_data",
    )
    assert made.returncode == 0, made.stderr
    result = mount.run()
    assert result.returncode == 1
    assert "pg_read_all_data" in result.stdout


def test_a_connection_parameter_it_does_not_pass_on_is_refused(mount):
    mount.start_the_app()
    # With a connection already in the environment, a refusal that did not
    # stop the script went on to make the role there and exit 0.
    url = urlsplit(mount.url)
    ambient = {
        "PGHOST": url.hostname or "",
        "PGPORT": str(url.port),
        "PGUSER": url.username or "",
        "PGPASSWORD": url.password or "",
        "PGDATABASE": url.path.lstrip("/"),
        "PGSSLMODE": "disable",
    }
    result = mount.run(KB_OWNER_URL=mount.url + "&target_session_attrs=any", **ambient)
    assert result.returncode != 0
    assert "target_session_attrs" in result.stderr
    made = _psql(mount.url, "SELECT 1 FROM pg_roles WHERE rolname = 'kb_mount'")
    assert made.stdout == ""
    assert mount.staged() == ""


def test_a_run_that_made_the_role_and_staged_nothing_is_finished_by_the_next(mount):
    # The password is made fresh for each run and kept nowhere. Deciding by
    # "did this run create the role", the retry found the role, staged
    # nothing and exited 0, and the mount stayed the owner's for good.
    mount.start_the_app()
    (mount.state / "import-fails").touch()
    assert mount.run().returncode != 0
    assert mount.staged() == ""
    (mount.state / "import-fails").unlink()
    result = mount.run(MOUNT_ROLE_PASSWORD="the-retry's-own")  # noqa: S106
    assert result.returncode == 0, result.stdout + result.stderr
    name, _, url = mount.staged().partition("=")
    assert name == "KB_MOUNT_DATABASE_URL"
    assert _psql(url, "SELECT current_user").stdout.strip() == "kb_mount"
    assert "the-retry's-own" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "listing", ["NAME  DIGEST\nKB_MOUNT_DATABASE_URL  abc\n", "{}", "null", ""]
)
def test_a_secrets_listing_that_cannot_be_read_changes_no_password(mount, listing):
    # Read as "the app holds nothing", it changed the password of a role
    # the running app was mounted with, and exited 0.
    mount.start_the_app()
    assert mount.run().returncode == 0
    _, _, url = mount.staged().partition("=")
    (mount.state / "staged").unlink()
    (mount.state / "secrets.json").write_text(listing)
    result = mount.run(MOUNT_ROLE_PASSWORD="a-different-one")  # noqa: S106
    assert result.returncode != 0
    assert mount.staged() == ""
    assert _psql(url, "SELECT current_user").stdout.strip() == "kb_mount"


def test_secrets_that_cannot_be_listed_touch_no_role(mount):
    # "Does the app hold the connection string" decides whether a password
    # may change, so not knowing is a stop, not a no.
    mount.start_the_app()
    assert mount.run().returncode == 0
    _, _, url = mount.staged().partition("=")
    (mount.state / "staged").unlink()
    (mount.state / "secrets-list-fails").touch()
    result = mount.run(MOUNT_ROLE_PASSWORD="a-different-one")  # noqa: S106
    assert result.returncode != 0
    assert mount.staged() == ""
    assert _psql(url, "SELECT current_user").stdout.strip() == "kb_mount"
