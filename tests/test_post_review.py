"""The review skill's own tests, run in the fast tier.

`.claude/skills/review-pr/scripts/post_review.py` posts to GitHub from the
user's account, and its anchor, repeat and refusal checks are the whole safety
argument for letting it. Its tests live beside it, where a session using the
skill can run them under a bare `python3` - and where `testpaths = tests`
never looked, so a change that broke one merged green. A review of the PR
that added the skill found that; this file is the fix.

It loads that module by path, the way tests/test_kb_guard_hook.py loads its
hook, and re-exports its TestCase classes for pytest to collect. Nothing is
restated here, so the two cannot drift.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

_SCRIPTS = (
    Path(__file__).resolve().parent.parent
    / ".claude"
    / "skills"
    / "review-pr"
    / "scripts"
)
_spec = importlib.util.spec_from_file_location(
    "skill_test_post_review", _SCRIPTS / "test_post_review.py"
)
assert _spec and _spec.loader
_module = importlib.util.module_from_spec(_spec)
sys.modules["skill_test_post_review"] = _module
_spec.loader.exec_module(_module)

_cases = {
    name: value
    for name, value in vars(_module).items()
    if isinstance(value, type) and issubclass(value, unittest.TestCase)
}
globals().update(_cases)


def test_the_skills_tests_were_actually_collected():
    """A rename over there must fail here, not quietly collect nothing."""
    assert len(_cases) >= 5  # the five classes it has today
    methods = [m for case in _cases.values() for m in dir(case) if m.startswith("test")]
    assert len(methods) >= 30  # and their thirty tests
