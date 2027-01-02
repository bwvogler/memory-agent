#!/usr/bin/env python3
"""Build one household's copy of the plugin that connects Claude to its wiki.

The source is `plugin/` in this repository, with a placeholder where the
household's address goes. A plugin cannot ask for that address when it is
installed into a chat (its settings prompt exists only in Claude Code), so
each household gets a copy with the address written in. That copy is what a
person adds to Claude, from a repository of its own (docs/decisions/0034).

    scripts/build_plugin.py --url https://wiki.example.org --out build/

writes a marketplace at `build/` holding the one plugin in `build/plugin/`,
which is the layout Claude accepts for a repository someone adds by hand.
`--plugin-only` writes just the plugin, for `claude --plugin-dir`.

The address is the only thing about a household the output holds, and a test
(tests/test_plugin.py) keeps it so: no name, no email, nothing from the wiki.
The address alone opens nothing, since every request is checked against that
household's own sign-in.

Stdlib only, because it runs on a bare CI runner as well as a laptop.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parent.parent
SOURCE = REPO / "plugin"
PLACEHOLDER = "__WIKI_URL__"
# Where the plugin sits in a marketplace, named in its marketplace.json.
PLUGIN_DIR = "plugin"
# A plugin's version is what tells an installed copy there is a newer one.
VERSION = re.compile(r"\A[0-9A-Za-z][0-9A-Za-z.+-]{0,63}\Z")
# A repository's name on GitHub, which is what the marketplace is named after.
NAME = re.compile(r"\A[a-z0-9][a-z0-9-]{0,62}\Z")


class BuildError(ValueError):
    """What was asked for cannot be built, in words for whoever ran this."""


def origin_of(url: str) -> str:
    """The household's address as an origin, or BuildError.

    An origin and nothing more: a path, a query or a login in it would end up
    inside the address every installed copy calls.
    """
    parts = urlsplit(url.strip())
    local = parts.hostname in ("localhost", "127.0.0.1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        msg = f"--url must be https (http only for localhost): {url!r}"
        raise BuildError(msg)
    if not parts.hostname or parts.username or parts.password:
        msg = f"--url must be an address with no login in it: {url!r}"
        raise BuildError(msg)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        msg = f"--url must be the household's address alone, with no path: {url!r}"
        raise BuildError(msg)
    return f"{parts.scheme}://{parts.netloc}"


def manifest() -> dict:
    return json.loads((SOURCE / ".claude-plugin" / "plugin.json").read_text())


def build(
    url: str,
    out: Path,
    *,
    version: str,
    marketplace: str = "household-wiki",
    owner: str = "memory-agent",
    plugin_only: bool = False,
) -> Path:
    """Write the built plugin under `out` and return the plugin's directory.

    `out` must be empty or absent: nothing is deleted to make room, so a
    mistyped path cannot cost anything.
    """
    origin = origin_of(url)
    if not VERSION.fullmatch(version):
        msg = f"--version must be a short version string: {version!r}"
        raise BuildError(msg)
    if not NAME.fullmatch(marketplace):
        msg = f"--marketplace must be a lowercase name with hyphens: {marketplace!r}"
        raise BuildError(msg)
    if out.exists() and any(out.iterdir()):
        msg = f"{out} is not empty; build into a new directory"
        raise BuildError(msg)
    target = out if plugin_only else out / PLUGIN_DIR
    shutil.copytree(SOURCE, target, dirs_exist_ok=True)

    server = target / ".mcp.json"
    text = server.read_text()
    if PLACEHOLDER not in text:
        msg = f"{server} has no {PLACEHOLDER} to fill in"
        raise BuildError(msg)
    server.write_text(text.replace(PLACEHOLDER, origin))

    about = target / ".claude-plugin" / "plugin.json"
    described = json.loads(about.read_text())
    described["version"] = version
    about.write_text(json.dumps(described, indent=2) + "\n")

    left = [
        p for p in target.rglob("*") if p.is_file() and PLACEHOLDER in p.read_text()
    ]
    if left:
        msg = f"{PLACEHOLDER} is still in {', '.join(map(str, left))}"
        raise BuildError(msg)

    if not plugin_only:
        listing = {
            "name": marketplace,
            "owner": {"name": owner},
            "metadata": {"description": "One household's wiki, in Claude."},
            "plugins": [
                {
                    "name": described["name"],
                    "source": f"./{PLUGIN_DIR}",
                    "description": described["description"],
                    "version": version,
                }
            ],
        }
        where = out / ".claude-plugin"
        where.mkdir(parents=True, exist_ok=True)
        (where / "marketplace.json").write_text(json.dumps(listing, indent=2) + "\n")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", required=True, help="the household's address")
    parser.add_argument("--out", required=True, type=Path, help="an empty directory")
    parser.add_argument(
        "--version",
        default="",
        help="the plugin's version; the app's commit when a deploy builds it",
    )
    parser.add_argument("--marketplace", default="household-wiki")
    parser.add_argument("--owner", default="memory-agent")
    parser.add_argument("--plugin-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        built = build(
            args.url,
            args.out,
            version=args.version or manifest()["version"],
            marketplace=args.marketplace,
            owner=args.owner,
            plugin_only=args.plugin_only,
        )
    except BuildError as exc:
        print(f"build_plugin: {exc}", file=sys.stderr)
        return 2
    print(built)
    return 0


if __name__ == "__main__":
    sys.exit(main())
