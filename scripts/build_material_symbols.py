#!/usr/bin/env python3
"""Build static/vendor/material-symbols.json from the pinned npm package.

The wiki's folder icons come from Material Symbols (rounded, weight 400, the
style of the icons already inlined in static/app.js). The page never loads an
icon font and never asks another origin for anything, so the set is vendored:
one JSON file of `name -> SVG path data`, generated here and committed.

    python3 scripts/build_material_symbols.py

Needs `npm` and the public registry. To move to a newer set, change VERSION
and INTEGRITY together (`npm view @material-symbols/svg-400@<version>
dist.integrity`), run this, and commit the script and both generated files in
one change. The integrity value is npm's own sha512 of the tarball, checked
here before anything is read out of it.

Every file must have exactly the shape this expects - one `<path>` in the
`0 -960 960 960` viewBox, a name of lowercase letters, digits and underscores,
path data made only of path commands and numbers - or the build stops. The
page draws these with `setAttribute('d', ...)` on an element it created, and
the name is the only thing a wiki can choose (`view.icon`), so "what is in
this file" is the whole of what a folder icon can be.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

PACKAGE = "@material-symbols/svg-400"
VERSION = "0.51.0"
INTEGRITY = (
    "sha512-PYDkdBO+hmIkI+2+AKXdQChuF7r+s6YvjfOJG9HaNE8K6e2t6lYb5xjTt+iu8LwJQsc0"
    "oOBwKj0n97wgge/Uxg=="
)
STYLE = "rounded"

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "static" / "vendor" / "material-symbols.json"
LICENCE_OUT = REPO / "static" / "vendor" / "material-symbols-LICENSE.txt"

NAME = re.compile(r"[a-z0-9_]{1,64}")
SVG = re.compile(
    r'<svg xmlns="http://www\.w3\.org/2000/svg" width="48" height="48" '
    r'viewBox="0 -960 960 960"><path d="([^"]+)"/></svg>\s*'
)
PATH_DATA = re.compile(r"[MmLlHhVvCcSsQqTtAaZz0-9 .,\-]+")


def fetch(into: Path) -> Path:
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["npm", "pack", f"{PACKAGE}@{VERSION}", "--silent"],  # noqa: S607
        cwd=into,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    (tarball,) = into.glob("*.tgz")
    digest = base64.b64encode(hashlib.sha512(tarball.read_bytes()).digest()).decode()
    if f"sha512-{digest}" != INTEGRITY:
        sys.exit(f"integrity mismatch for {tarball.name}: got sha512-{digest}")
    return tarball


def read(tarball: Path) -> tuple[dict[str, str], str]:
    icons: dict[str, str] = {}
    licence = ""
    prefix = f"package/{STYLE}/"
    with tarfile.open(tarball) as tar:
        for member in tar:
            if not member.isfile():
                continue
            if member.name == "package/LICENSE":
                licence = tar.extractfile(member).read().decode("utf-8")  # type: ignore[union-attr]
                continue
            if not member.name.startswith(prefix) or not member.name.endswith(".svg"):
                continue
            name = member.name[len(prefix) : -len(".svg")]
            if name.endswith("-fill"):
                continue  # the filled variant of the same name; one style here
            text = tar.extractfile(member).read().decode("utf-8")  # type: ignore[union-attr]
            match = SVG.fullmatch(text)
            if not NAME.fullmatch(name) or not match:
                sys.exit(f"unexpected shape: {member.name}")
            if not PATH_DATA.fullmatch(match.group(1)):
                sys.exit(f"unexpected path data: {member.name}")
            icons[name] = match.group(1)
    if not icons or not licence:
        sys.exit("the package held no icons or no LICENSE")
    return icons, licence


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        icons, licence = read(fetch(Path(tmp)))
    body = {
        "package": PACKAGE,
        "version": VERSION,
        "style": STYLE,
        "licence": "Apache-2.0",
        "icons": dict(sorted(icons.items())),
    }
    OUT.write_text(
        json.dumps(body, separators=(",", ":"), ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    LICENCE_OUT.write_text(
        f"Material Symbols, from the npm package {PACKAGE} {VERSION}\n"
        "(https://github.com/marella/material-symbols), which repackages\n"
        "Google's Material Symbols (https://github.com/google/material-design-icons).\n"
        "material-symbols.json in this directory holds path data from that package.\n\n"
        + licence,
        encoding="utf-8",
    )
    print(f"{len(icons)} icons -> {OUT.relative_to(REPO)} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
