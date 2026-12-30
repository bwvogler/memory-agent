"""The site checks, one test per code (app/sitecheck.py).

Each test fails if its check is removed, and the last fails if a code is added
without being explained where the agent reads about it.
"""

from __future__ import annotations

from pathlib import Path

from app import sitecheck

CHECKS_MD = Path(__file__).parent.parent / "skills/kb-curator/references/checks.md"

GOOD_PAGE = """<!doctype html><title>Library</title><ul id="l"></ul><script>
site.query("items").then((rows) => rows.forEach((r) => {
  const li = document.createElement("li"); li.textContent = r.name;
  li.onclick = () => site.run('borrow', { id: r.id });
  document.getElementById("l").append(li);
}));
</script>"""

STATEMENTS = {
    "items": {"kind": "read", "source": "SELECT id, name FROM things", "visitor": 0},
    "borrow": {
        "kind": "write",
        "source": "UPDATE things SET who = :visitor WHERE id = :id AND who IS NULL",
        "visitor": True,
    },
}


def _site(**over):
    return {
        "name": "library",
        "slug": "k3j9x2m4q7w1",
        "slug_chosen": False,
        "audience": "link",
        "state": "published",
        **over,
    }


def _version(html=GOOD_PAGE, statements=None):
    return {"n": 3, "html": html, "statements": statements or STATEMENTS}


def _codes(found):
    return [f["code"] for f in found]


def test_a_sound_site_has_no_findings():
    assert sitecheck.check(_site(), _version(), broken={}, opens=4) == []


def test_a_statement_the_database_no_longer_runs_is_a_problem():
    found = sitecheck.check(
        _site(), _version(), broken={"items": 'column "name" does not exist'}
    )

    assert _codes(found) == ["site-statement-broken"]
    assert found[0]["severity"] == "problem"
    assert found[0]["subject"] == "library: items"
    assert "does not exist" in found[0]["detail"]


def test_a_page_calling_a_statement_the_site_lacks_is_a_problem():
    page = GOOD_PAGE.replace("site.run('borrow'", "site.run('borow'")
    statements = {"items": STATEMENTS["items"]}

    found = sitecheck.check(_site(), _version(page, statements))

    assert _codes(found) == ["site-unknown-statement"]
    assert "`borow`" in found[0]["detail"]


def test_calls_are_found_whatever_the_quotes_and_spacing():
    page = 'site.query( "a" ); site . run(`b`, {}); site.run("a")'
    assert sitecheck.calls_in(page) == ["a", "b"]


def test_a_statement_the_page_never_names_is_access_nobody_needs():
    statements = {
        **STATEMENTS,
        "everyone": {"kind": "read", "source": "SELECT * FROM people"},
    }

    found = sitecheck.check(_site(), _version(statements=statements))

    assert _codes(found) == ["site-unused-statement"]
    assert "`everyone`" in found[0]["detail"]


def test_a_name_held_in_a_variable_still_counts_as_used():
    page = GOOD_PAGE + '<script>const what = "give_back"; site.run(what)</script>'
    statements = {
        **STATEMENTS,
        "give_back": {
            "kind": "write",
            "source": "UPDATE things SET who = NULL WHERE who = :visitor",
            "visitor": True,
        },
    }

    assert sitecheck.check(_site(), _version(page, statements)) == []


def test_an_update_anyone_can_aim_at_any_row_is_a_warning():
    statements = {
        **STATEMENTS,
        "borrow": {
            "kind": "write",
            "source": "UPDATE things SET who = :name WHERE id = :id",
            "visitor": False,
        },
    }

    found = sitecheck.check(_site(), _version(statements=statements))

    assert _codes(found) == ["site-open-write"]
    assert found[0]["severity"] == "warning"
    assert "any row" in found[0]["detail"]
    assert ":visitor" in found[0]["fix"]


def test_a_delete_without_the_visitor_is_the_same_warning():
    statements = {
        "items": STATEMENTS["items"],
        "borrow": {"kind": "write", "source": "DELETE FROM things WHERE id = :id"},
    }

    found = sitecheck.check(_site(), _version(statements=statements))

    assert [(f["code"], f["severity"]) for f in found] == [
        ("site-open-write", "warning")
    ]


def test_an_insert_that_does_not_record_who_is_only_a_note():
    statements = {
        "items": STATEMENTS["items"],
        "borrow": {
            "kind": "write",
            "source": "INSERT INTO rsvps (name) VALUES (:name)",
        },
    }

    found = sitecheck.check(_site(), _version(statements=statements))

    assert [(f["code"], f["severity"]) for f in found] == [("site-open-write", "note")]


def test_a_read_is_never_an_open_write():
    statements = {"items": STATEMENTS["items"], "borrow": STATEMENTS["borrow"]}
    assert "site-open-write" not in _codes(
        sitecheck.check(_site(), _version(statements=statements))
    )


def test_markup_built_from_text_is_a_problem_however_it_is_written():
    for bad in (
        "el.innerHTML = row.name",
        "el.innerHTML += '<li>' + row.name",
        "el . outerHTML = x",
        "el.insertAdjacentHTML('beforeend', x)",
        "document.write(x)",
    ):
        page = GOOD_PAGE + f"<script>{bad}</script>"
        found = sitecheck.check(_site(), _version(page))
        assert _codes(found) == ["site-unsafe-html"], bad
        assert "textContent" in found[0]["fix"]


def test_reading_markup_is_not_writing_it():
    page = GOOD_PAGE + "<script>const size = el.innerHTML.length</script>"
    assert sitecheck.check(_site(), _version(page)) == []


def test_what_the_sandbox_blocks_is_named_before_a_visitor_finds_out():
    for bad, said in (
        ('<script src="https://cdn.example/x.js"></script>', "loads a file"),
        ('<img src="//example.org/a.png">', "loads a file"),
        ("<style>@import url(x.css);</style>", "loads a file"),
        ("<style>body{background:url(https://e.org/a.png)}</style>", "loads a file"),
        ("<script>fetch('/api')</script>", "calls a server"),
        ("<script>new WebSocket('wss://e.org')</script>", "calls a server"),
        ('<a href="https://example.org">tips</a>', "ordinary link"),
        ('<form action="/rsvp"><input name=a></form>', "submits a form"),
    ):
        found = sitecheck.check(_site(), _version(GOOD_PAGE + bad))
        assert _codes(found) == ["site-outside-address"], bad
        assert said in found[0]["detail"], bad
        assert "site.open" in found[0]["fix"]


def test_what_the_sandbox_allows_is_not_flagged():
    page = GOOD_PAGE + (
        '<img src="data:image/png;base64,AAAA"><a href="#top">top</a>'
        "<style>body{background:url(data:image/png;base64,AA)}</style>"
        "<script>site.open('https://example.org')</script>"
    )
    assert sitecheck.check(_site(), _version(page)) == []


def test_a_chosen_address_anyone_may_use_can_be_guessed():
    site = _site(slug="library", slug_chosen=True)

    found = sitecheck.check(site, _version())

    assert _codes(found) == ["site-guessable-address"]
    assert "`library`" in found[0]["detail"]
    # Limited to named people, a guess gets a stranger nowhere.
    assert sitecheck.check({**site, "audience": "emails"}, _version()) == []
    # And a random address is not a word to guess.
    assert sitecheck.check(_site(), _version()) == []


def test_a_draft_left_ahead_of_what_is_published_for_weeks_is_noted():
    found = sitecheck.check(_site(), _version(), draft_days=30)

    assert _codes(found) == ["site-stale-draft"]
    assert "30 days" in found[0]["detail"]
    assert sitecheck.check(_site(), _version(), draft_days=3) == []
    # Nothing is published, so nothing is stale.
    assert sitecheck.check(_site(state="draft"), _version(), draft_days=30) == []


def test_a_published_site_nobody_opened_is_noted():
    found = sitecheck.check(_site(), _version(), opens=0, published_days=20)

    assert _codes(found) == ["site-unopened"]
    assert sitecheck.check(_site(), _version(), opens=0, published_days=2) == []
    assert sitecheck.check(_site(), _version(), opens=1, published_days=20) == []
    # Not looked up is not zero.
    assert sitecheck.check(_site(), _version(), opens=None, published_days=20) == []


def test_a_site_with_no_page_yet_is_judged_on_what_it_has():
    found = sitecheck.check(_site(slug_chosen=True), None)
    assert _codes(found) == ["site-guessable-address"]


def test_a_title_is_stable_so_a_weekly_pass_does_not_file_it_twice():
    page = GOOD_PAGE + "<script>el.innerHTML = x</script>"
    first = sitecheck.check(_site(), _version(page))
    again = sitecheck.check(_site(), _version(page + "<!-- later -->"))

    assert first[0]["title"] == again[0]["title"] == "[site-unsafe-html] library"


def test_every_check_is_listed_and_one_that_found_nothing_says_so():
    page = GOOD_PAGE + "<script>el.innerHTML = x</script>"
    listed = sitecheck.by_code(sitecheck.check(_site(), _version(page)))

    assert [c["code"] for c in listed] == list(sitecheck.CODES)
    found = {c["code"]: len(c["findings"]) for c in listed}
    assert found["site-unsafe-html"] == 1
    assert sum(found.values()) == 1


def test_every_code_can_be_emitted():
    page = "<script>site.query('nope'); el.innerHTML = x; fetch('/x')</script>"
    statements = {
        "items": STATEMENTS["items"],
        "wipe": {"kind": "write", "source": "DELETE FROM things"},
    }
    found = sitecheck.check(
        _site(slug_chosen=True),
        _version(page, statements),
        broken={"items": "gone"},
        opens=0,
        draft_days=40,
        published_days=40,
    )

    assert set(_codes(found)) == set(sitecheck.CODES)


def test_every_code_is_explained_where_the_agent_reads_about_it():
    text = CHECKS_MD.read_text(encoding="utf-8")
    missing = [code for code in sitecheck.CODES if f"## {code}\n" not in text]
    assert not missing, f"not documented in {CHECKS_MD.name}: {missing}"
