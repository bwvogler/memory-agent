"""A skill's files are read in the Skills view, and nowhere else.

The file tree and the workspace's own index stopped showing `skills/` and
`retired-skills/` (the amendment in docs/decisions/0018). ADR 0018 says an
index never drops an entry that exists, and the exception is only honest on
one condition: **every file the tree stopped showing is listed in the Skills
view** - on a skill's page (`files`) or under "Other files" (`loose_files`).
That condition is the first thing tested here, against the same listing the
tree is built from, with the awkward shapes included: a directory with no
`SKILL.md`, a name both live and retired, a knowledge-base copy of a built-in
skill, a loose file at the top of either folder.

The rest is what the view is allowed to do with a file. A built-in skill's
files are on the image's disk, so they get one read-only route whose two
arguments both come from a client; and Edit is offered from a flag decided
here, in Python, because no pytest tier runs the page's JavaScript.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from app import agent, evolve, kb, kbview, main

SKILL = """\
---
description: Does the {name} thing.
name: {name}
---

# {name}

Body of {name}.
"""


def _put(root, rel, text="text\n"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _md_under(workspace):
    return sorted(
        p.relative_to(workspace).as_posix()
        for p in workspace.rglob("*.md")
        if p.is_file()
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    """An image with one built-in skill, and a wiki with every awkward shape."""
    image = tmp_path / "image-skills"
    workspace = tmp_path / "memory"
    _put(image, "kb-curator/SKILL.md", SKILL.format(name="kb-curator"))
    _put(image, "kb-curator/references/tigerfs.md", "# TigerFS\n")
    _put(image, "kb-curator/references/directory-views.md", "# Views\n")
    _put(image, "kb-curator/notes.txt", "not markdown\n")

    # The built-in skill's overlay, and a shadowed copy someone made.
    _put(workspace, "skills/kb-curator/LEARNED.md", "## Learned\n\n- a lesson\n")
    _put(workspace, "skills/kb-curator/SKILL.md", SKILL.format(name="kb-curator"))
    # A seeded skill with references.
    _put(workspace, "skills/views/SKILL.md", SKILL.format(name="views"))
    _put(workspace, "skills/views/references/backfill.md", "# Backfill\n")
    _put(workspace, "skills/views/references/layouts.md", "# Layouts\n")
    _put(workspace, "skills/views/LEARNED.md", "## Learned\n")
    # A skill a household made, with a file that is none of the known kinds
    # and a VIEW.md, which no hand edit may touch.
    _put(workspace, "skills/packing/SKILL.md", SKILL.format(name="packing"))
    _put(workspace, "skills/packing/checklist.md", "- [ ] socks\n")
    _put(workspace, "skills/packing/VIEW.md", "---\nview: {}\n---\n")
    # Retired, and a name that is both retired and live again.
    _put(workspace, "retired-skills/old-way/SKILL.md", SKILL.format(name="old-way"))
    _put(workspace, "retired-skills/old-way/references/why.md", "# Why\n")
    _put(workspace, "retired-skills/packing/SKILL.md", SKILL.format(name="packing"))
    # Loose: at the top of each folder, and in a directory that is no skill.
    _put(workspace, "skills/GUIDE.md", "# How skills are written\n")
    _put(workspace, "retired-skills/README.md", "# Retired\n")
    _put(workspace, "skills/half-made/notes.md", "no SKILL.md here\n")
    # Any directory name the store can hold is a skill if it has a SKILL.md.
    for odd in ODD_NAMES:
        _put(workspace, f"skills/{odd}/SKILL.md", SKILL.format(name="odd"))
        _put(workspace, f"skills/{odd}/references/deep.md", "# Deep\n")
    _put(workspace, f"retired-skills/{LONG_NAME}/SKILL.md", "# Retired copy\n")
    # Not the Skills view's at all.
    _put(workspace, "wiki/skills/knots.md", "# Knots\n")
    _put(workspace, "wiki/recipes/soup.md", "# Soup\n")
    _put(workspace, "AGENT_GUIDE.md", "# Guide\n")

    monkeypatch.setattr(agent, "SKILLS_DIR", image)
    monkeypatch.setattr(evolve, "IMAGE_SKILLS_DIR", image)
    monkeypatch.setattr(evolve, "BOOTSTRAP_SKILLS_DIR", tmp_path / "no-bootstrap")
    monkeypatch.setattr(kb, "is_mounted", lambda: True)
    monkeypatch.setattr(kb, "workspace_root", lambda: workspace)
    monkeypatch.setattr(main, "store", None)

    async def listing():
        return _md_under(workspace)

    async def no_history(**_):
        return None

    monkeypatch.setattr(kb, "sql_list_files", listing)
    monkeypatch.setattr(evolve, "skill_history", no_history)
    return image, workspace


def overview(skill=None):
    return asyncio.run(main.skills_overview(skill=skill))


def by_key(files):
    return {(f["tier"], f["file"]): f for f in files}


# Names a reflection cannot make (`evolve._SKILL_NAME`) and the store will
# still hold, because an ordinary turn's Write or a person can make them.
LONG_NAME = "a-very-long-skill-name-" + "x" * 60
ODD_NAMES = (LONG_NAME, " spaced name ", "odd %?#&=+name", "v1.2", "Ünï-cødé")


# --- the condition the ADR 0018 amendment rests on ---------------------------


def test_every_file_the_tree_stopped_showing_is_listed_in_the_skills_view(world):
    """Each path under the two folders is on exactly one page of the view: a
    listed skill's, or "Other files". None is on neither, and none on both -
    a file on two skills' pages would be one of them lying about whose it is."""
    _, workspace = world
    hidden = [p for p in _md_under(workspace) if kbview.in_skills_view(p)]
    assert len(hidden) == 26  # the fixture, so an empty comparison cannot pass
    assert len(LONG_NAME) > 64

    top = overview()
    seen = [f["path"] for f in top["loose_files"]]
    for name in sorted({s["name"] for s in top["skills"]}):
        page = overview(name)
        seen += [f["kb_path"] for f in page["files"] if f["kb_path"]]

    assert sorted(seen) == sorted(hidden)
    assert len(seen) == len(set(seen))


@pytest.mark.parametrize("name", ODD_NAMES)
def test_a_skill_with_an_awkward_name_has_its_files_on_its_own_page(world, name):
    """Over 64 characters, outer whitespace, URL punctuation, a dot: the page
    is asked for by the name exactly as the listing gave it, and holds the
    skill's files. The name was once cut and stripped on the way in, so the
    prefix matched nothing and the page said the skill had no SKILL.md."""
    assert name in {s["name"] for s in overview()["skills"]}
    files = by_key(overview(name)["files"])
    assert files["kb", "SKILL.md"]["kb_path"] == f"skills/{name}/SKILL.md"
    assert files["kb", "SKILL.md"]["inline"] == "instructions"
    assert files["kb", "references/deep.md"]["kind"] == "reference"
    assert not any(name in f["path"] for f in overview()["loose_files"])


def test_the_tree_and_the_root_index_omit_the_two_folders_and_nothing_else(world):
    _, workspace = world
    files = _md_under(workspace)

    split = kbview.tree_files(files)
    tree = split["wiki"] + split["outside"]
    # The agent guide is the other file the tree does not draw: it has its own
    # button in the pane's header (tests/test_wiki_pane.py).
    assert sorted(set(files) - set(tree)) == sorted(
        f
        for f in files
        if f.startswith(("skills/", "retired-skills/")) or f == "AGENT_GUIDE.md"
    )
    # A folder merely named `skills` further down is an ordinary folder.
    assert "wiki/skills/knots.md" in split["wiki"]
    assert "AGENT_GUIDE.md" in files

    dirs = [{"name": n, "path": n} for n in ("retired-skills", "skills", "wiki", "x")]
    assert [d["name"] for d in kbview.listed_dirs("", dirs)] == ["wiki", "x"]
    # Only at the root: `wiki/skills/` is listed by its parent's index.
    nested = [{"name": "skills", "path": "wiki/skills"}]
    assert kbview.listed_dirs("wiki", nested) == nested


def test_the_files_route_keeps_every_path_for_links_and_splits_out_the_tree(world):
    """`files` is what a chat link is checked against, so it stays whole."""
    _, workspace = world
    body = asyncio.run(main.kb_files())
    assert body["files"] == _md_under(workspace)
    assert body["tree"] == kbview.tree_files(body["files"])
    assert "skills/views/SKILL.md" in body["files"]
    drawn = body["tree"]["wiki"] + body["tree"]["outside"]
    assert not any(kbview.in_skills_view(p) for p in drawn)


def test_the_two_modules_name_the_same_two_folders():
    assert evolve.SKILL_FOLDERS == ("skills", evolve.RETIRED_DIR)
    assert kbview.SKILLS_VIEW_DIRS == evolve.SKILL_FOLDERS


# --- what a skill's page is given ---------------------------------------------


def test_a_knowledge_base_skill_lists_its_files_by_kind(world):
    files = overview("views")["files"]
    assert [(f["kind"], f["tier"], f["file"]) for f in files] == [
        ("instructions", "kb", "SKILL.md"),
        ("lessons", "kb", "LEARNED.md"),
        ("reference", "kb", "references/backfill.md"),
        ("reference", "kb", "references/layouts.md"),
    ]
    assert files[0]["kb_path"] == "skills/views/SKILL.md"
    # Its instructions are shown in full; nothing else is.
    assert [f["inline"] for f in files] == ["instructions", None, None, None]
    assert all(f["editable"] for f in files)


def test_the_built_in_skill_is_two_tiers_and_only_the_wiki_half_is_editable(world):
    """`kb-curator`: instructions and references from the image, read-only;
    its lessons file from the wiki, shown in full beneath and editable."""
    files = by_key(overview("kb-curator")["files"])

    assert files["image", "SKILL.md"]["inline"] == "instructions"
    assert files["kb", "LEARNED.md"]["inline"] == "lessons"
    assert files["kb", "LEARNED.md"]["kb_path"] == "skills/kb-curator/LEARNED.md"
    assert {k for k, f in files.items() if f["tier"] == "image"} == {
        ("image", "SKILL.md"),
        ("image", "references/directory-views.md"),
        ("image", "references/tigerfs.md"),
    }
    # A knowledge-base copy of its SKILL.md is shadowed by the image's: it
    # is listed, since it is a file that exists, and it is not the page.
    assert files["kb", "SKILL.md"]["inline"] is None

    for (tier, _), entry in files.items():
        assert entry["editable"] is (tier != "image"), entry
        assert (entry["kb_path"] is None) is (tier == "image"), entry


def test_no_image_file_is_ever_offered_edit(world):
    for name in ("kb-curator", "views", "packing", "old-way"):
        for entry in overview(name)["files"]:
            if entry["tier"] == "image":
                assert entry["editable"] is False
                assert entry["kb_path"] is None


def test_view_md_is_listed_and_not_editable(world):
    """The hand-edit route refuses VIEW.md; the view must not offer it."""
    files = by_key(overview("packing")["files"])
    assert files["kb", "VIEW.md"]["editable"] is False
    assert files["kb", "checklist.md"]["editable"] is True
    assert files["kb", "checklist.md"]["kind"] == "other"


def test_a_retired_skill_reads_from_retired_skills(world):
    page = overview("old-way")
    assert [s["tier"] for s in page["skills"] if s["name"] == "old-way"] == ["retired"]
    files = by_key(page["files"])
    assert files["retired", "SKILL.md"]["kb_path"] == "retired-skills/old-way/SKILL.md"
    assert files["retired", "SKILL.md"]["inline"] == "instructions"
    assert files["retired", "references/why.md"]["kind"] == "reference"


def test_a_name_both_live_and_retired_shows_the_live_instructions(world):
    files = by_key(overview("packing")["files"])
    assert files["kb", "SKILL.md"]["inline"] == "instructions"
    assert files["retired", "SKILL.md"]["inline"] is None
    assert files["retired", "SKILL.md"]["kb_path"] == "retired-skills/packing/SKILL.md"


def test_loose_files_are_what_belongs_to_no_listed_skill(world):
    top = overview()
    assert [f["path"] for f in top["loose_files"]] == [
        "retired-skills/README.md",
        "skills/GUIDE.md",
        "skills/half-made/notes.md",
    ]
    assert "files" not in top
    assert "loose_files" not in overview("views")


def test_a_skill_named_like_another_does_not_take_its_files(world):
    """`skills/view/` must not match `skills/views/...` by prefix."""
    assert overview("view")["files"] == []
    assert evolve.skill_files("views/references", ["skills/views/SKILL.md"]) == []


def test_an_unreadable_listing_is_null_with_a_reason_never_empty(world, monkeypatch):
    async def broken():
        msg = "pool is closed"
        raise RuntimeError(msg)

    monkeypatch.setattr(kb, "sql_list_files", broken)

    page = overview("kb-curator")
    # Not the image's three files alone, which would read as "no lessons".
    assert page["files"] is None
    assert page["files_error"]
    top = overview()
    assert top["loose_files"] is None
    assert top["files_error"]

    assert evolve.skill_files("views", None) is None
    assert evolve.loose_skill_files(None, {"views"}) is None


def test_a_readable_listing_carries_no_error(world):
    assert "files_error" not in overview()
    assert "files_error" not in overview("views")


# --- the one route that reads the image's disk ---------------------------------


def source(skill, file):
    return asyncio.run(main.skill_source(skill=skill, file=file))


def refused(skill, file):
    with pytest.raises(HTTPException) as caught:
        source(skill, file)
    return caught.value.status_code


def test_a_built_in_skills_files_are_served_without_frontmatter(world):
    body = source("kb-curator", "SKILL.md")
    assert body["content"].lstrip().startswith("# kb-curator")
    assert "description:" not in body["content"]
    assert source("kb-curator", "references/tigerfs.md")["content"] == "# TigerFS\n"


def test_the_source_route_refuses_a_path_out_of_the_skill(world, tmp_path):
    image, _ = world
    _put(tmp_path, "secret.md", "the secret\n")
    _put(image, "other-skill/SKILL.md", SKILL.format(name="other-skill"))
    _put(image, "other-skill/private.md", "another skill's\n")

    assert refused("kb-curator", "../../secret.md") == 400
    assert refused("kb-curator", "references/../../../secret.md") == 400
    assert refused("kb-curator", "../other-skill/private.md") == 400
    assert refused("kb-curator", str(tmp_path / "secret.md")) == 400
    assert refused("kb-curator", "/etc/hostname") == 400
    assert refused("kb-curator", "") == 400


def test_the_source_route_refuses_a_symlink_that_leaves_the_skill(world, tmp_path):
    image, _ = world
    _put(tmp_path, "secret.md", "the secret\n")
    (image / "kb-curator" / "leak.md").symlink_to(tmp_path / "secret.md")
    (image / "kb-curator" / "out").symlink_to(tmp_path)
    # A markdown name on something that is not markdown, inside the skill.
    (image / "kb-curator" / "alias.md").symlink_to(image / "kb-curator" / "notes.txt")

    assert refused("kb-curator", "leak.md") == 400
    assert refused("kb-curator", "out/secret.md") == 400
    assert refused("kb-curator", "alias.md") == 400
    # And the listing does not offer what the route would refuse.
    listed = {
        f["file"] for f in overview("kb-curator")["files"] if f["tier"] == "image"
    }
    assert "leak.md" not in listed
    assert "out/secret.md" not in listed


def test_the_source_route_serves_markdown_only(world):
    assert refused("kb-curator", "notes.txt") == 400
    listed = {f["file"] for f in overview("kb-curator")["files"]}
    assert "notes.txt" not in listed


def test_the_source_route_knows_only_image_skills(world):
    """A knowledge-base skill is read by path through the wiki's routes; a
    name is never joined into a path before it has matched a real directory."""
    _, workspace = world
    assert refused("views", "SKILL.md") == 404
    assert refused("old-way", "SKILL.md") == 404
    assert refused("no-such-skill", "SKILL.md") == 404
    assert refused("", "SKILL.md") == 404
    assert refused("..", "kb-curator/SKILL.md") == 404
    assert refused(".", "kb-curator/SKILL.md") == 404
    assert refused("kb-curator/references", "tigerfs.md") == 404
    assert refused(str(workspace / "skills" / "views"), "SKILL.md") == 404
    assert refused("kb-curator", "missing.md") == 404


def test_a_directory_without_skill_md_is_not_an_image_skill(world):
    image, _ = world
    _put(image, "drafts/notes.md", "not a skill\n")
    assert refused("drafts", "notes.md") == 404


def test_the_source_route_is_size_capped(world, monkeypatch):
    image, _ = world
    _put(image, "kb-curator/references/huge.md", "x" * 2048)
    monkeypatch.setattr(evolve, "MAX_IMAGE_SKILL_FILE_BYTES", 1024)
    assert refused("kb-curator", "references/huge.md") == 413
    assert source("kb-curator", "references/tigerfs.md")["content"]


def test_the_shipped_built_in_skill_is_readable_through_the_route():
    """Against the real image directory, not a fixture: the page for
    `kb-curator` is the only place its instructions can be read."""
    for skill in sorted(p.parent.name for p in agent.SKILLS_DIR.glob("*/SKILL.md")):
        files = evolve.skill_files(skill, [])
        assert files
        assert files[0]["kind"] == "instructions"
        for entry in files:
            body, why = evolve.read_image_skill_file(skill, entry["file"])
            assert body is not None, (skill, entry["file"], why)
            assert body.strip()
