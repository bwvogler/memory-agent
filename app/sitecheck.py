"""Checks over public sites: pure, each with a code and a test.

The sibling of `app/tablecheck.py`, for the same reason: a rule a prompt
states gets skipped, and a skill here cannot ship a script. `check` reads a
site's page and statements as text, plus a few facts `app/sites.py` gathers,
and returns findings. They are said three times: in the result of the tool
call that wrote the draft, on the card a person approves from (so the person
sees what the agent was told), and on the site's own page, where every check
is listed and one that found nothing says so.

None of these is the boundary. What a visitor can reach is decided by the
database (`app/sitestore.py`) and what the page can reach by the browser
(`publicsite/pages.py`). These catch a page that will not work, and the two
patterns that make an approved site less safe than it looks: a write anyone
can aim at any row, and row text put into the page as markup.

Every code here is explained in `skills/kb-curator/references/checks.md`; a
test fails if one is not.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from .tablecheck import NOTE, PROBLEM, WARNING

if TYPE_CHECKING:
    from collections.abc import Mapping

# Every code, with the one line a site's page shows beside its result.
CODES: dict[str, str] = {
    "site-statement-broken": "Every approved statement still works",
    "site-unknown-statement": "The page only calls statements that exist",
    "site-unused-statement": "Every approved statement is used by the page",
    "site-open-write": "A visitor can only change rows that are theirs",
    "site-unsafe-html": "Row text is never put into the page as markup",
    "site-outside-address": "The page loads and links to nothing the sandbox blocks",
    "site-guessable-address": "The address cannot be guessed by a stranger",
    "site-stale-draft": "What is published is the newest design",
    "site-unopened": "Someone has opened the site",
}

STALE_DRAFT_DAYS = 21
UNOPENED_DAYS = 14

# `site.query("name"` or `site.run('name'`: the calls this can see. A name
# built at run time is not seen, which is why "unused" looks for the bare
# quoted name instead.
_CALL = re.compile(r"""\bsite\s*\.\s*(?:query|run)\s*\(\s*(["'`])([^"'`]{1,60})\1""")
_MARKUP = re.compile(
    r"\.\s*(innerHTML|outerHTML)\s*\+?=|\binsertAdjacentHTML\s*\(|"
    r"\bdocument\s*\.\s*write(?:ln)?\s*\(|\bcreateContextualFragment\s*\("
)
_LOADS = re.compile(
    r"<\s*(script|img|link|iframe|video|audio|source|embed|object)\b[^>]*?"
    r"\s(?:src|href|data)\s*=\s*[\"']?\s*(?:https?:)?//",
    re.IGNORECASE,
)
_CSS_LOADS = re.compile(r"@import\b|url\(\s*[\"']?\s*(?:https?:)?//", re.IGNORECASE)
_CALLS_OUT = re.compile(
    r"\bfetch\s*\(|\bXMLHttpRequest\b|\bWebSocket\s*\(|\bsendBeacon\s*\(|"
    r"\bEventSource\s*\("
)
_PLAIN_LINK = re.compile(r"<\s*a\b[^>]*?\shref\s*=\s*[\"']?\s*https?://", re.IGNORECASE)
_FORM = re.compile(r"<\s*form\b[^>]*?\saction\s*=", re.IGNORECASE)
_UPDATES = re.compile(
    r"^\s*(?:with\b.*?\)\s*)?(update|delete)\b", re.IGNORECASE | re.DOTALL
)


def _finding(
    code: str, severity: str, subject: str, detail: str, fix: str
) -> dict[str, str]:
    return {
        "code": code,
        "severity": severity,
        "subject": subject,
        "detail": detail,
        "fix": fix,
        # Stable for the same finding on the same site, so a weekly pass
        # finds the task it already filed.
        "title": f"[{code}] {subject}",
    }


def calls_in(html: str) -> list[str]:
    """The statement names a page calls by a literal name, in order, once."""
    seen: list[str] = []
    for match in _CALL.finditer(html or ""):
        if match.group(2) not in seen:
            seen.append(match.group(2))
    return seen


def _page_findings(
    name: str, html: str, statements: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    unknown = [c for c in calls_in(html) if c not in statements]
    if unknown:
        found.append(
            _finding(
                "site-unknown-statement",
                PROBLEM,
                name,
                f"The page calls {', '.join('`' + u + '`' for u in unknown)}, which "
                "is not one of the site's statements. That call fails for every "
                "visitor.",
                "Add the statement with set_statements, or change the page to "
                "call one that exists.",
            )
        )
    unused = [
        n for n in statements if not re.search(rf"[\"'`]{re.escape(n)}[\"'`]", html)
    ]
    if unused:
        found.append(
            _finding(
                "site-unused-statement",
                WARNING,
                name,
                f"The page never names {', '.join('`' + u + '`' for u in unused)}. "
                "An approved statement nothing uses is access nobody needs.",
                "Remove it with set_statements, or use it.",
            )
        )
    markup = sorted(
        {m.group(1) or "an HTML-writing call" for m in _MARKUP.finditer(html)}
    )
    if markup:
        found.append(
            _finding(
                "site-unsafe-html",
                PROBLEM,
                name,
                f"The page writes markup with {', '.join(markup)}. If any of it "
                "is text from a row, one visitor's text runs as script in "
                "another visitor's browser and can act as them.",
                "Build elements with createElement and set textContent. Never "
                "put a row's text through innerHTML.",
            )
        )
    blocked: list[str] = []
    if _LOADS.search(html) or _CSS_LOADS.search(html):
        blocked.append("loads a file from another address")
    if _CALLS_OUT.search(html):
        blocked.append("calls a server directly")
    if _PLAIN_LINK.search(html):
        blocked.append("has an ordinary link to another site")
    if _FORM.search(html):
        blocked.append("submits a form")
    if blocked:
        found.append(
            _finding(
                "site-outside-address",
                PROBLEM,
                name,
                f"The page {'; '.join(blocked)}. The page runs in a sandbox with "
                "no network, so none of that works.",
                "Put styles, scripts and images in the page itself (data: "
                "addresses for images). Read and write only through "
                "site.query and site.run. Open another site with "
                "site.open(url), which asks the visitor first.",
            )
        )
    return found


def _statement_findings(
    name: str,
    statements: Mapping[str, Mapping[str, Any]],
    broken: Mapping[str, str],
) -> list[dict[str, str]]:
    found = [
        _finding(
            "site-statement-broken",
            PROBLEM,
            f"{name}: {statement}",
            f"The statement `{statement}` no longer works against the tables as "
            f"they are: {why}",
            "Change the statement to match the tables and propose a publish, "
            "or undo the table change that broke it.",
        )
        for statement, why in sorted(broken.items())
    ]
    for statement, spec in sorted(statements.items()):
        if spec.get("kind") != "write" or spec.get("visitor"):
            continue
        if _UPDATES.match(str(spec.get("source") or "")):
            detail = (
                f"`{statement}` changes or deletes rows without `:visitor` in its "
                "conditions, so any visitor can change any row it can match, "
                "including other people's."
            )
            fix = (
                "Add a condition on a column that holds `:visitor` (for example "
                "`AND claimed_by = :visitor`), or say why any visitor should be "
                "able to."
            )
            severity = WARNING
        else:
            detail = (
                f"`{statement}` adds rows without recording `:visitor`, so "
                "nothing says who added a row and nobody can be limited to "
                "their own."
            )
            fix = "Store `:visitor` (and `:visitor_name` for display) in the row."
            severity = NOTE
        found.append(
            _finding("site-open-write", severity, f"{name}: {statement}", detail, fix)
        )
    return found


def check(
    site: Mapping[str, Any],
    version: Mapping[str, Any] | None,
    *,
    broken: Mapping[str, str] | None = None,
    opens: int | None = None,
    draft_days: float | None = None,
    published_days: float | None = None,
) -> list[dict[str, str]]:
    """Every finding for one site. Pure.

    `version` is the one being judged: the draft when a tool has just written
    it, the published one for a periodic pass. `broken` maps a statement's
    name to why the database would not run it. `opens` is how many times the
    site has been opened; `draft_days` how long the newest version has been
    ahead of the published one; `published_days` how long it has been public.
    A fact that is None was not looked up, and its check says nothing.
    """
    name = str(site.get("name") or "")
    found: list[dict[str, str]] = []
    if version is not None:
        statements = version.get("statements") or {}
        found += _statement_findings(name, statements, broken or {})
        found += _page_findings(name, str(version.get("html") or ""), statements)
    if site.get("slug_chosen") and site.get("audience") == "link":
        found.append(
            _finding(
                "site-guessable-address",
                WARNING,
                name,
                f"The address ends in `{site.get('slug')}`, a word someone chose, "
                "and anyone with the link may sign in and use the site. A "
                "stranger who guesses the word is in.",
                "Limit the site to named email addresses when publishing, or "
                "give it a random address.",
            )
        )
    published = site.get("state") == "published"
    if published and draft_days is not None and draft_days > STALE_DRAFT_DAYS:
        found.append(
            _finding(
                "site-stale-draft",
                NOTE,
                name,
                f"A newer design has waited {int(draft_days)} days without being "
                "published. Visitors still see the older one.",
                "Ask whether to publish it, or restore the published version as "
                "the draft.",
            )
        )
    if (
        published
        and opens == 0
        and published_days is not None
        and published_days > UNOPENED_DAYS
    ):
        found.append(
            _finding(
                "site-unopened",
                NOTE,
                name,
                f"Published {int(published_days)} days ago and nobody has opened it.",
                "Ask whether the link was ever sent, or unpublish the site.",
            )
        )
    return found


def by_code(findings: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Every check, in order, with what it found: "none" is a result too."""
    return [
        {
            "code": code,
            "label": label,
            "findings": [f for f in findings if f["code"] == code],
        }
        for code, label in CODES.items()
    ]
