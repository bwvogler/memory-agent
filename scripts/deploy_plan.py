#!/usr/bin/env python3
"""Decide which households a push to main deploys to.

Reads deploy/households.json, the registry of deployments (one per
household, docs/decisions/0023), and for each one asks the question the
`plan deploy` job always asked of the single app: has anything that goes into
the image changed since the last commit *that household's* GitHub
environment successfully deployed? Writes the households to deploy as a JSON
list for the `fly deploy` job's matrix.

The base is per environment, and that is the point of this file. Diffing
against one shared base would let household A's deploy move it past a commit
household B never received.

The public sites app (publicsite/, docs/decisions/0032) is a second thing to
deploy and is planned here too, by the same rule against its own
environment's history. It is not a household and is not in that registry: it
has its own one-entry file, deploy/public-site.json, and an empty `fly_app`
there means it has not been set up, so nothing is deployed and nothing fails.

Stdlib only, because it runs on a bare CI runner. `gh` is called as a
subprocess so the tests can replace it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

REGISTRY = Path(__file__).resolve().parent.parent / "deploy" / "households.json"

# The same rule as app/config.py's BEADS_PREFIX_PATTERN and REPO_BEADS_PREFIX;
# a test asserts the two agree. Duplicated rather than imported so this script
# needs nothing but the standard library.
PREFIX = re.compile(r"[a-z][a-z0-9]{1,9}")
REPO_PREFIX = "img"
NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")
HOSTS = frozenset({"fly"})
FIELDS = ("name", "host", "fly_app", "environment", "url", "bead_prefix")

# What the Dockerfile COPYs or `fly deploy` reads.
IMAGE_RELEVANT = re.compile(
    r"^(app/|static/|skills/|bootstrap/|scripts/|entrypoint\.sh$|Dockerfile$"
    r"|fly\.toml$|requirements\.txt$|docs/shipped-beads\.jsonl$)"
)


SITE_REGISTRY = REGISTRY.parent / "public-site.json"
SITE_FIELDS = ("fly_app", "environment", "url")
# What publicsite/Dockerfile COPYs, plus the file that says where it goes.
SITE_RELEVANT = re.compile(r"^(publicsite/|deploy/public-site\.json$)")


class RegistryError(ValueError):
    pass


def load(path: Path = REGISTRY) -> list[dict[str, str]]:
    """The registry's households, refused whole if any entry is wrong."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise RegistryError(f"{path}: {e}") from e
    households = data.get("households") if isinstance(data, dict) else None
    if not isinstance(households, list) or not households:
        raise RegistryError(f"{path}: needs a non-empty 'households' list")
    seen: dict[str, set[str]] = {f: set() for f in FIELDS if f != "host"}
    for i, h in enumerate(households):
        where = f"{path}: household {i}"
        if not isinstance(h, dict):
            raise RegistryError(f"{where} is not an object")
        missing = [f for f in FIELDS if not isinstance(h.get(f), str) or not h[f]]
        if missing:
            raise RegistryError(f"{where} is missing {missing}")
        extra = sorted(set(h) - set(FIELDS))
        if extra:
            raise RegistryError(f"{where} has unknown fields {extra}")
        if not NAME.fullmatch(h["name"]):
            raise RegistryError(f"{where}: name {h['name']!r} is not a short slug")
        if h["host"] not in HOSTS:
            raise RegistryError(
                f"{where}: host {h['host']!r} is not one this pipeline deploys "
                f"({sorted(HOSTS)}); nothing would ever deploy it"
            )
        if not PREFIX.fullmatch(h["bead_prefix"]) or h["bead_prefix"] == REPO_PREFIX:
            raise RegistryError(
                f"{where}: bead_prefix {h['bead_prefix']!r} must be 2-10 "
                f"lowercase letters or digits and not {REPO_PREFIX!r}"
            )
        if not h["url"].startswith("https://"):
            raise RegistryError(f"{where}: url must be https")
        for f, values in seen.items():
            if h[f] in values:
                raise RegistryError(f"{where}: {f} {h[f]!r} is used twice")
            values.add(h[f])
    return households


def load_site(
    path: Path = SITE_REGISTRY, households: list[dict[str, str]] | None = None
) -> dict[str, str] | None:
    """Where the public sites app deploys, or None when it is not set up.

    Refused if it would share a Fly app or a GitHub environment with a
    household: a shared environment would hide one's undeployed changes
    behind the other's deployment history.
    """
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as e:
        raise RegistryError(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise RegistryError(f"{path}: must be an object")
    extra = sorted(set(data) - set(SITE_FIELDS))
    if extra:
        raise RegistryError(f"{path}: unknown fields {extra}")
    if any(not isinstance(data.get(f, ""), str) for f in SITE_FIELDS):
        raise RegistryError(f"{path}: every field is a string")
    if not data.get("fly_app"):
        return None
    missing = [f for f in SITE_FIELDS if not data.get(f)]
    if missing:
        raise RegistryError(f"{path}: fly_app is set but {missing} is not")
    if not data["url"].startswith("https://"):
        raise RegistryError(f"{path}: url must be https")
    for h in households or []:
        for f in ("fly_app", "environment"):
            if h[f] == data[f]:
                raise RegistryError(
                    f"{path}: {f} {data[f]!r} belongs to household {h['name']!r}"
                )
    return {f: data[f] for f in SITE_FIELDS}


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def last_deployed(
    repo: str, environment: str, gh: Callable[..., str] | None = None
) -> str:
    """The commit of the newest successful deployment to `environment`, or ''."""
    gh = gh or _gh
    ids = gh(
        f"repos/{repo}/deployments?environment={environment}&per_page=30",
        "--jq",
        ".[].id",
    ).split()
    for dep in ids:
        state = gh(
            f"repos/{repo}/deployments/{dep}/statuses?per_page=1",
            "--jq",
            '.[0].state // ""',
        )
        if state == "success":
            return gh(f"repos/{repo}/deployments/{dep}", "--jq", ".sha")
    return ""


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def decide(
    household: dict[str, str],
    sha: str,
    base: str,
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
    relevant: re.Pattern[str] = IMAGE_RELEVANT,
) -> tuple[bool, str]:
    """Whether to deploy `sha` to this household, and why."""
    name = household["name"]
    if not base:
        return True, f"{name}: no successful deployment on record; deploying."
    if git("cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
        return (
            True,
            f"{name}: last deployed commit {base} is not in history; deploying.",
        )
    if base == sha:
        return False, f"{name}: {sha} is already deployed."
    diff = git("diff", "--name-only", base, sha)
    if diff.returncode != 0:
        return True, f"{name}: could not diff {base}..{sha}; deploying."
    changed = [line for line in diff.stdout.splitlines() if line]
    if any(relevant.match(path) for path in changed):
        return True, f"{name}: image-relevant changes since {base}; deploying."
    return False, f"{name}: nothing image-relevant changed since {base}; skipping."


def plan(
    households: list[dict[str, str]],
    repo: str,
    sha: str,
    main_head: str,
    gh: Callable[..., str] | None = None,
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
) -> tuple[list[dict[str, str]], list[str]]:
    """The households to deploy to, and one line of reasoning per household."""
    if main_head != sha:
        # Covered by the newer run's diff, which is against each household's
        # last deploy too. The deploy job repeats this check, because a
        # partial re-run reuses this job's old output.
        return [], [
            f"main has moved on to {main_head}; that run deploys this commit too."
        ]
    targets: list[dict[str, str]] = []
    notes: list[str] = []
    for h in households:
        ship, why = decide(h, sha, last_deployed(repo, h["environment"], gh), git)
        notes.append(why)
        if ship:
            targets.append(h)
    return targets, notes


def plan_site(
    site: dict[str, str] | None,
    repo: str,
    sha: str,
    main_head: str,
    gh: Callable[..., str] | None = None,
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
) -> tuple[dict[str, str] | None, str]:
    """The public sites app, if it should be deployed, and why or why not."""
    if site is None:
        return None, "public site: not set up (deploy/public-site.json); skipping."
    if main_head != sha:
        return None, f"public site: main has moved on to {main_head}."
    target = {"name": "public site", **site}
    base = last_deployed(repo, site["environment"], gh)
    ship, why = decide(target, sha, base, git, SITE_RELEVANT)
    return (site if ship else None), why


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--main-head", required=True)
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    parser.add_argument("--site-registry", type=Path, default=SITE_REGISTRY)
    parser.add_argument(
        "--check", action="store_true", help="validate the registry only"
    )
    args = parser.parse_args(argv)

    try:
        households = load(args.registry)
        site = load_site(args.site_registry, households)
    except RegistryError as e:
        print(f"::error::{e}")
        return 1
    if args.check:
        print(f"{len(households)} household(s): {[h['name'] for h in households]}")
        print(f"public site: {site['fly_app'] if site else 'not set up'}")
        return 0

    targets, notes = plan(households, args.repo, args.sha, args.main_head)
    site_target, site_note = plan_site(site, args.repo, args.sha, args.main_head)
    for note in [*notes, site_note]:
        print(f"::notice::{note}")
    out = os.environ.get("GITHUB_OUTPUT")
    lines = (
        f"deploy={json.dumps(targets)}\nany={'true' if targets else 'false'}\n"
        f"site={json.dumps(site_target or {})}\n"
        f"site_any={'true' if site_target else 'false'}\n"
    )
    if out:
        with Path(out).open("a") as f:
            f.write(lines)
    else:
        sys.stdout.write(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
