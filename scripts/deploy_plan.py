#!/usr/bin/env python3
"""Decide which households a commit deploys to.

Reads a registry of deployments (one per household, docs/decisions/0023) and
for each one asks: has anything that goes into the image changed since the
commit *that household* is running? Writes the households to deploy as a JSON
list for the deploy job's matrix.

The base is per household, and that is the point of this file. Diffing
against one shared base would let household A's deploy move it past a commit
household B never received.

The base is what the app itself reports: /healthz returns `commit`, which the
deploy passed in as APP_COMMIT. It used to be the household's GitHub
environment's deployment history. That stopped being possible when the
registry moved to an operator's private repository: a deployment recorded
there carries that repository's commit, not this one's.

The registry is not in this repository. deploy/operator-template/ holds an
example, and each operator keeps their own beside their tokens.

Stdlib only, because it runs on a bare CI runner. The network and git are
reached through functions the tests replace.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = Path("docs") / "shipped-beads.jsonl"

# The same rule as app/config.py's BEADS_PREFIX_PATTERN and REPO_BEADS_PREFIX;
# a test asserts the two agree. Duplicated rather than imported so this script
# needs nothing but the standard library.
PREFIX = re.compile(r"[a-z][a-z0-9]{1,9}")
REPO_PREFIX = "img"
NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")
HOSTS = frozenset({"fly"})
FIELDS = ("name", "host", "fly_app", "url", "bead_prefix")
# `environment` is a GitHub environment holding the household's deploy token.
# Optional, because GitHub Free has no environments in a private repository:
# without one the token is a repository secret named for the household
# (`secret_suffix` below).
OPTIONAL = ("environment",)
# What Terraform reads (deploy/terraform/modules/household). Its values are
# checked there and never written to the matrix, since they hold people's
# email addresses and a job's outputs are printed in its log. Its KEYS are
# checked here, because Terraform does not: converting to the module's
# object type drops a key the type does not name, so a misspelt `fly_region`
# makes the household in the default region without a word. Held to the
# module's variables.tf by a test.
INFRA = "infra"
INFRA_KEYS = (
    "members",
    "hostname",
    "proxied",
    "mount_role",
    "fly_region",
    "neon_region",
    "neon_database",
    "neon_role",
    "sessions_database",
    "neon_pooled",
    "mcp_identity_email",
    "tables",
    "site_handle",
)
UNIQUE = ("name", "fly_app", "url", "bead_prefix", "environment")

# The public sites app (publicsite/, docs/decisions/0032): one per operator,
# named by a `public_site` object in operator.json. Its keys are checked here
# for the reason INFRA_KEYS are, and held to the public_site module's
# variables.tf by a test.
SITE = "public_site"
SITE_KEYS = (
    "fly_app",
    "hostname",
    "proxied",
    "fly_region",
    "preview_origins",
    "service_name",
    "contact_email",
)
# The name it is asked for by, and its deploy token is stored under
# (FLY_API_TOKEN_PUBLIC_SITE), so no household may have it.
SITE_NAME = "public-site"
FLY_APP = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# A household's handle on that app: the same rule as publicsite/config.py's
# HANDLE and RESERVED, which a test holds these to.
HANDLE = re.compile(r"[a-z][a-z0-9-]{1,29}")
RESERVED_HANDLES = frozenset(
    {"auth", "static", "preview", "healthz", "api", "favicon", "privacy"}
)

# The entry address (deploy/terraform/modules/entry): one hostname that sends
# each person who signs in there to their own household. Named by an `entry`
# object in operator.json, whose keys are checked here for the reason
# INFRA_KEYS are, and held to that module's variables.tf by a test.
ENTRY = "entry"
ENTRY_KEYS = ("hostname",)
# What its Access application and policy are named after ("memory-agent
# entry"), as a household's are after the household. A household of this
# name would share both names, and deploy/bin/remove_household.sh deletes by
# name, so no household may have it when there is an entry address.
ENTRY_NAME = "entry"
HOSTNAME = re.compile(
    r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"
)

# The jobs .github/workflows/ci.yml runs on every push, by the names
# GitHub shows. A caller outside that workflow has no `needs:` to wait on
# them, so it asks whether they passed for the commit it is about to deploy.
REQUIRED_CHECKS = (
    "ruff",
    "ty",
    "pytest (fast)",
    "pytest --container",
    "deploy checks",
)

# Conclusions that say nothing about the code (see `_check_runs`).
SAYS_NOTHING = ("cancelled", "skipped")

EVENTS = ("dispatch", "schedule")

# What the Dockerfile COPYs or `fly deploy` reads.
IMAGE_RELEVANT = re.compile(
    r"^(app/|static/|skills/|bootstrap/|scripts/|entrypoint\.sh$|Dockerfile$"
    r"|fly\.toml$|requirements\.txt$|docs/shipped-beads\.jsonl$)"
)
# The public sites app is built from its own directory and nothing else.
SITE_RELEVANT = re.compile(r"^publicsite/")


class RegistryError(ValueError):
    pass


def load(path: Path) -> list[dict[str, Any]]:
    """The registry's households, refused whole if any entry is wrong."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise RegistryError(f"{path}: {e}") from e
    households = data.get("households") if isinstance(data, dict) else None
    if not isinstance(households, list) or not households:
        raise RegistryError(f"{path}: needs a non-empty 'households' list")
    seen: dict[str, set[str]] = {f: set() for f in UNIQUE}
    for i, h in enumerate(households):
        where = f"{path}: household {i}"
        if not isinstance(h, dict):
            raise RegistryError(f"{where} is not an object")
        missing = [f for f in FIELDS if not isinstance(h.get(f), str) or not h[f]]
        if missing:
            raise RegistryError(f"{where} is missing {missing}")
        extra = sorted(set(h) - set(FIELDS) - set(OPTIONAL) - {INFRA})
        if extra:
            raise RegistryError(f"{where} has unknown fields {extra}")
        for f in OPTIONAL:
            if f in h and (not isinstance(h[f], str) or not h[f]):
                raise RegistryError(f"{where}: {f} must be a non-empty string")
        if INFRA in h:
            if not isinstance(h[INFRA], dict):
                raise RegistryError(f"{where}: {INFRA} must be an object")
            unknown = sorted(set(h[INFRA]) - set(INFRA_KEYS))
            if unknown:
                raise RegistryError(
                    f"{where}: {INFRA} has unknown keys {unknown}; "
                    f"the ones it reads are {sorted(INFRA_KEYS)}"
                )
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
            if f not in h:
                continue
            if h[f] in values:
                raise RegistryError(f"{where}: {f} {h[f]!r} is used twice")
            values.add(h[f])
    return households


def handle_of(household: dict[str, Any]) -> str | None:
    """The household's handle on the public sites app, if it has tables."""
    infra = household.get(INFRA)
    if not isinstance(infra, dict) or infra.get("tables") is not True:
        return None
    return str(infra.get("site_handle") or household["name"])


def check_handles(households: list[dict[str, Any]]) -> None:
    """Refuse a handle the public app would not serve, or two alike.

    A handle is the first part of every address a household has there, and
    of the secret its credential is kept under. Terraform checks each
    household's by itself; only the registry can see two that are the same.
    """
    seen: dict[str, str] = {}
    for h in households:
        handle = handle_of(h)
        if handle is None:
            continue
        if not HANDLE.fullmatch(handle) or handle in RESERVED_HANDLES:
            raise RegistryError(
                f"household {h['name']!r}: site handle {handle!r} must be a "
                "lowercase letter then 1-29 lowercase letters, digits or "
                f"hyphens, and not one of {sorted(RESERVED_HANDLES)}; set "
                f"{INFRA}.site_handle"
            )
        if handle in seen:
            raise RegistryError(
                f"household {h['name']!r}: site handle {handle!r} is "
                f"{seen[handle]!r}'s too; set {INFRA}.site_handle on one"
            )
        seen[handle] = h["name"]


def load_site(path: Path, households: list[dict[str, Any]]) -> dict[str, Any] | None:
    """operator.json's public sites app, or None if the operator has none."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise RegistryError(f"{path}: {e}") from e
    site = data.get(SITE) if isinstance(data, dict) else None
    if site is None:
        return None
    where = f"{path}: {SITE}"
    if not isinstance(site, dict):
        raise RegistryError(f"{where} must be an object")
    unknown = sorted(set(site) - set(SITE_KEYS))
    if unknown:
        raise RegistryError(
            f"{where} has unknown keys {unknown}; "
            f"the ones it reads are {sorted(SITE_KEYS)}"
        )
    app = site.get("fly_app")
    if not isinstance(app, str) or not FLY_APP.fullmatch(app):
        raise RegistryError(f"{where}: fly_app must be a Fly app's name")
    for h in households:
        if h["fly_app"] == app:
            raise RegistryError(
                f"{where}: fly_app {app!r} is household {h['name']!r}'s"
            )
        if h["name"] == SITE_NAME:
            raise RegistryError(
                f"{where}: a household is named {SITE_NAME!r}, which is the "
                "name the public sites app is deployed and its token stored under"
            )
    return site


def load_entry(path: Path, households: list[dict[str, Any]]) -> str | None:
    """operator.json's entry address, or None if the operator has none.

    The hostname is returned, which is not a secret: it is what everyone is
    given. Nothing about who is sent where is read or printed here.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise RegistryError(f"{path}: {e}") from e
    entry = data.get(ENTRY) if isinstance(data, dict) else None
    if entry is None:
        return None
    where = f"{path}: {ENTRY}"
    if not isinstance(entry, dict):
        raise RegistryError(f"{where} must be an object")
    unknown = sorted(set(entry) - set(ENTRY_KEYS))
    if unknown:
        raise RegistryError(
            f"{where} has unknown keys {unknown}; "
            f"the ones it reads are {sorted(ENTRY_KEYS)}"
        )
    zone = data.get("zone")
    hostname = entry.get("hostname", f"app.{zone}")
    if not isinstance(hostname, str) or not HOSTNAME.fullmatch(hostname):
        raise RegistryError(
            f"{where}: hostname must be a hostname in lowercase, with no "
            "scheme and no path (or set `zone`, and it is app.<zone>)"
        )
    provisioned = [h for h in households if INFRA in h]
    if not provisioned:
        raise RegistryError(
            f"{where}: no household has an {INFRA!r} object, and only those "
            "have members it could send anywhere"
        )
    for h in households:
        if h["name"] == ENTRY_NAME:
            raise RegistryError(
                f"{where}: a household is named {ENTRY_NAME!r}, which is the "
                "name the entry address's Access application is made under"
            )
    for h in provisioned:
        own = h[INFRA].get("hostname") or f"{h['name']}.{zone}"
        if str(own).lower() == hostname:
            raise RegistryError(
                f"{where}: {hostname!r} is household {h['name']!r}'s own "
                "address; give one of them another hostname"
            )
    return hostname


def site_target(site: dict[str, Any], default_region: str) -> dict[str, Any]:
    """What the deploy job needs to know about the public sites app.

    Its health is read at the app's own fly.dev address, which exists as soon
    as the app does and does not wait for a certificate.
    """
    return {
        "name": SITE_NAME,
        "fly_app": site["fly_app"],
        "url": f"https://{site['fly_app']}.fly.dev",
        "fly_region": str(site.get("fly_region") or default_region or ""),
        "secret_suffix": secret_suffix(SITE_NAME),
    }


def secret_suffix(name: str) -> str:
    """The household's part of its repository secrets' names.

    `FLY_API_TOKEN_<suffix>` and the like. A name is lowercase letters, digits
    and hyphens, and a secret's may not hold a hyphen, so two names never
    share a suffix.
    """
    return name.upper().replace("-", "_")


def manifest_prefixes(path: Path) -> set[str]:
    """The id prefixes docs/shipped-beads.jsonl names, or none if unreadable."""
    prefixes: set[str] = set()
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return prefixes
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        bead = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(bead, str) and "-" in bead:
            prefixes.add(bead.split("-", 1)[0])
    return prefixes


def check_prefixes(
    households: list[dict[str, Any]], manifest: Path, own: set[str]
) -> None:
    """Refuse a prefix the shipped manifest closes ids under, unless it is ours.

    The manifest closes each id it lists in every deployment that runs the
    image (kb.reconcile_shipped_all). Its ids belong to the household whose
    agent filed them. Another operator's household on the same prefix could
    hold an unrelated task with the same id, and a deploy would close it. So
    a prefix found there has to be claimed with --own-prefix by the operator
    whose ledger those ids came from.
    """
    taken = manifest_prefixes(manifest) - own
    for h in households:
        if h["bead_prefix"] in taken:
            raise RegistryError(
                f"household {h['name']!r}: bead_prefix {h['bead_prefix']!r} is "
                f"one {manifest} closes ids under. Those ids are another "
                "household's; choose a different prefix (or pass --own-prefix "
                "if this registry is the one they came from)."
            )


FETCH_TRIES = 6
FETCH_PAUSE_SECONDS = 10.0


def _get(url: str, headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as e:
        # /healthz answers 503 with a JSON body when the KB is not mounted,
        # and that body still says which commit is running.
        return e.read()


def _fetch(url: str) -> dict[str, Any] | None:
    """A household's /healthz body, or None if the app does not answer.

    The request wakes a suspended machine, and a cold start mounts the wiki
    before it answers, so it is tried for about a minute before giving up.
    """
    for attempt in range(FETCH_TRIES):
        if attempt:
            time.sleep(FETCH_PAUSE_SECONDS)
        try:
            body = json.loads(_get(f"{url}/healthz"))
        except (OSError, ValueError):
            continue
        if isinstance(body, dict):
            return body
    return None


def deployed(
    url: str, fetch: Callable[[str], dict[str, Any] | None] | None = None
) -> tuple[bool, str]:
    """Whether the app answered, and the commit it says it is running ('')."""
    body = (fetch or _fetch)(url)
    if body is None:
        return False, ""
    commit = body.get("commit")
    return True, commit if isinstance(commit, str) else ""


def _check_runs(repo: str, sha: str) -> dict[str, str]:
    """The conclusion of each check name on a commit: `success` only if a run
    of that name succeeded and none failed or is still going.

    A commit can carry a job more than once: a pull request's head has a push
    suite and a pull request suite, and a branch pushed while it points at
    main's head adds its own run to main's commit. Which is "the" run is not
    something the response's order says, so a name carries the first
    conclusion that is not success ('' for a run still going).

    A cancelled or skipped run is left out of that, because it says nothing
    about the code: CI cancels a branch's run when the branch is pushed
    again, and counted, that would veto main's own green run of the same
    commit for good. A name with nothing but such runs is not a pass.
    """
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs?per_page=100"
    data = json.loads(_get(url, headers))
    runs = data.get("check_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        msg = f"could not read check runs for {sha}: {str(data)[:200]}"
        raise OSError(msg)
    by_name: dict[str, list[str]] = {}
    for r in runs:
        by_name.setdefault(str(r.get("name")), []).append(
            str(r.get("conclusion") or "")
        )
    seen: dict[str, str] = {}
    for name, conclusions in by_name.items():
        counted = [c for c in conclusions if c not in SAYS_NOTHING]
        if counted:
            seen[name] = next((c for c in counted if c != "success"), "success")
        else:
            seen[name] = conclusions[0]
    return seen


def ci_green(
    repo: str,
    sha: str,
    checks: Callable[[str, str], dict[str, str]] | None = None,
) -> tuple[bool, str]:
    """Whether every required CI job passed for `sha`, and a line saying so."""
    try:
        seen = (checks or _check_runs)(repo, sha)
    except (OSError, ValueError) as e:
        return False, f"could not read CI's result for {sha}: {e}"
    waiting = [n for n in REQUIRED_CHECKS if seen.get(n) != "success"]
    if waiting:
        return False, f"CI has not passed for {sha}: {waiting}; not deploying it."
    return True, f"CI passed for {sha}."


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def git_in(directory: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """`git` run in a checkout that is not the working directory."""

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return _git("-C", str(directory), *args)

    return git


def decide(  # noqa: PLR0913 - one argument per fact the answer depends on
    household: dict[str, Any],
    sha: str,
    base: str,
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
    *,
    reachable: bool = True,
    event: str = "dispatch",
    relevant: re.Pattern[str] = IMAGE_RELEVANT,
) -> tuple[bool, str]:
    """Whether to deploy `sha` to this household, and why.

    `base` is the commit the app says it runs. An app that does not answer
    is deployed when a merge asked (a deploy is how a broken app gets fixed)
    and left alone on the hourly check, which would otherwise redeploy a dead
    app every hour; the tick beside that check is what reports it.
    """
    name = household["name"]
    if not reachable:
        if event == "schedule":
            return (
                False,
                f"{name}: did not answer /healthz; not deploying it from a timer.",
            )
        return True, f"{name}: did not answer /healthz; deploying."
    if not base:
        return True, f"{name}: does not report the commit it runs; deploying."
    if git("cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
        return (
            True,
            f"{name}: running commit {base} is not in history; deploying.",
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


def region_of(household: dict[str, Any], default: str) -> str:
    """The Fly region a provisioned household's volume was made in.

    A first deploy creates the machine, and creates it in fly.toml's region
    unless told otherwise - where it would find no volume and make a second
    one, far from its database. Empty for a household with no `infra`: that
    one was made by hand, and fly.toml's region is whatever its maker chose.
    """
    infra = household.get(INFRA)
    if not isinstance(infra, dict):
        return ""
    return str(infra.get("fly_region") or default or "")


def plan(  # noqa: PLR0913
    households: list[dict[str, Any]],
    sha: str,
    main_head: str,
    fetch: Callable[[str], dict[str, Any] | None] | None = None,
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
    *,
    event: str = "dispatch",
    default_region: str = "",
    force: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], list[str]]:
    """The households to deploy to, and one line of reasoning per household.

    A household named in `force` is deployed whatever it reports running: a
    person asked for it by name. That is how a household already on this
    commit is redeployed, to apply staged settings or to try a new token.
    """
    if main_head != sha:
        # Covered by the newer run's diff, which is against what each
        # household runs too. The deploy job repeats this check, because a
        # partial re-run reuses this job's old output.
        return [], [
            f"main has moved on to {main_head}; that run deploys this commit too."
        ]
    targets: list[dict[str, Any]] = []
    notes: list[str] = []
    for h in households:
        reachable, base = deployed(h["url"], fetch)
        ship, why = decide(h, sha, base, git, reachable=reachable, event=event)
        if h["name"] in force and not ship:
            ship, why = True, f"{h['name']}: deploying {sha} because it was asked for."
        notes.append(why)
        if ship:
            entry = {k: v for k, v in h.items() if k != INFRA}
            entry["secret_suffix"] = secret_suffix(h["name"])
            entry["fly_region"] = region_of(h, default_region)
            targets.append(entry)
    return targets, notes


def plan_site(  # noqa: PLR0913
    site: dict[str, Any],
    sha: str,
    main_head: str,
    fetch: Callable[[str], dict[str, Any] | None] | None = None,
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
    *,
    event: str = "dispatch",
    default_region: str = "",
    force: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any] | None, str]:
    """The public sites app as a deploy target, or None, and why.

    Planned as a household is, from the commit the app itself reports, but
    against its own paths: a change to the wiki app does not rebuild it, and
    a change to it restarts nobody's wiki.
    """
    target = site_target(site, default_region)
    if main_head != sha:
        return None, f"{SITE_NAME}: main has moved on; that run deploys it."
    reachable, base = deployed(target["url"], fetch)
    ship, why = decide(
        target,
        sha,
        base,
        git,
        reachable=reachable,
        event=event,
        relevant=SITE_RELEVANT,
    )
    if SITE_NAME in force and not ship:
        ship, why = True, f"{SITE_NAME}: deploying {sha} because it was asked for."
    why = why.replace("image-relevant", "relevant")
    return (target if ship else None), why


def main(argv: list[str] | None = None) -> int:  # noqa: PLR0911
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", help="owner/name of the app's repository")
    parser.add_argument("--sha")
    parser.add_argument("--main-head")
    parser.add_argument(
        "--registry",
        type=Path,
        required=True,
        help="households.json; it lives in the operator's repository, not here",
    )
    parser.add_argument(
        "--app-dir",
        type=Path,
        default=ROOT,
        help="the app repository's checkout, when it is not this script's own",
    )
    parser.add_argument(
        "--event",
        choices=EVENTS,
        default="dispatch",
        help="what started this run; decides what an unreachable app means",
    )
    parser.add_argument(
        "--require-ci",
        action="store_true",
        help="deploy nothing unless the app repository's CI passed for --sha",
    )
    parser.add_argument(
        "--own-prefix",
        action="append",
        default=[],
        help="a bead prefix whose ids in docs/shipped-beads.jsonl are this "
        "registry's own (repeatable)",
    )
    parser.add_argument(
        "--default-region",
        default="",
        help="the Fly region of a provisioned household that names none",
    )
    parser.add_argument(
        "--force",
        action="append",
        default=[],
        metavar="HOUSEHOLD",
        help="deploy this household even if it already runs --sha (repeatable; "
        "empty is ignored). Refused from a timer and for an unknown name",
    )
    parser.add_argument(
        "--operator",
        type=Path,
        help="operator.json; with it, its public sites app is checked and "
        "planned too, and its entry address is checked",
    )
    parser.add_argument(
        "--check", action="store_true", help="validate the registry only"
    )
    args = parser.parse_args(argv)

    try:
        households = load(args.registry)
        check_prefixes(households, args.app_dir / MANIFEST, set(args.own_prefix))
        check_handles(households)
        site = load_site(args.operator, households) if args.operator else None
        entry = load_entry(args.operator, households) if args.operator else None
    except RegistryError as e:
        print(f"::error::{e}")
        return 1
    if args.check:
        print(f"{len(households)} household(s): {[h['name'] for h in households]}")
        if site:
            print(f"public sites app: {site['fly_app']}")
        if entry:
            print(f"entry address: {entry}")
        return 0
    if not args.sha or not args.main_head:
        parser.error("--sha and --main-head are required unless --check")

    force = frozenset(name for name in args.force if name)
    known = {h["name"] for h in households} | ({SITE_NAME} if site else set())
    unknown = sorted(force - known)
    if unknown:
        print(f"::error::No household named {', '.join(unknown)} in the registry.")
        return 1
    if force and args.event == "schedule":
        print("::error::A timer cannot ask for a household by name.")
        return 1

    notes: list[str] = []
    targets: list[dict[str, Any]] = []
    green = True
    if args.require_ci:
        if not args.repo:
            parser.error("--require-ci needs --repo")
        green, why = ci_green(args.repo, args.sha)
        notes.append(why)
    if green:
        targets, more = plan(
            households,
            args.sha,
            args.main_head,
            git=git_in(args.app_dir),
            event=args.event,
            default_region=args.default_region,
            force=force,
        )
        notes += more
    site_target_: dict[str, Any] | None = None
    if green and site:
        site_target_, why = plan_site(
            site,
            args.sha,
            args.main_head,
            git=git_in(args.app_dir),
            event=args.event,
            default_region=args.default_region,
            force=force,
        )
        notes.append(why)
    for note in notes:
        print(f"::notice::{note}")
    out = os.environ.get("GITHUB_OUTPUT")
    lines = f"deploy={json.dumps(targets)}\nany={'true' if targets else 'false'}\n"
    # Always an object, so a workflow can read a field of it without first
    # asking whether there is one.
    lines += f"site={json.dumps(site_target_ or {})}\n"
    lines += f"site_any={'true' if site_target_ else 'false'}\n"
    if out:
        with Path(out).open("a") as f:
            f.write(lines)
    else:
        sys.stdout.write(lines)
    return 0


if __name__ == "__main__":
    sys.exit(main())
