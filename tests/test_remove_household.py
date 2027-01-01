"""deploy/bin/remove_household.sh: the one script that deletes a household.

It cannot be tried against Fly, Neon or Cloudflare from a test, so `flyctl`,
`curl`, `gh` and `terraform` are stubs that answer from files and record what
they were asked. That proves what matters most about a script that deletes:
what it refuses, that it deletes only what carries the household's own names,
and that a failure is said and leaves the state alone. It does not prove the
services accept the calls.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "deploy" / "bin" / "remove_household.sh"

FLYCTL = """#!/bin/sh
echo "flyctl $*" >> "$CALLS"
case "$1 $2" in
  "apps list")
    [ -e "$STATE/fly-list-fails" ] && exit 1
    cat "$STATE/fly-apps.json"
    ;;
  "apps destroy") [ -e "$STATE/fly-destroy-fails" ] && exit 1 ;;
esac
exit 0
"""

# The method follows -X and the URL is the last argument. A GET answers from
# the file for its kind of listing; a file named <kind>-fails makes that
# listing fail and delete-fails makes every DELETE fail. What arrived on
# stdin, the token, is appended to $STATE/curl-stdin.
CURL = """#!/bin/sh
cat >> "$STATE/curl-stdin"
method=GET
while [ $# -gt 1 ]; do
  [ "$1" = "-X" ] && method="$2"
  shift
done
echo "curl $method $1" >> "$CALLS"
if [ "$method" = "DELETE" ]; then
  [ -e "$STATE/delete-fails" ] && exit 22
  exit 0
fi
case "$1" in
  */projects\\?*) kind=neon ;;
  */access/apps\\?*) kind=access-apps ;;
  */access/policies\\?*) kind=policies ;;
  */access/service_tokens\\?*) kind=tokens ;;
  */dns_records\\?*) kind=dns ;;
  *) exit 22 ;;
esac
[ -e "$STATE/$kind-fails" ] && exit 22
cat "$STATE/$kind.json"
"""

GH = """#!/bin/sh
echo "gh $*" >> "$CALLS"
case "$1 $2" in
  "secret list") [ -e "$STATE/gh-fails" ] && exit 1; cat "$STATE/secrets" ;;
esac
exit 0
"""

TERRAFORM = """#!/bin/sh
echo "terraform $*" >> "$CALLS"
case "$2 $3" in
  "state list") cat "$STATE/tf-state" ;;
esac
exit 0
"""


class World:
    """A household called smiths, fully present, beside one called joneses."""

    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in (
            ("flyctl", FLYCTL),
            ("curl", CURL),
            ("gh", GH),
            ("terraform", TERRAFORM),
        ):
            stub = bin_dir / name
            stub.write_text(body)
            stub.chmod(0o755)
        self.put("fly-apps", [{"Name": "app-smiths"}, {"Name": "app-joneses"}])
        self.put(
            "neon",
            {
                "projects": [
                    {"id": "neon-smiths", "name": "memory-agent-smiths"},
                    {"id": "neon-joneses", "name": "memory-agent-joneses"},
                    {"id": "neon-near", "name": "memory-agent-smiths-old"},
                ]
            },
        )
        self.put(
            "access-apps",
            {
                "result": [
                    {"id": "acc-smiths", "name": "memory-agent smiths"},
                    {"id": "acc-joneses", "name": "memory-agent joneses"},
                ]
            },
        )
        self.put(
            "policies",
            {
                "result": [
                    {"id": "pol-smiths", "name": "memory-agent smiths: members"},
                    {"id": "pol-smiths-mcp", "name": "memory-agent smiths: mcp"},
                    {"id": "pol-joneses", "name": "memory-agent joneses: members"},
                ]
            },
        )
        self.put(
            "tokens",
            {"result": [{"id": "tok-smiths", "name": "memory-agent smiths: mcp"}]},
        )
        self.put(
            "dns",
            {
                "result": [
                    {"id": "dns-smiths", "content": "app-smiths.fly.dev"},
                    {"id": "dns-joneses", "content": "app-joneses.fly.dev"},
                ]
            },
        )
        (tmp_path / "secrets").write_text(
            "FLY_API_TOKEN_SMITHS\nFLY_API_TOKEN_JONESES\n"
        )
        (tmp_path / "tf-state").write_text(
            'module.household["smiths"].neon_project.this\n'
            'module.household["joneses"].neon_project.this\n'
        )
        registry = tmp_path / "households.json"
        registry.write_text(
            json.dumps({"households": [{"name": "joneses", "fly_app": "app-joneses"}]})
        )
        operator = tmp_path / "operator.json"
        operator.write_text(
            json.dumps(
                {
                    "cloudflare_zone_id": "zone1",
                    "cloudflare_account_id": "acct1",
                    "fly_org": "personal",
                    "neon_org_id": "org-1",
                }
            )
        )
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "STATE": str(tmp_path),
            "HOUSEHOLD": "smiths",
            "FLY_APP": "app-smiths",
            "CONFIRM": "remove smiths",
            "REGISTRY": str(registry),
            "OPERATOR": str(operator),
            "FLY_API_TOKEN": "fly-org-token",
            "NEON_API_KEY": "neon-key",
            "CLOUDFLARE_API_TOKEN": "cloudflare-token",
            "GH_TOKEN": "gh-token",
            "DEPLOY_REPO": "someone/deploy",
            "TF_DIR": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        }

    def put(self, kind: str, value: object) -> None:
        (self.state / f"{kind}.json").write_text(json.dumps(value))

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    @property
    def calls(self) -> list[str]:
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    @property
    def changes(self) -> list[str]:
        """Every call that deletes or rewrites something."""
        return [
            c
            for c in self.calls
            if "DELETE" in c
            or "destroy" in c
            or "secret delete" in c
            or "state rm" in c
        ]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_everything_the_household_had_is_deleted_and_nothing_else(world: World) -> None:
    result = world.run()

    assert result.returncode == 0, result.stderr
    assert world.changes == [
        "flyctl apps destroy app-smiths --yes",
        "curl DELETE https://console.neon.tech/api/v2/projects/neon-smiths",
        "curl DELETE https://api.cloudflare.com/client/v4/accounts/acct1/access/apps/acc-smiths",
        "curl DELETE https://api.cloudflare.com/client/v4/accounts/acct1/access/policies/pol-smiths",
        "curl DELETE https://api.cloudflare.com/client/v4/accounts/acct1/access/policies/pol-smiths-mcp",
        "curl DELETE https://api.cloudflare.com/client/v4/accounts/acct1/access/service_tokens/tok-smiths",
        "curl DELETE https://api.cloudflare.com/client/v4/zones/zone1/dns_records/dns-smiths",
        "gh secret delete FLY_API_TOKEN_SMITHS --repo someone/deploy",
        f'terraform -chdir={world.state} state rm module.household["smiths"]',
    ]
    assert "smiths is gone." in result.stdout


def test_without_the_confirmation_it_only_says_what_it_found(world: World) -> None:
    result = world.run(CONFIRM="")

    assert result.returncode == 0, result.stderr
    assert world.changes == []
    assert "Would delete Neon project memory-agent-smiths neon-smiths." in result.stdout
    assert "Would delete the Fly app app-smiths" in result.stdout
    assert "Nothing was deleted." in result.stdout


@pytest.mark.parametrize(
    "confirm", ["remove joneses", "smiths", "yes", "remove smiths "]
)
def test_a_confirmation_that_is_not_the_exact_words_deletes_nothing(
    world: World, confirm: str
) -> None:
    result = world.run(CONFIRM=confirm)

    assert result.returncode == 1
    assert world.calls == []
    assert "remove smiths" in result.stderr


@pytest.mark.parametrize(
    "named",
    [
        {"HOUSEHOLD": "joneses", "FLY_APP": "app-other", "CONFIRM": "remove joneses"},
        {"HOUSEHOLD": "smiths", "FLY_APP": "app-joneses"},
    ],
)
def test_a_household_or_an_app_the_registry_still_lists_is_refused(
    world: World, named: dict[str, str]
) -> None:
    result = world.run(**named)

    assert result.returncode == 1
    assert world.calls == []
    assert "still in the registry" in result.stderr


def _with_entry(world: World, entry: object) -> None:
    path = Path(world.env["OPERATOR"])
    path.write_text(json.dumps({**json.loads(path.read_text()), "entry": entry}))


def test_the_entry_address_is_not_a_household_to_remove(world: World) -> None:
    # Its Access application and policy are named as a household called
    # `entry` would be, and everything here is found by name.
    _with_entry(world, {})

    result = world.run(HOUSEHOLD="entry", FLY_APP="app-entry", CONFIRM="remove entry")

    assert result.returncode == 1
    assert world.calls == []
    assert "operator.json" in result.stderr


def test_without_an_entry_address_the_name_is_a_households(world: World) -> None:
    result = world.run(HOUSEHOLD="entry", FLY_APP="app-entry", CONFIRM="remove entry")

    assert "not a household" not in result.stderr


@pytest.mark.parametrize("registry", ["", "[]", '{"households": null}', "not json"])
def test_a_registry_that_cannot_be_read_deletes_nothing(
    world: World, registry: str
) -> None:
    Path(world.env["REGISTRY"]).write_text(registry)

    result = world.run()

    assert result.returncode != 0
    assert world.calls == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HOUSEHOLD", "smiths/../joneses"),
        ("HOUSEHOLD", "Smiths"),
        ("FLY_APP", "app smiths"),
        ("FLY_APP", "app-smiths&x=1"),
    ],
)
def test_a_name_in_the_wrong_shape_is_refused(
    world: World, key: str, value: str
) -> None:
    result = world.run(**{key: value, "CONFIRM": f"remove {value}"})

    assert result.returncode == 1
    assert world.calls == []


def test_what_is_already_gone_is_not_an_error(world: World) -> None:
    """A run that stopped partway is run again."""
    world.put("fly-apps", [{"Name": "app-joneses"}])
    world.put("neon", {"projects": []})
    world.put("tokens", {"result": []})
    (world.state / "secrets").write_text("FLY_API_TOKEN_JONESES\n")
    (world.state / "tf-state").write_text(
        'module.household["joneses"].neon_project.this\n'
    )

    result = world.run()

    assert result.returncode == 0, result.stderr
    assert "No Fly app app-smiths: already gone." in result.stdout
    assert "Not in the Terraform state: already gone." in result.stdout
    assert [c.split("/")[-1] for c in world.changes] == [
        "acc-smiths",
        "pol-smiths",
        "pol-smiths-mcp",
        "dns-smiths",
    ]


@pytest.mark.parametrize(
    ("fault", "kept"),
    [
        ("neon-fails", "neon-smiths"),
        ("policies-fails", "pol-smiths"),
        ("dns-fails", "dns-smiths"),
    ],
)
def test_a_listing_that_fails_is_said_and_the_state_is_kept(
    world: World, fault: str, kept: str
) -> None:
    """Not read as "nothing there": the run is red, and the rest still goes."""
    (world.state / fault).touch()

    result = world.run()

    assert result.returncode == 1
    assert "not looked for" in result.stderr
    assert not any(kept in c for c in world.changes)
    assert not any("state rm" in c for c in world.changes)
    assert "Left smiths in the Terraform state" in result.stdout
    # The steps after the failed one still ran.
    assert any("secret delete" in c for c in world.changes)


@pytest.mark.parametrize(
    "reply",
    ["", "{}", '{"result": null}', '{"result": [], "result_info": {"total_pages": 2}}'],
)
def test_a_listing_in_another_shape_is_not_read_as_empty(
    world: World, reply: str
) -> None:
    (world.state / "access-apps.json").write_text(reply)

    result = world.run()

    assert result.returncode == 1
    assert "Access application (not looked for)" in result.stderr
    assert not any("state rm" in c for c in world.changes)


def test_a_delete_that_fails_is_named_and_the_state_is_kept(world: World) -> None:
    (world.state / "delete-fails").touch()

    result = world.run()

    assert result.returncode == 1
    assert "Neon project memory-agent-smiths neon-smiths" in result.stderr
    assert not any("state rm" in c for c in world.changes)


def test_a_fly_listing_that_fails_does_not_read_as_no_app(world: World) -> None:
    (world.state / "fly-list-fails").touch()

    result = world.run()

    assert result.returncode == 1
    assert not any("destroy" in c for c in world.changes)
    assert "the Fly app app-smiths (not looked for)" in result.stderr


def test_no_token_is_an_argument_or_in_what_is_said(world: World) -> None:
    result = world.run()

    said = result.stdout + result.stderr + (world.state / "summary").read_text()
    for token in ("fly-org-token", "neon-key", "cloudflare-token", "gh-token"):
        assert token not in said
        assert not any(token in c for c in world.calls)
    sent = (world.state / "curl-stdin").read_text()
    assert 'header = "Authorization: Bearer neon-key"' in sent
    assert 'header = "Authorization: Bearer cloudflare-token"' in sent


def test_the_template_ships_a_workflow_that_runs_it_by_hand_only() -> None:
    workflow = (
        REPO / "deploy" / "operator-template" / ".github" / "workflows" / "remove.yml"
    ).read_text()

    assert "app/deploy/bin/remove_household.sh" in workflow
    assert "workflow_dispatch:" in workflow
    assert "schedule:" not in workflow
    assert "push:" not in workflow
