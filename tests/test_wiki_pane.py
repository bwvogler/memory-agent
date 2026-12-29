"""The left pane is the wiki, and nothing that exists goes unshown for it.

The tree draws `wiki/`'s children at its top level and no `wiki` row, so every
other path in the workspace needs a stated home: the "Outside the wiki" group,
the Skills view, or the agent guide's own button (the amendment in
docs/decisions/0016). ADR 0018's rule is that a listing never hides a file
that exists, and flattening the tree is the kind of change that breaks it
quietly - a top-level page nobody drew a row for. So the split is made in
Python (`kbview.place`, `kbview.tree_files`) and the first test here is the
one the rule rests on: **every listed path is in exactly one place**, for any
top-level name, the awkward ones included.

The page paints from these two lists; no pytest tier runs its JavaScript, and
what it does with them was checked in a browser.
"""

from __future__ import annotations

import asyncio

import pytest

from app import kb, kbview, main

# Top-level names chosen to break a split made by prefix, by case-folding, by
# URL handling or by a plain-object lookup in the page.
AWKWARD = [
    "x" * 300,
    "with spaces",
    " leading",
    "trailing ",
    "50%?#frag",
    "a.b.c",
    ".hidden",
    "caf\u00e9 \u65e5\u672c\u8a9e",
    "__proto__",
    "constructor",
    "wikis",
    "Wiki",
    "WIKI",
    "wiki ",
    " wiki",
    "wiki.md",
    "wiki-old",
    "skills.md",
    "skill",
    "retired-skills.bak",
    "AGENT_GUIDE-old",
    "outside",
    "guide",
]


def _listing() -> list[str]:
    files = [
        "AGENT_GUIDE.md",
        "GUIDE.md",
        "VIEW.md",
        "SKILL.md",
        "notes.md",
        "wiki.md",
        "wiki/GUIDE.md",
        "wiki/VIEW.md",
        "wiki/front.md",
        "wiki/AGENT_GUIDE.md",
        "wiki/recipes/GUIDE.md",
        "wiki/recipes/soup.md",
        "wiki/skills/knots.md",
        "wiki/wiki/nested.md",
        "skills/GUIDE.md",
        "skills/views/SKILL.md",
        "skills/views/references/backfill.md",
        "retired-skills/old-way/SKILL.md",
    ]
    for name in AWKWARD:
        # As a top-level page and as a top-level folder.
        files.append(name if name.endswith(".md") else f"{name}.md")
        files.append(f"{name}/page.md")
        files.append(f"{name}/deeper/AGENT_GUIDE.md")
        # And inside the wiki, where the same name is an ordinary folder.
        files.append(f"wiki/{name}/page.md")
    return sorted(set(files))


def _places(path: str, tree: dict[str, list[str]]) -> list[str]:
    """Every place that claims a path, found independently of `place`."""
    claims = []
    if path in tree["wiki"]:
        claims.append("wiki")
    if path in tree["outside"]:
        claims.append("outside")
    if kbview.in_skills_view(path):
        claims.append("skills")
    if path == "AGENT_GUIDE.md":
        claims.append("guide")
    return claims


def test_every_listed_path_is_in_exactly_one_place():
    files = _listing()
    tree = kbview.tree_files(files)
    assert set(tree) == {"wiki", "outside"}
    for path in files:
        assert len(_places(path, tree)) == 1, (path, _places(path, tree))
        assert _places(path, tree) == [kbview.place(path)]
    # Nothing invented, nothing repeated, and the listing's order kept.
    drawn = tree["wiki"] + tree["outside"]
    assert len(drawn) == len(set(drawn))
    assert set(drawn) <= set(files)
    assert tree["wiki"] == [f for f in files if f in set(tree["wiki"])]
    assert tree["outside"] == [f for f in files if f in set(tree["outside"])]


def test_only_the_wiki_folder_itself_is_the_wiki():
    tree = kbview.tree_files(_listing())
    assert all(p.startswith("wiki/") for p in tree["wiki"])
    assert not any(p.startswith("wiki/") for p in tree["outside"])
    # A folder merely named like it, in any case or with a stray space, a page
    # called `wiki.md`, and a top-level file called `wiki` are all outside.
    for path in (
        "wikis/page.md",
        "Wiki/page.md",
        "wiki /page.md",
        " wiki/page.md",
        "wiki.md",
        "wiki-old/page.md",
    ):
        assert path in tree["outside"], path
    assert kbview.place("wiki") == "outside"
    assert kbview.place("wiki/") == "outside"
    # Inside the wiki a name is only a name.
    for path in (
        "wiki/skills/knots.md",
        "wiki/AGENT_GUIDE.md",
        "wiki/wiki/nested.md",
        "wiki/__proto__/page.md",
    ):
        assert path in tree["wiki"], path


@pytest.mark.parametrize("name", AWKWARD)
def test_an_awkward_top_level_name_is_drawn_outside_the_wiki(name):
    page = name if name.endswith(".md") else f"{name}.md"
    folder = f"{name}/page.md"
    tree = kbview.tree_files(["AGENT_GUIDE.md", page, folder, "wiki/a.md"])
    assert tree == {"wiki": ["wiki/a.md"], "outside": [page, folder]}


def test_the_guide_button_takes_only_the_top_level_agent_guide():
    assert kbview.place("AGENT_GUIDE.md") == "guide"
    for path in ("x/AGENT_GUIDE.md", "agent_guide.md", "AGENT_GUIDE.md.md"):
        assert kbview.place(path) == "outside", path
    # The folder guides and specs at the very top have no row to be reached
    # through, so they are listed like any other file there.
    tree = kbview.tree_files(["GUIDE.md", "VIEW.md", "SKILL.md"])
    assert tree["outside"] == ["GUIDE.md", "VIEW.md", "SKILL.md"]


def test_a_knowledge_base_with_no_wiki_folder_puts_everything_outside():
    files = ["AGENT_GUIDE.md", "notes.md", "plans/trip.md", "skills/views/SKILL.md"]
    assert kbview.tree_files(files) == {
        "wiki": [],
        "outside": ["notes.md", "plans/trip.md"],
    }
    # A top-level markdown file is all there is of `wiki`: still no wiki.
    assert kbview.tree_files(["wiki.md"]) == {"wiki": [], "outside": ["wiki.md"]}
    assert kbview.tree_files([]) == {"wiki": [], "outside": []}


def test_the_files_route_sends_both_lists_and_keeps_every_path(monkeypatch):
    files = _listing()

    async def listing():
        return files

    monkeypatch.setattr(kb, "sql_list_files", listing)
    body = asyncio.run(main.kb_files())
    assert body["files"] == files
    assert body["tree"] == kbview.tree_files(files)
    left_out = set(files) - set(body["tree"]["wiki"]) - set(body["tree"]["outside"])
    assert left_out == {
        f for f in files if kbview.in_skills_view(f) or f == "AGENT_GUIDE.md"
    }
