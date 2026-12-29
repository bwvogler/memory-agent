"""The names a folder's icon may have: Material Symbols, as shipped in the image.

A directory's `VIEW.md` may carry `view.icon`, a name. This module is the
whole of what the server knows about icons: the set of names in
`static/vendor/material-symbols.json` (built by
`scripts/build_material_symbols.py` from a pinned npm package), loaded once.

A name is **only ever a lookup key into that file**. It is written by an agent
or picked by a person, so it is checked twice before anything keeps it: its
shape (`NAME`), then membership of the set. The path data it names never
passes through here - the page reads it from the same file, by the same name,
through a `Map` - so no value from a wiki becomes markup, a class, a URL or
path data. See the icons amendment in docs/decisions/0018.
"""

from __future__ import annotations

import functools
import json
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

ICON_SET_PATH = (
    Path(__file__).resolve().parent.parent
    / "static"
    / "vendor"
    / "material-symbols.json"
)
# The URL the page fetches the set from, under /static.
ICON_SET_URL = "/static/vendor/material-symbols.json"

# Shape first, so nothing odd is ever looked up: `__proto__` fails here, and
# so does a name long enough to be a document.
NAME = re.compile(r"[a-z0-9_]{1,64}")


@functools.cache
def names() -> frozenset[str]:
    """Every icon name in the vendored set; empty if the file cannot be read.

    Empty means no icon is valid, so every `view.icon` degrades to the plain
    folder with a warning - the same direction a bad spec fails in.
    """
    try:
        data = json.loads(ICON_SET_PATH.read_text(encoding="utf-8"))
        found = frozenset(n for n in data["icons"] if NAME.fullmatch(n))
    except (OSError, ValueError, KeyError, TypeError):
        log.exception("could not read the icon set at %s", ICON_SET_PATH)
        return frozenset()
    return found


def clean(value: object) -> str | None:
    """The icon name `value` stands for, or None if it names no icon.

    A whole number is read as its digits, and only because the store writes
    it that way: `icon: "123"` in a `VIEW.md` is rendered back by the mount as
    `icon: 123`, so a file read and rewritten through the mount turns the
    name of a real icon (`123`, `360`) into a number.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not NAME.fullmatch(value):
        return None
    return value if value in names() else None
