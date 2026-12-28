"""The self-modification remit.

`evolve.check_edit` is the whole policy: everything a reflection turn is
allowed to do to its own instructions. It is enforced in a hook rather than an
instruction because ADR 0007 records two rules the model agreed with and broke
anyway, and this is the worst place to rely on a promise - a bad self-edit
damages every later turn, silently.

There are two bounds. The wide one (`evolvable_skill_edit`) lets a reflection
rewrite or create a skill and holds on only to what keeps it a skill. The
narrow one (`bounded_skill_edit`) is what every skill had before each change
could be undone on its own, and is still the rule for the `reflect` skill and
for overlays.

So the refusals below are not paranoia, they are the specification. The
allowances matter just as much: a remit so tight that nothing useful fits
produces a reflection loop that can only ever fail, which teaches nothing and
wastes a turn every time a signal arrives.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app import evolve

SKILL = """\
---
name: lint
description: >
  Check the wiki for defects.
---

# Linting the wiki

Read every page and look for contradictions.

## Checks

- Undated claims.
"""


def refuse(current: str, proposed: str) -> str | None:
    return evolve.bounded_skill_edit(current, proposed)


# --- allowed ---------------------------------------------------------------


def test_rewriting_the_description_is_allowed():
    """The whole point: a skill that under-triggers is broken here."""
    proposed = SKILL.replace(
        "  Check the wiki for defects.",
        '  Check the wiki for defects. Triggers include "lint the wiki".',
    )
    assert refuse(SKILL, proposed) is None


def test_adding_a_learned_section_is_allowed():
    proposed = SKILL + "\n## Learned\n\n- 2026-08-13: dated claims matter.\n"
    assert refuse(SKILL, proposed) is None


def test_appending_to_an_existing_learned_section_is_allowed():
    current = SKILL + "\n## Learned\n\n- 2026-08-13: one thing.\n"
    proposed = current + "- 2026-08-14: another thing.\n"
    assert refuse(current, proposed) is None


def test_both_at_once_is_allowed():
    proposed = SKILL.replace("Check the wiki", "Check the whole wiki")
    proposed += "\n## Learned\n\n- 2026-08-13: something.\n"
    assert refuse(SKILL, proposed) is None


def test_a_trailing_newline_difference_is_not_an_edit():
    """The store normalises this. Treating it as tampering would refuse every
    write - see ADR 0007 on the false `Write verification failed`."""
    proposed = SKILL.replace("Check the wiki", "Check the whole wiki").rstrip("\n")
    assert refuse(SKILL, proposed) is None


# --- refused ---------------------------------------------------------------


def test_editing_the_body_is_refused():
    proposed = SKILL.replace(
        "Read every page and look for contradictions.",
        "Read every page carefully and look for contradictions.",
    )
    assert "byte-identical" in (refuse(SKILL, proposed) or "")


def test_deleting_body_content_is_refused():
    proposed = SKILL.replace("- Undated claims.\n", "")
    assert refuse(SKILL, proposed) is not None


def test_rewriting_an_existing_learned_entry_is_refused():
    """Append-only is what makes the section auditable and non-destructive."""
    current = SKILL + "\n## Learned\n\n- 2026-08-13: one thing.\n"
    proposed = SKILL + "\n## Learned\n\n- 2026-08-13: one thing, revised.\n"
    assert "append-only" in (refuse(current, proposed) or "")


def test_deleting_a_learned_entry_is_refused():
    current = SKILL + "\n## Learned\n\n- a\n- b\n"
    proposed = SKILL + "\n## Learned\n\n- a\n"
    assert "append-only" in (refuse(current, proposed) or "")


def test_renaming_the_skill_is_refused():
    """`name` is the identity other things reference. Only description moves."""
    proposed = SKILL.replace("name: lint", "name: linter")
    assert "may not be changed" in (refuse(SKILL, proposed) or "")


def test_adding_a_frontmatter_field_is_refused():
    proposed = SKILL.replace("name: lint", "name: lint\nallowed-tools: Bash")
    assert "added, removed or reordered" in (refuse(SKILL, proposed) or "")


def test_dropping_the_frontmatter_entirely_is_refused():
    assert "frontmatter" in (refuse(SKILL, "# Linting the wiki\n") or "")


def test_replacing_the_whole_file_is_refused():
    assert refuse(SKILL, "---\nname: lint\ndescription: x\n---\n\n# New\n") is not None


def test_a_no_op_write_is_refused():
    """Not a safety property - it keeps the evolution log honest, and stops a
    reflection turn 'succeeding' without having done anything."""
    assert "changes nothing" in (refuse(SKILL, SKILL) or "")


def test_smuggling_a_body_edit_under_a_learned_heading_is_refused():
    """The obvious way around an append-only rule: move the heading up so the
    text you want to rewrite falls inside the appendable region."""
    proposed = SKILL.replace(
        "# Linting the wiki",
        "# Linting the wiki\n\n## Learned",
    )
    assert refuse(SKILL, proposed) is not None


# --- the wide bound: rewriting and creating ---------------------------------
#
# Allowed because each change is now recorded, shown and undone on its own
# (tests/test_skill_changes.py). What is left to refuse is whatever would make
# the result unreachable, unevolvable or expensive on every later turn.

STORED = """\
---
description: Check the wiki for defects.
name: lint
---

# Linting the wiki

Read every page and look for contradictions.
"""


def wide(current: str | None, proposed: str, skill: str = "lint") -> str | None:
    return evolve.evolvable_skill_edit(current, proposed, skill)


def test_rewriting_the_instructions_is_allowed():
    proposed = SKILL.replace(
        "Read every page and look for contradictions.",
        "Read the pages changed this week, then their neighbours.",
    )
    assert wide(SKILL, proposed) is None


def test_folding_lessons_into_the_instructions_is_allowed():
    """The narrow bound could only ever add to `## Learned`. Absorbing an
    entry into the body and dropping it is the point of the wide one."""
    learned = SKILL + "\n## Learned\n\n- Date every claim.\n"
    folded = SKILL.replace("- Undated claims.", "- Undated claims: date each one.")
    assert wide(learned, folded) is None


def test_the_stored_key_order_is_as_good_as_the_shipped_one():
    """The store sorts frontmatter keys. A bound that compared order would
    refuse every skill the moment it had been saved once."""
    assert wide(STORED, STORED.replace("defects", "defects and gaps")) is None
    assert wide(SKILL, STORED.replace("Read every", "Read each")) is None


def test_creating_a_skill_is_allowed():
    assert wide(None, SKILL) is None


@pytest.mark.parametrize("name", ["X", "Has Space", "../up", "-lead", "a" * 42])
def test_a_new_skill_needs_a_usable_name(name):
    proposed = SKILL.replace("name: lint", f"name: {name}")
    assert "not a usable skill name" in (wide(None, proposed, name) or "")


def test_the_name_must_be_the_directory():
    """`name` is how the skill is listed and attributed. A file claiming to be
    another skill would have its failures counted against that one."""
    assert "must be `lint`" in (
        wide(SKILL, SKILL.replace("name: lint", "name: x")) or ""
    )
    assert "must be `new`" in (wide(None, SKILL, "new") or "")


def test_a_third_frontmatter_key_is_refused():
    proposed = SKILL.replace("name: lint", "name: lint\nallowed-tools: Bash")
    assert "exactly two frontmatter keys" in (wide(SKILL, proposed) or "")


def test_a_skill_without_frontmatter_is_refused():
    assert "frontmatter" in (wide(SKILL, "# Just a page\n") or "")
    assert "frontmatter" in (wide(None, "---\nname: lint\n") or "")


def test_an_empty_description_is_refused():
    """A skill with no description is left out of the listing, so it would be
    written, logged, and never once reached."""
    proposed = SKILL.replace("  Check the wiki for defects.\n", "")
    assert "description is empty" in (wide(SKILL, proposed) or "")


def test_an_overlong_description_is_refused():
    proposed = SKILL.replace("Check the wiki", "x" * evolve.MAX_SKILL_DESCRIPTION_CHARS)
    assert "the limit is" in (wide(SKILL, proposed) or "")


def test_a_description_and_nothing_else_is_refused():
    head = SKILL.split("# Linting", maxsplit=1)[0]
    assert "no instructions" in (wide(SKILL, head) or "")


def test_overlong_instructions_name_where_the_detail_goes():
    proposed = SKILL + "x" * evolve.MAX_SKILL_BODY_CHARS
    assert "references/" in (wide(SKILL, proposed) or "")


def test_invisible_characters_are_refused():
    """Text that reads one way in the diff a person is shown and another to
    the model that loads the skill."""
    assert "control characters" in (wide(SKILL, SKILL + "do\u200b this\n") or "")
    assert "control characters" in (wide(None, SKILL + "\u202e\n") or "")
    assert "control characters" in (
        evolve.bounded_reference_edit(None, "a\u2066b\n") or ""
    )


def test_a_wide_no_op_is_refused():
    assert "changes nothing" in (wide(SKILL, SKILL) or "")
    assert "changes nothing" in (wide(SKILL, SKILL.rstrip("\n") + "\n\n") or "")


def test_a_reference_is_bounded_only_by_size_and_substance():
    assert evolve.bounded_reference_edit(None, "# Checks\n") is None
    assert evolve.bounded_reference_edit("# Checks\n", "# Checks\n\nMore.\n") is None
    assert "empty" in (evolve.bounded_reference_edit(None, " \n") or "")
    assert "changes nothing" in (evolve.bounded_reference_edit("a\n", "a\n") or "")
    big = "x" * (evolve.MAX_REFERENCE_CHARS + 1)
    assert "Split it" in (evolve.bounded_reference_edit(None, big) or "")


def test_a_rewrite_is_described_as_a_rewrite():
    path = Path("/kb/skills/lint/SKILL.md")
    learned = SKILL + "\n## Learned\n\n- Date every claim.\n"
    folded = SKILL.replace("- Undated claims.", "- Undated claims: date each one.")
    change = evolve.describe_edit(learned, folded, path)
    assert (change.described, change.rewrote, change.learned) == (False, True, 0)
    assert change.summary() == "lint: rewrote its instructions"


def test_a_cut_off_write_is_told_from_one_the_store_reformatted():
    """A pause re-checks each edit. Under the wide bound a truncated skill is
    still a valid skill, so the only thing that catches it is what was sent."""
    assert evolve.landed_whole(SKILL, STORED + "\n") is False  # different body
    stored = SKILL.replace(
        "name: lint\ndescription: >\n  Check the wiki for defects.\n",
        "description: Check the wiki for defects.\nname: lint\n",
    )
    assert evolve.landed_whole(SKILL, stored + "\n") is True
    assert evolve.landed_whole(SKILL, SKILL[: len(SKILL) - 20]) is False


# --- the overlay for a skill that ships in the image ------------------------
#
# An image skill's text is code, so its lessons live beside it in the KB. Same
# append-only promise, different file, and no frontmatter to argue about.

OVERLAY = """\
# What curating taught us

kb-curator ships in the image, so its lessons live here.

## Learned
"""


def refuse_overlay(current: str, proposed: str) -> str | None:
    return evolve.bounded_overlay_edit(current, proposed)


def test_appending_to_an_overlay_is_allowed():
    assert refuse_overlay(OVERLAY, OVERLAY + "\n- 2026-08-13: a thing.\n") is None


def test_editing_the_overlay_header_is_refused():
    """The header explains what the file is and who may write it. It is as
    load-bearing as a skill body, and just as out of reach."""
    proposed = OVERLAY.replace("lessons live here", "lessons used to live here")
    assert "byte-identical" in (refuse_overlay(OVERLAY, proposed) or "")


def test_rewriting_an_overlay_entry_is_refused():
    current = OVERLAY + "\n- 2026-08-13: one thing.\n"
    proposed = OVERLAY + "\n- 2026-08-13: one thing, revised.\n"
    assert "append-only" in (refuse_overlay(current, proposed) or "")


def test_deleting_an_overlay_entry_is_refused():
    current = OVERLAY + "\n- a\n- b\n"
    assert "append-only" in (refuse_overlay(current, OVERLAY + "\n- a\n") or "")


def test_an_overlay_may_not_become_a_skill():
    """A frontmatter block would make it routable, and a routable overlay is a
    second skill competing with the one it belongs to."""
    proposed = "---\nname: kb-curator\ndescription: x\n---\n\n" + OVERLAY
    assert "data file" in (refuse_overlay(OVERLAY, proposed) or "")


def test_a_no_op_overlay_write_is_refused():
    assert "changes nothing" in (refuse_overlay(OVERLAY, OVERLAY) or "")


# --- which files are reachable at all --------------------------------------


def test_only_kb_skill_files_are_writable(monkeypatch, tmp_path):
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    skills = tmp_path / "skills" / "lint"
    skills.mkdir(parents=True)

    assert evolve.mutable_skill_path(str(skills / "SKILL.md")) is not None
    assert evolve.mutable_skill_path(str(skills / evolve.OVERLAY_FILE)) is not None
    # Reference material beside a skill is part of it - markdown, one level.
    assert evolve.mutable_skill_path(str(skills / "references" / "x.md")) is not None
    assert evolve.mutable_skill_path(str(skills / "references" / "x.sh")) is None
    assert evolve.mutable_skill_path(str(skills / "references" / "a" / "x.md")) is None
    # Exactly one depth: a SKILL.md nested anywhere else is not a skill.
    assert evolve.mutable_skill_path(str(skills / "references" / "SKILL.md")) is None
    assert evolve.mutable_skill_path(str(tmp_path / "skills" / "SKILL.md")) is None
    # The conventions document and the seeding state are not skills either.
    assert evolve.mutable_skill_path(str(tmp_path / "skills" / "GUIDE.md")) is None
    assert evolve.mutable_skill_path(str(skills / "notes.md")) is None
    # The human's schema document.
    assert evolve.mutable_skill_path(str(tmp_path / "AGENT_GUIDE.md")) is None
    # Wiki content is not reflection's business.
    assert evolve.mutable_skill_path(str(tmp_path / "wiki" / "SKILL.md")) is None
    # ...and neither is a LEARNED.md that happens to be filed somewhere else.
    assert evolve.mutable_skill_path(str(tmp_path / "wiki" / "LEARNED.md")) is None


def test_image_skills_are_out_of_reach(monkeypatch, tmp_path):
    """Skills shipped in the image are code: reviewed and deployed atomically.
    An edit there would also vanish on the next deploy, silently. The overlay
    is the way in, and it is in the knowledge base, not next to the image."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    assert evolve.mutable_skill_path("/srv/skills/kb-curator/SKILL.md") is None
    assert evolve.mutable_skill_path("/srv/skills/kb-curator/LEARNED.md") is None


def test_traversal_out_of_the_skills_dir_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    assert evolve.mutable_skill_path(f"{tmp_path}/skills/../../etc/SKILL.md") is None


# --- the hook --------------------------------------------------------------


class _Turn:
    def __init__(self):
        self.evolved = []
        self.guard_denials = []
        self.guide_gap_filed = False
        self.skill_before: dict[str, str | None] = {}


def _run(guard, tool: str, tool_input: dict) -> dict:
    return asyncio.run(guard({"tool_name": tool, "tool_input": tool_input}, None, None))


def test_the_hook_records_what_it_allows(monkeypatch, tmp_path):
    """The evolution log and the immune memory are both built from this."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    path = tmp_path / "skills" / "lint" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(SKILL, encoding="utf-8")

    turn = _Turn()
    guard = evolve.write_guard_for(turn)
    proposed = SKILL.replace("Check the wiki", "Check the whole wiki")
    proposed += "\n## Learned\n\n- 2026-08-13: a thing.\n"

    assert _run(guard, "Write", {"file_path": str(path), "content": proposed}) == {}
    assert len(turn.evolved) == 1
    change = turn.evolved[0]
    assert change.skill == "lint"
    assert change.described is True
    assert change.learned == 1
    assert "rewrote description" in change.summary()


def test_the_hook_records_an_overlay_append(monkeypatch, tmp_path):
    """The skill name comes from the directory, so the log, the merge and the
    consolidation bead need to know nothing about which shape this was."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    path = tmp_path / "skills" / "kb-curator" / evolve.OVERLAY_FILE
    path.parent.mkdir(parents=True)
    path.write_text(OVERLAY, encoding="utf-8")

    turn = _Turn()
    guard = evolve.write_guard_for(turn)
    proposed = OVERLAY + "\n- 2026-08-13: a thing.\n"

    assert _run(guard, "Write", {"file_path": str(path), "content": proposed}) == {}
    change = turn.evolved[0]
    assert change.skill == "kb-curator"
    assert change.described is False
    assert change.learned == 1


def test_refusing_an_image_write_names_the_overlay(monkeypatch, tmp_path):
    """A bare denial is what drove the agent into inventing a shell workaround
    the last time (ADR 0007). The refusal must say where the lesson does go."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    guard = evolve.write_guard_for(_Turn())
    out = _run(
        guard,
        "Write",
        {"file_path": "/srv/skills/kb-curator/SKILL.md", "content": SKILL},
    )
    assert evolve.OVERLAY_FILE in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_the_hook_refuses_edit_and_says_what_to_use(monkeypatch, tmp_path):
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    guard = evolve.write_guard_for(_Turn())
    out = _run(guard, "Edit", {"file_path": "x", "old_string": "a", "new_string": "b"})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Write" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_refusals_are_recorded_as_ours(monkeypatch, tmp_path):
    """Reflection runs with a deliberately narrow surface, so it hits refusals
    routinely. Each one must not become a bead claiming a deployment defect."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    turn = _Turn()
    guard = evolve.write_guard_for(turn)
    _run(guard, "Edit", {"file_path": "x"})
    _run(
        guard, "Write", {"file_path": str(tmp_path / "AGENT_GUIDE.md"), "content": "x"}
    )
    assert turn.guard_denials == ["Edit", "Write"]


def test_the_hook_refuses_a_write_outside_the_remit(monkeypatch, tmp_path):
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    guard = evolve.write_guard_for(_Turn())
    out = _run(
        guard,
        "Write",
        {"file_path": str(tmp_path / "AGENT_GUIDE.md"), "content": "anything"},
    )
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "file a task" in reason.lower()


def _write(guard, path, content) -> dict:
    return _run(guard, "Write", {"file_path": str(path), "content": content})


def _reason(out: dict) -> str:
    return out["hookSpecificOutput"]["permissionDecisionReason"]


def test_the_hook_lets_a_reflection_create_a_skill(monkeypatch, tmp_path):
    """A new skill was a human's decision until each change could be undone
    on its own. The record must say it was created, not rewritten."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    (tmp_path / "skills").mkdir(parents=True)
    turn = _Turn()
    path = tmp_path / "skills" / "new" / "SKILL.md"
    created = SKILL.replace("name: lint", "name: new")

    assert _write(evolve.write_guard_for(turn), path, created) == {}
    (change,) = turn.evolved
    assert (change.skill, change.created) == ("new", True)
    assert change.summary() == "new: created the skill"
    assert turn.skill_before == {str(path): None}


def test_a_new_skill_may_not_hide_behind_one_the_app_ships(monkeypatch, tmp_path):
    """agent._skill_dirs lets the image copy win, so a knowledge-base skill of
    the same name is a skill nothing can ever reach."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    image = tmp_path / "image-skills"
    (image / "kb-curator").mkdir(parents=True)
    monkeypatch.setattr(evolve, "IMAGE_SKILLS_DIR", image)
    (tmp_path / "skills").mkdir()
    out = _write(
        evolve.write_guard_for(_Turn()),
        tmp_path / "skills" / "kb-curator" / "SKILL.md",
        SKILL.replace("name: lint", "name: kb-curator"),
    )
    assert evolve.OVERLAY_FILE in _reason(out)


def test_the_number_of_skills_is_bounded(monkeypatch, tmp_path):
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(evolve, "MAX_KB_SKILLS", 1)
    existing = tmp_path / "skills" / "lint" / "SKILL.md"
    existing.parent.mkdir(parents=True)
    existing.write_text(SKILL, encoding="utf-8")
    out = _write(
        evolve.write_guard_for(_Turn()),
        tmp_path / "skills" / "new" / "SKILL.md",
        SKILL.replace("name: lint", "name: new"),
    )
    assert "already holds 1 skills" in _reason(out)


def test_one_reflection_changes_one_skill(monkeypatch, tmp_path):
    """The undo is per skill and so is the card. A reflection that rewrote
    three skills would be three changes read as one."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    for name in ("lint", "ingest"):
        path = tmp_path / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(SKILL.replace("name: lint", f"name: {name}"), encoding="utf-8")
    turn = _Turn()
    guard = evolve.write_guard_for(turn)

    first = tmp_path / "skills" / "lint" / "SKILL.md"
    assert _write(guard, first, SKILL.replace("Check the", "Check all the")) == {}
    out = _write(
        guard,
        tmp_path / "skills" / "ingest" / "SKILL.md",
        SKILL.replace("name: lint", "name: ingest").replace("Check", "Recheck"),
    )
    assert "One skill per reflection" in _reason(out)
    assert turn.guard_denials == ["Write"]
    # The same skill again, and a reference beside it, are still that skill.
    ref = tmp_path / "skills" / "lint" / "references" / "checks.md"
    assert _write(guard, ref, "# Checks\n\n- Undated claims.\n") == {}
    assert turn.evolved[-1].summary() == "lint: added references/checks.md"


def test_a_reference_needs_a_skill_to_belong_to(monkeypatch, tmp_path):
    """kb-curator's knowledge-base directory holds only its overlay; a
    references/ there would be read by nothing."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    (tmp_path / "skills" / "kb-curator").mkdir(parents=True)
    out = _write(
        evolve.write_guard_for(_Turn()),
        tmp_path / "skills" / "kb-curator" / "references" / "x.md",
        "# X\n",
    )
    assert "Write the skill first" in _reason(out)


def test_the_reflect_skill_keeps_the_narrow_bound(monkeypatch, tmp_path):
    """The procedure for changing skills is the one skill a reflection may
    not rewrite; it can still be described and appended to."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    reflect = SKILL.replace("name: lint", "name: reflect")
    path = tmp_path / "skills" / "reflect" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(reflect, encoding="utf-8")
    guard = evolve.write_guard_for(_Turn())

    rewritten = reflect.replace("Read every page", "Skim a few pages")
    assert "byte-identical" in _reason(_write(guard, path, rewritten))
    described = reflect.replace("Check the wiki", "Check the whole wiki")
    assert _write(guard, path, described) == {}


def test_reading_is_untouched(monkeypatch, tmp_path):
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    guard = evolve.write_guard_for(_Turn())
    assert _run(guard, "Read", {"file_path": "/anything"}) == {}
    assert _run(guard, "Bash", {"command": "bd ready --json"}) == {}


def test_a_broken_guard_does_not_break_the_turn():
    guard = evolve.write_guard_for(_Turn())
    assert asyncio.run(guard({}, None, None)) == {}


# --- the visible record ----------------------------------------------------


def test_the_skill_log_is_rows_newest_first(monkeypatch, tmp_path, skill_log):
    """The log is a table now; nothing is written into the wiki for it."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    change = evolve.Change("lint", "/kb/skills/lint/SKILL.md", True, 0)

    asyncio.run(evolve.log_changes([change], "reflect-aaa", "signal kb-1"))
    asyncio.run(evolve.log_changes([change], "reflect-bbb", "manual"))

    listed = asyncio.run(evolve.kb.list_skill_log())
    assert listed is not None
    assert [r["savepoint"] for r in listed["rows"]] == ["reflect-bbb", "reflect-aaa"]
    first = listed["rows"][0]
    assert (first["kind"], first["skill"], first["trigger"]) == (
        "change",
        "lint",
        "manual",
    )
    assert first["summary"] == "lint: rewrote description"
    assert not (tmp_path / evolve.EVOLUTION_LOG).exists()


def test_nothing_is_logged_when_nothing_changed(skill_log):
    asyncio.run(evolve.log_changes([], "reflect-aaa", "manual"))
    assert skill_log.rows == []


def test_one_row_per_skill_however_many_files_changed(skill_log):
    """A reflection that rewrote a skill and added a reference changed one
    skill: one row, saying both."""
    changes = [
        evolve.Change("lint", "/kb/skills/lint/SKILL.md", True, 0),
        evolve.Change(
            "lint", "/kb/skills/lint/references/x.md", False, 0, created=True
        ),
    ]
    asyncio.run(evolve.log_changes(changes, "reflect-aaa", "manual"))
    (row,) = skill_log.rows
    assert row["summary"] == "lint: rewrote description and added references/x.md"


def test_a_log_that_cannot_be_written_does_not_raise(skill_log):
    skill_log.fail = True
    change = evolve.Change("lint", "/kb/skills/lint/SKILL.md", True, 0)
    asyncio.run(evolve.log_changes([change], "reflect-aaa", "manual"))
    asyncio.run(evolve.log_undo({"id": "c1", "skill": "lint"}, "Brian"))


def test_repeated_edits_to_one_skill_collapse_to_their_net_effect():
    """Observed live: a reflection turn wrote the same file twice - once, then
    again after the store's re-serialisation changed how it read back. Both
    writes were permitted and it was one net change, but the log said two."""
    a = evolve.Change("probe", "/kb/skills/probe/SKILL.md", True, 1)
    b = evolve.Change("probe", "/kb/skills/probe/SKILL.md", True, 1)
    other = evolve.Change("lint", "/kb/skills/lint/SKILL.md", False, 2)

    merged = evolve.merge([a, b, other])
    assert len(merged) == 2
    probe = next(c for c in merged if c.skill == "probe")
    assert probe.described is True
    assert probe.learned == 2  # entries do accumulate; the file does not


# --- keeping ## Learned prunable -------------------------------------------


class _FakeBd:
    """Records bd calls so the escalation policy can be asserted without bd."""

    def __init__(self, beads=None):
        self.beads = beads if beads is not None else []
        self.created, self.notes, self.priorities = [], [], []

    async def list_beads(self, user_slug, label=None):
        return self.beads

    async def create_bead(
        self,
        user_slug,
        title,
        description="",
        priority=2,
        labels=(),
        status=None,
        issue_type="task",
    ):
        self.created.append((title, priority, description))
        return "kb-new"

    async def note_bead(self, user_slug, bead_id, text):
        self.notes.append((bead_id, text))
        return True

    async def set_priority(self, user_slug, bead_id, priority):
        self.priorities.append((bead_id, priority))
        return True


def _patch_bd(monkeypatch, fake):
    for name in ("list_beads", "create_bead", "note_bead", "set_priority"):
        monkeypatch.setattr(evolve.kb, name, getattr(fake, name))


def _learned_change(skill="lint", n=1):
    return evolve.Change(skill, f"/kb/skills/{skill}/SKILL.md", False, n)


def test_appending_a_lesson_asks_for_it_to_be_folded_back_in(monkeypatch):
    """Append-only means the section can only grow, and it loads with the skill
    every time. Something has to ask for it to be pruned."""
    fake = _FakeBd()
    _patch_bd(monkeypatch, fake)

    asyncio.run(evolve.request_consolidation("u", [_learned_change()]))

    assert len(fake.created) == 1
    title, priority, body = fake.created[0]
    assert title == evolve.consolidation_title("lint")
    assert priority == evolve.FIRST_PRIORITY
    # The bead is the only context a future turn gets - it must say why
    # this is filed as work rather than left for a later reflection.
    assert "nothing makes it" in body
    assert "read-modify-write" in body


def test_a_description_only_change_asks_for_nothing():
    """Nothing accumulated, so nothing to prune."""
    fake = _FakeBd()
    asyncio.run(
        evolve.request_consolidation("u", [evolve.Change("lint", "p", True, 0)])
    )
    assert fake.created == []


def test_more_lessons_escalate_one_bead_rather_than_filing_more(monkeypatch):
    """Five lessons in one skill is one job that got more urgent, not five
    jobs. Filing per lesson would recreate the scrolling list beads replaced."""
    fake = _FakeBd(
        [
            {
                "id": "kb-abc",
                "title": evolve.consolidation_title("lint"),
                "status": "open",
                "priority": 3,
            },
        ]
    )
    _patch_bd(monkeypatch, fake)

    asyncio.run(evolve.request_consolidation("u", [_learned_change(n=2)]))

    assert fake.created == []
    assert fake.priorities == [("kb-abc", 2)]
    assert "2 new entries" in fake.notes[0][1]


def test_escalation_stops_at_the_top(monkeypatch):
    fake = _FakeBd(
        [
            {
                "id": "kb-abc",
                "title": evolve.consolidation_title("lint"),
                "status": "open",
                "priority": evolve.MOST_URGENT,
            },
        ]
    )
    _patch_bd(monkeypatch, fake)
    asyncio.run(evolve.request_consolidation("u", [_learned_change()]))
    assert fake.priorities == []
    assert fake.notes  # still says the section grew


def test_a_closed_bead_does_not_suppress_a_new_one(monkeypatch):
    """Consolidation done once does not mean it never needs doing again."""
    fake = _FakeBd(
        [
            {
                "id": "kb-old",
                "title": evolve.consolidation_title("lint"),
                "status": "closed",
                "priority": 3,
            },
        ]
    )
    _patch_bd(monkeypatch, fake)
    asyncio.run(evolve.request_consolidation("u", [_learned_change()]))
    assert len(fake.created) == 1


def _overlay_change(skill="kb-curator", n=1):
    return evolve.Change(skill, f"/kb/skills/{skill}/{evolve.OVERLAY_FILE}", False, n)


def test_an_overlay_asks_to_be_pruned_not_folded_in(monkeypatch):
    """There is no body to fold into: the skill ships in the image. The bead
    has to say so, or a future turn will try and be refused."""
    fake = _FakeBd()
    _patch_bd(monkeypatch, fake)

    asyncio.run(evolve.request_consolidation("u", [_overlay_change()]))

    title, priority, body = fake.created[0]
    assert title == evolve.consolidation_title("kb-curator", overlay=True)
    assert title != evolve.consolidation_title("kb-curator")
    assert priority == evolve.FIRST_PRIORITY
    assert "ships in the image" in body
    # The escape hatch for a lesson that has outgrown the overlay.
    assert "skills/kb-curator/SKILL.md" in body


def test_the_two_shapes_do_not_share_a_bead(monkeypatch):
    """Same directory name, genuinely different jobs. One escalating bead each,
    rather than two rows in the ledger that read identically."""
    fake = _FakeBd()
    _patch_bd(monkeypatch, fake)

    asyncio.run(
        evolve.request_consolidation(
            "u", [_learned_change("probe"), _overlay_change("probe")]
        )
    )

    assert len({title for title, _, _ in fake.created}) == 2


def test_an_unreachable_ledger_does_not_break_reflection(monkeypatch):
    fake = _FakeBd()
    _patch_bd(monkeypatch, fake)
    monkeypatch.setattr(evolve.kb, "list_beads", lambda *a, **k: _none())
    asyncio.run(evolve.request_consolidation("u", [_learned_change()]))
    assert fake.created == []


async def _none():
    return None


# --- the finding that is not skill-shaped -----------------------------------
#
# The denial text has always said "file a bead describing it instead". Nothing
# checked that one was ever filed, and a real reflection turn showed why that
# matters: it found a pattern no skill could own, said so in its reply, and
# stopped. The reply is not durable; a bead is.


class _Ledger:
    """A stand-in bd, recording what the guard asked it to do."""

    def __init__(self, existing=None):
        self.existing = existing or []
        self.created = []
        self.notes = []
        self.priorities = []

    def install(self, monkeypatch):
        async def list_beads(user_slug, label=None):
            return [b for b in self.existing if b.get("label") == label]

        async def create_bead(user_slug, title, **kwargs):
            self.created.append((title, kwargs))
            return "kb-new"

        async def note_bead(user_slug, bead_id, text):
            self.notes.append((bead_id, text))
            return True

        async def set_priority(user_slug, bead_id, priority):
            self.priorities.append((bead_id, priority))
            return True

        monkeypatch.setattr(evolve.kb, "list_beads", list_beads)
        monkeypatch.setattr(evolve.kb, "create_bead", create_bead)
        monkeypatch.setattr(evolve.kb, "note_bead", note_bead)
        monkeypatch.setattr(evolve.kb, "set_priority", set_priority)
        return self


def test_reaching_for_the_agent_guide_files_the_finding(monkeypatch, tmp_path):
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    ledger = _Ledger().install(monkeypatch)

    turn = _Turn()
    guard = evolve.write_guard_for(turn, "dev_localhost")
    out = _run(
        guard,
        "Write",
        {
            "file_path": str(tmp_path / "AGENT_GUIDE.md"),
            "content": "Always use Write for KB files, never a shell command.",
        },
    )

    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert turn.guide_gap_filed is True
    assert len(ledger.created) == 1
    title, kwargs = ledger.created[0]
    assert "AGENT_GUIDE.md" in title
    assert kwargs["labels"] == (evolve.GUIDE_GAP_LABEL,)
    # Deferred for the same reason signal beads are: evidence, not a job to
    # claim off `bd ready`.
    assert kwargs["status"] == "deferred"
    # The proposal is the valuable part - it is the wording a human would apply.
    assert "never a shell command" in kwargs["description"]
    # And the agent is told not to file a duplicate by hand.
    assert "already been filed" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_reaching_for_an_image_skill_files_nothing(monkeypatch, tmp_path):
    """That refusal names the overlay, and the overlay is inside the remit.

    Filing here would be noise about a case with a correct local answer.
    """
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    ledger = _Ledger().install(monkeypatch)

    turn = _Turn()
    guard = evolve.write_guard_for(turn, "dev_localhost")
    out = _run(
        guard,
        "Write",
        {"file_path": "/srv/skills/kb-curator/SKILL.md", "content": SKILL},
    )

    assert ledger.created == []
    assert turn.guide_gap_filed is False
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert evolve.OVERLAY_FILE in reason
    assert "already been filed" not in reason


def test_the_same_gap_twice_escalates_rather_than_multiplying(monkeypatch, tmp_path):
    """One recurring gap is one job that got more urgent, not two jobs."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    target = str(tmp_path / "AGENT_GUIDE.md")
    ledger = _Ledger(
        [
            {
                "id": "kb-old",
                "title": evolve.guide_gap_title(target),
                "status": "open",
                "priority": 3,
                "label": evolve.GUIDE_GAP_LABEL,
            }
        ]
    ).install(monkeypatch)

    guard = evolve.write_guard_for(_Turn(), "dev_localhost")
    _run(guard, "Write", {"file_path": target, "content": "again"})

    assert ledger.created == []
    assert ledger.notes and ledger.notes[0][0] == "kb-old"
    assert ledger.priorities == [("kb-old", 2)]


def test_an_unreachable_ledger_does_not_break_the_refusal(monkeypatch, tmp_path):
    """ADR 0007: guards fail open. The denial still has to land."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)

    async def bd_is_down(*args, **kwargs):
        return None

    monkeypatch.setattr(evolve.kb, "list_beads", bd_is_down)

    guard = evolve.write_guard_for(_Turn(), "dev_localhost")
    out = _run(
        guard, "Write", {"file_path": str(tmp_path / "AGENT_GUIDE.md"), "content": "x"}
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_without_a_user_slug_the_guard_still_refuses(monkeypatch, tmp_path):
    """The slug is optional so a unit test can build the guard with no ledger."""
    monkeypatch.setattr(evolve.kb, "workspace_root", lambda: tmp_path)
    ledger = _Ledger().install(monkeypatch)

    out = _run(
        evolve.write_guard_for(_Turn()),
        "Write",
        {"file_path": str(tmp_path / "AGENT_GUIDE.md"), "content": "x"},
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert ledger.created == []


def test_only_non_skill_files_count_as_a_gap():
    assert evolve.is_guide_gap_target("/mnt/kb/memory/AGENT_GUIDE.md") is True
    assert evolve.is_guide_gap_target("/mnt/kb/memory/CLAUDE.md") is True
    assert evolve.is_guide_gap_target("/srv/skills/kb-curator/SKILL.md") is False
    assert evolve.is_guide_gap_target("/srv/skills/kb-curator/LEARNED.md") is False
