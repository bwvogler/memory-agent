"""Picking a folder's icon writes one key of its `VIEW.md`, measured on the store.

`PUT /api/kb/icon` does not write a file. `VIEW.md`'s frontmatter is the
`headers` JSONB column, which the mount replaces whole on every write, and
this app has no YAML writer - so the route changes `headers.view.icon` with
one SQL statement and never reads, sends or rewrites another key
(`kb.set_dir_icon`, and the icons amendment in docs/decisions/0018).

That is only right if the store agrees, and the store is the part that cannot
be reasoned about, so everything here runs against the real stack:

- the mount reads the change back, and `modified_at` moves;
- the next savepoint captures it;
- no other `view:` or `page:` key, and no byte of the body, is lost - on a
  `VIEW.md` holding a full spec, and on one the store itself has rewritten;
- a folder with no `VIEW.md` gets one holding only the icon, which the mount
  then serves as a file.

The last group is the store's own behaviour, pinned because the code leans on
it: the mount renders a nested value as JSON text and a numeric name as a
number, so a `VIEW.md` restored by a revert comes back flattened, and the view
has to read the same afterwards.
"""

from __future__ import annotations

import json

import httpx
import pytest

from .conftest import app_exec

pytestmark = pytest.mark.container

ROOT = "icon-probe"
FULL = f"{ROOT}/full"
BARE = f"{ROOT}/bare"
ODD = f"{ROOT}/odd"
EMPTY = ("blank", "null", "tilde")

# Runs inside the app container. `setup` builds three folders through the
# mount, the way an agent would; `state` reports each folder's `VIEW.md` as
# the database holds it and as the mount serves it; `savepoint` and `revert`
# are the app's own.
PROBE = r"""
import asyncio, json, sys, time
from pathlib import Path

from app import kb

ROOT = kb.workspace_root() / "icon-probe"
SPEC = '''---
view:
  v: 1
  layout: cards
  fields: [cuisine, time, serves]
  labels: {time: "Cook time"}
  sort: [-time]
  group_by: cuisine
  group_order: [italian, thai]
  counts: true
  excerpt: false
  empty_labels: {serves: "not said"}
  value_labels: {cuisine: {thai: "Thai food"}}
  empty: "Nothing: here yet"
page:
  header: [cuisine, time]
---
How this folder is displayed. Not to be lost.
'''

ROW = '''
WITH RECURSIVE paths AS (
    SELECT id, filetype, filename AS path FROM tigerfs.memory WHERE parent_id IS NULL
    UNION ALL
    SELECT m.id, m.filetype, p.path || '/' || m.filename
    FROM   tigerfs.memory m JOIN paths p ON m.parent_id = p.id
)
SELECT m.headers, m.body, m.modified_at
FROM   paths JOIN tigerfs.memory m ON m.id = paths.id
WHERE  paths.path = $1
'''


async def row(rel):
    found = await kb.fetch(ROW, rel)
    if not found:
        return None
    r = found[0]
    headers = r["headers"]
    if isinstance(headers, str):
        headers = json.loads(headers)
    return {
        "headers": headers,
        "body": r["body"],
        "modified_at": r["modified_at"].isoformat(),
    }


async def state():
    out = {}
    for name in ("full", "bare", "odd", "blank", "null", "tilde"):
        rel = f"icon-probe/{name}/VIEW.md"
        on_mount = ROOT / name / "VIEW.md"
        out[name] = {
            "row": await row(rel),
            "mount": on_mount.read_text() if on_mount.is_file() else None,
        }
    return out


async def git(*args):
    rc, out, err = await kb._run(*kb._git_args(), *args)
    return out if rc == 0 else f"git failed: {err}"


async def settled(want):
    # The mount answers stat() from a short-lived cache, so a change made in
    # SQL is seen by git a moment later. Wait for it rather than sleep blind.
    deadline = time.time() + 30
    while time.time() < deadline:
        if want in await git("status", "--porcelain", "--", "icon-probe"):
            return True
        await asyncio.sleep(0.5)
    return False


async def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    try:
        if cmd == "setup":
            for name in ("full", "bare", "odd"):
                (ROOT / name).mkdir(parents=True, exist_ok=True)
            (ROOT / "full" / "VIEW.md").write_text(SPEC)
            (ROOT / "full" / "soup.md").write_text("# Soup\n")
            (ROOT / "bare" / "page.md").write_text("# A page\n")
            (ROOT / "odd" / "VIEW.md").write_text("---\nview: just some text\n---\n")
            # Three ways to write a `view:` with nothing in it, each beside a
            # `page:` block and a body that must survive.
            for name, value in (("blank", ""), ("null", " null"), ("tilde", " ~")):
                (ROOT / name).mkdir(parents=True, exist_ok=True)
                (ROOT / name / "VIEW.md").write_text(
                    f"---\nview:{value}\npage:\n  header: [when]\n---\nKept.\n"
                )
            out = {"savepoint": await kb.create_savepoint(args[0])}
        elif cmd == "state":
            out = await state()
        elif cmd == "savepoint":
            seen = await settled(args[1])
            made = await kb.create_savepoint(args[0])
            out = {
                "seen": seen,
                "made": made,
                "files": (await git("show", "--name-only", "--format=", "HEAD"))
                .split(),
                "text": await git("show", f"HEAD:{args[1]}"),
            }
        elif cmd == "revert":
            await settled(args[1])
            out = {"reverted": await kb.undo_to_savepoint(args[0])}
        elif cmd == "cleanup":
            import shutil
            shutil.rmtree(ROOT, ignore_errors=True)
            out = {}
        print("PROBE " + json.dumps(out))
    finally:
        await kb.close_pool()

asyncio.run(main())
"""


def probe(*args: str) -> dict:
    out = app_exec("python", "-c", PROBE, *args).stdout
    line = next(ln for ln in reversed(out.splitlines()) if ln.startswith("PROBE "))
    return json.loads(line.removeprefix("PROBE "))


def put(stack: str, path: object, icon: object) -> httpx.Response:
    return httpx.put(
        f"{stack}/api/kb/icon", json={"path": path, "icon": icon}, timeout=30
    )


def view_of(stack: str, path: str) -> dict:
    got = httpx.get(f"{stack}/api/kb/dir", params={"path": path}, timeout=30)
    assert got.status_code == 200, got.text
    return got.json()


def measure(stack: str) -> dict:
    """Drive the whole sequence once; the tests below each read part of it."""
    m: dict = {}
    probe("cleanup")
    m["setup"] = probe("setup", "icon-probe-0")
    m["before"] = probe("state")
    m["dir_before"] = view_of(stack, FULL)

    # 1. set an icon on a folder with a full spec
    m["set_full"] = put(stack, FULL, "restaurant").status_code
    m["after_set"] = probe("state")
    m["dir_after_set"] = view_of(stack, FULL)
    m["files_after_set"] = httpx.get(f"{stack}/api/kb/files", timeout=30).json()
    m["savepoint_1"] = probe("savepoint", "icon-probe-1", f"{FULL}/VIEW.md")

    # 2. a folder with no VIEW.md, and a name made only of digits
    m["set_bare"] = put(stack, BARE, "123").status_code
    m["after_bare"] = probe("state")
    m["dir_bare"] = view_of(stack, BARE)
    m["savepoint_2"] = probe("savepoint", "icon-probe-2", f"{BARE}/VIEW.md")

    # 2b. a `view:` with nothing in it takes an icon like a missing one
    m["set_empty"] = {n: put(stack, f"{ROOT}/{n}", "star").status_code for n in EMPTY}
    m["after_empty"] = probe("state")
    m["dir_empty"] = {n: view_of(stack, f"{ROOT}/{n}") for n in EMPTY}
    m["clear_empty"] = {n: put(stack, f"{ROOT}/{n}", None).status_code for n in EMPTY}
    m["after_clear_empty"] = probe("state")

    # 3. what is refused, and leaves everything as it was
    m["refusals"] = {
        "view is not a mapping": put(stack, ODD, "star").status_code,
        "no such folder": put(stack, f"{ROOT}/nowhere", "star").status_code,
        "a skills folder": put(stack, "skills/views", "star").status_code,
        "the skills folder itself": put(stack, "skills", "star").status_code,
        "outside the wiki": put(stack, "../kb_chunks", "star").status_code,
        "an absolute path": put(stack, "/etc", "star").status_code,
        "the workspace root": put(stack, ".", "star").status_code,
        "not an icon": put(stack, FULL, "definitely_not_an_icon").status_code,
        "markup": put(stack, FULL, "<svg onload=alert(1)>").status_code,
        "a number": put(stack, FULL, 123).status_code,
    }
    m["after_refusals"] = probe("state")

    # 4. change it, then clear it
    m["set_full_again"] = put(stack, FULL, "home").status_code
    m["after_change"] = probe("state")
    m["clear_full"] = put(stack, FULL, None).status_code
    m["after_clear"] = probe("state")
    m["clear_full_twice"] = put(stack, FULL, None).status_code
    m["after_clear_twice"] = probe("state")
    m["clear_bare"] = put(stack, BARE, None).status_code
    m["after_clear_bare"] = probe("state")

    # 5. a revert puts back the savepoint's VIEW.md, as the store renders it
    m["revert"] = probe("revert", "icon-probe-1", f"{FULL}/VIEW.md")
    m["after_revert"] = probe("state")
    m["dir_after_revert"] = view_of(stack, FULL)
    m["set_on_rewritten"] = put(stack, FULL, "star").status_code
    m["after_set_on_rewritten"] = probe("state")
    m["dir_after_set_on_rewritten"] = view_of(stack, FULL)

    probe("cleanup")
    return m


@pytest.fixture(scope="module")
def m(stack):
    return measure(stack)


def _without_icon(headers: dict) -> dict:
    out = json.loads(json.dumps(headers))
    out.get("view", {}).pop("icon", None)
    return out


def test_the_probe_folder_starts_with_a_full_spec_and_no_icon(m):
    """The control: everything after this is about what the write changed."""
    assert m["setup"]["savepoint"] is True
    spec = m["before"]["full"]["row"]["headers"]
    assert spec["view"]["fields"] == ["cuisine", "time", "serves"]
    assert spec["view"]["value_labels"] == {"cuisine": {"thai": "Thai food"}}
    assert spec["page"] == {"header": ["cuisine", "time"]}
    assert "icon" not in spec["view"]
    assert m["before"]["bare"]["row"] is None
    assert m["before"]["bare"]["mount"] is None
    assert m["dir_before"]["view"]["icon"] is None


def test_setting_an_icon_changes_that_key_and_nothing_else(m):
    assert m["set_full"] == 200
    before, after = m["before"]["full"]["row"], m["after_set"]["full"]["row"]
    assert after["headers"]["view"]["icon"] == "restaurant"
    assert _without_icon(after["headers"]) == before["headers"]
    assert after["body"] == before["body"]
    assert "Not to be lost." in after["body"]


def test_the_mount_reads_the_change_back_and_modified_at_moves(m):
    assert "icon: restaurant" in m["after_set"]["full"]["mount"]
    assert "Not to be lost." in m["after_set"]["full"]["mount"]
    before, after = m["before"]["full"]["row"], m["after_set"]["full"]["row"]
    assert after["modified_at"] > before["modified_at"]


def test_the_page_and_the_tree_are_told_the_icon(m):
    view = m["dir_after_set"]["view"]
    assert view["icon"] == "restaurant"
    assert m["dir_after_set"]["warnings"] == m["dir_before"]["warnings"]
    assert view == {**m["dir_before"]["view"], "icon": "restaurant"}
    assert m["dir_after_set"]["page"] == m["dir_before"]["page"]
    assert m["files_after_set"]["icons"][FULL] == "restaurant"


def test_the_next_savepoint_captures_the_icon(m):
    saved = m["savepoint_1"]
    assert saved["seen"] is True, "git never saw the SQL write through the mount"
    assert saved["made"] is True
    assert f"{FULL}/VIEW.md" in saved["files"]
    assert "icon: restaurant" in saved["text"]


def test_a_folder_with_no_view_gets_one_holding_only_the_icon(m):
    assert m["set_bare"] == 200
    row = m["after_bare"]["bare"]["row"]
    assert row["headers"] == {"view": {"icon": "123"}}
    assert not row["body"]
    # The mount serves the row SQL created as an ordinary file...
    assert "icon:" in m["after_bare"]["bare"]["mount"]
    # ...the page reads it as an icon and nothing else...
    assert m["dir_bare"]["view"]["icon"] == "123"
    assert m["dir_bare"]["warnings"] == []
    assert [e["name"] for g in m["dir_bare"]["groups"] for e in g["entries"]] == [
        "page"
    ]
    # ...and a savepoint holds it.
    assert m["savepoint_2"]["seen"] is True
    assert f"{BARE}/VIEW.md" in m["savepoint_2"]["files"]


def test_an_empty_view_is_a_null_key_and_takes_an_icon_like_a_missing_one(m):
    """`view:` with no value, `view: null` and `view: ~` are all stored as a
    key that is present and null. The page reads that as the default view, so
    the picker must not call it unreadable."""
    for name in EMPTY:
        before = m["before"][name]["row"]
        # The store's behaviour this case exists for. If the key is ever
        # dropped instead, the null branch in the statement is dead.
        assert before["headers"] == {"view": None, "page": {"header": ["when"]}}, name
        assert m["set_empty"][name] == 200, name
        after = m["after_empty"][name]["row"]
        assert after["headers"] == {
            "view": {"icon": "star"},
            "page": {"header": ["when"]},
        }, name
        assert after["body"] == before["body"], name
        assert "Kept." in after["body"]
        assert m["dir_empty"][name]["view"]["icon"] == "star", name
        assert m["dir_empty"][name]["page"] == {"header": ["when"]}, name
        assert m["dir_empty"][name]["warnings"] == [], name
        assert m["clear_empty"][name] == 200, name
        assert m["after_clear_empty"][name]["row"]["headers"] == {
            "view": {},
            "page": {"header": ["when"]},
        }, name


def test_what_is_refused_changes_nothing(m):
    assert m["refusals"] == {
        "view is not a mapping": 409,
        "no such folder": 404,
        "a skills folder": 400,
        "the skills folder itself": 400,
        "outside the wiki": 400,
        "an absolute path": 400,
        "the workspace root": 400,
        "not an icon": 400,
        "markup": 400,
        "a number": 400,
    }
    # Rows, not the mount's text: the mount orders a mapping's keys
    # differently from one read to the next.
    for name in ("full", "bare", "odd"):
        assert m["after_refusals"][name]["row"] == m["after_bare"][name]["row"], name
    # The unreadable view is exactly as its author left it.
    assert m["after_refusals"]["odd"]["row"]["headers"] == {"view": "just some text"}


def test_changing_and_clearing_an_icon_keep_every_other_key(m):
    spec = m["before"]["full"]["row"]
    assert m["set_full_again"] == 200
    changed = m["after_change"]["full"]["row"]
    assert changed["headers"]["view"]["icon"] == "home"
    assert _without_icon(changed["headers"]) == spec["headers"]

    assert m["clear_full"] == 200
    cleared = m["after_clear"]["full"]["row"]
    assert cleared["headers"] == spec["headers"]
    assert cleared["body"] == spec["body"]
    assert "icon:" not in m["after_clear"]["full"]["mount"]

    # Clearing what is not set succeeds and does not touch the row.
    assert m["clear_full_twice"] == 200
    assert m["after_clear_twice"]["full"]["row"] == cleared

    assert m["clear_bare"] == 200
    assert m["after_clear_bare"]["bare"]["row"]["headers"] == {"view": {}}


def test_a_view_the_store_rewrote_still_reads_the_same_and_takes_an_icon(m):
    """A revert writes the savepoint's VIEW.md back through the mount.

    The savepoint holds the file as the mount rendered it, where a nested
    list or mapping is JSON text - so the row comes back with `fields` as a
    string. The view must read as it did (`kbview._unstringified`), and an
    icon set on that row must still leave every other key alone.
    """
    assert m["revert"]["reverted"] is True
    rewritten = m["after_revert"]["full"]["row"]["headers"]
    assert rewritten["view"]["icon"] == "restaurant"
    # The store's behaviour this leans on. If this ever stops being a string,
    # the tolerance in kbview is no longer needed, and this says so.
    assert isinstance(rewritten["view"]["fields"], str), rewritten

    assert isinstance(rewritten["view"]["excerpt"], str), rewritten

    # Every key of the view, not a sample: `excerpt: false` comes back as the
    # text "f", which is truthy unless it is read for what it is.
    assert m["dir_after_revert"]["view"] == {
        **m["dir_before"]["view"],
        "icon": "restaurant",
    }
    assert m["dir_after_revert"]["page"] == m["dir_before"]["page"]
    assert m["dir_after_revert"]["warnings"] == m["dir_before"]["warnings"]

    assert m["set_on_rewritten"] == 200
    after = m["after_set_on_rewritten"]["full"]["row"]["headers"]
    assert after["view"]["icon"] == "star"
    assert _without_icon(after) == _without_icon(rewritten)
    assert m["dir_after_set_on_rewritten"]["view"]["icon"] == "star"
    assert m["dir_after_set_on_rewritten"]["view"] == {
        **m["dir_before"]["view"],
        "icon": "star",
    }
