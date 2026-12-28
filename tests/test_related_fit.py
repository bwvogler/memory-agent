"""scripts/related_fit.py: the related-pages rule measured on a real wiki.

The script is run by hand against a production database, so the property
that matters most is the one nobody would notice it losing: it reads and
never writes. A fake connection records every statement it is given.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import sys
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from app import config as config_module
from app import kb, related, search
from app.search import Candidate

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "related_fit", ROOT / "scripts" / "related_fit.py"
)
assert _spec is not None
assert _spec.loader is not None
fit = importlib.util.module_from_spec(_spec)
sys.modules["related_fit"] = fit  # its dataclasses look their module up by name
_spec.loader.exec_module(fit)

DECK = "wiki/projects/deck.md"


def cand(path: str, **kw: Any) -> Candidate:
    fields: dict[str, Any] = {
        "path": path,
        "heading": "",
        "score": 0.03,
        "dense_rank": 1,
        "lexical_rank": None,
        "distance": 0.45,
        "matched": 0,
        "terms": 8,
    }
    fields.update(kw)
    return Candidate(**fields)


# --- the messages file --------------------------------------------------------


def test_a_line_is_a_message_and_what_follows_the_arrow_is_its_page():
    probes = fit.parse_messages(
        "# a comment\n"
        "\n"
        "the deck wants refinishing => /memory/wiki/projects/deck.md\n"
        "ok thanks, go ahead => -\n"
        "what about dinner on friday\n"
        "is a => b the same as c => wiki/logic.md\n"
    )
    assert probes == [
        fit.Probe("the deck wants refinishing", DECK),
        fit.Probe("ok thanks, go ahead", ""),
        fit.Probe("what about dinner on friday", None),
        fit.Probe("is a => b the same as c", "wiki/logic.md"),
    ]


def test_the_built_in_chit_chat_is_added_once_and_expects_nothing():
    mine = [fit.Probe(fit.CHAT[0], "")]
    probes = fit.with_chat(mine)
    assert len(probes) == len(fit.CHAT)
    assert all(p.expect == "" for p in probes)


def test_the_database_is_named_without_its_credentials():
    named = fit.describe_database("postgresql://someone:hunter2@db.example.com:5432/kb")
    assert named == "db.example.com/kb"
    assert "hunter2" not in named
    assert "someone" not in named


# --- what is printed ----------------------------------------------------------


def test_redacting_prints_no_path_and_no_message():
    result = fit.Result(
        fit.Probe("the deck wants refinishing", DECK),
        [cand(DECK), cand("wiki/projects/patio.md", dense_rank=2, distance=0.58)],
        0.4,
    )
    plain = "\n".join(fit.describe(1, result, fit.Names(redact=False), 0.6))
    assert DECK in plain
    assert "the deck wants refinishing" in plain

    names = fit.Names(redact=True)
    hidden = "\n".join(fit.describe(1, result, names, 0.6))
    assert "wiki/" not in hidden
    assert "deck" not in hidden
    assert "page-01 0.450, page-02 0.580" in hidden
    assert names.page(DECK) == "page-01", "one page keeps one name"


def test_the_summary_counts_what_each_ceiling_would_offer():
    results = [
        fit.Result(fit.Probe("a paraphrase of the deck page", DECK), [cand(DECK)]),
        fit.Result(
            fit.Probe("another one about the boiler", "wiki/house/boiler.md"),
            [cand("wiki/house/boiler.md", distance=0.57)],
        ),
        fit.Result(
            fit.Probe("ok thanks, go ahead", ""),
            [cand("wiki/recipes/ragu.md", distance=0.72)],
        ),
    ]
    text = "\n".join(fit.summarise(results, ceiling=0.6, max_pages=5))
    assert (
        "the most right pages (2 of 2), with no more offered to a message "
        "that should find nothing, at: 0.60, 0.65, 0.70" in text
    )
    rows = {line.split()[0]: line for line in text.splitlines() if " of " in line}
    assert rows["unset"].split()[1:6] == ["0", "of", "2", "0", "of"]
    assert rows["0.50"].split()[1:4] == ["1", "of", "2"]
    assert rows["0.60"].split()[1:4] == ["2", "of", "2"]
    assert rows["0.60"].endswith("<- configured")
    assert "wiki/" not in text, "the summary is what gets shared"


def test_a_guide_that_is_offered_counts_as_found():
    """A `GUIDE.md` is offered as a guide, not a page. Counting pages only
    is how the first tally of this came to say a guide was never offered."""
    guide = "wiki/recipes/GUIDE.md"
    assert fit.offered([cand(guide)], 0.6, 5) == {guide: "guide"}


def _verdict(results: list) -> str:
    lines = fit.summarise(results, ceiling=0.6, max_pages=5)
    (said,) = [x for x in lines if x.startswith(("the most", "no ceiling"))]
    return said


CHAT = ("ok thanks, go ahead", "wiki/recipes/ragu.md")


def test_the_verdict_is_read_off_the_table_and_cannot_disagree_with_it():
    """Each case is one where a sentence worked out from distances said the
    opposite of the rows under it."""
    chat = fit.Result(fit.Probe(CHAT[0], ""), [cand(CHAT[1], distance=0.72)])

    # A page both halves agree on is offered at any distance, so its 0.74
    # is no evidence the groups overlap.
    agreed = fit.Result(
        fit.Probe("the deck wants a new stain", DECK),
        [cand(DECK, lexical_rank=1, matched=3, distance=0.74)],
    )
    paraphrase = fit.Result(
        fit.Probe("another one about the boiler", "wiki/house/boiler.md"),
        [cand("wiki/house/boiler.md", distance=0.5)],
    )
    said = _verdict([agreed, paraphrase, chat])
    assert said.startswith("the most right pages (2 of 2)")
    assert said.endswith("at: 0.50, 0.55, 0.60, 0.65, 0.70")

    # Third in its folder: capped at every ceiling that reaches it.
    capped = fit.Result(
        fit.Probe("a paraphrase of the third recipe", "wiki/recipes/c.md"),
        [
            cand("wiki/recipes/a.md", dense_rank=1, distance=0.3),
            cand("wiki/recipes/b.md", dense_rank=2, distance=0.4),
            cand("wiki/recipes/c.md", dense_rank=3, distance=0.5),
        ],
    )
    assert _verdict([capped, chat]) == (
        "no ceiling tried offers a right page the rule does not already "
        "offer with none (0 of 1)"
    )


def test_a_ceiling_that_also_answers_chit_chat_is_not_recommended():
    far = fit.Result(fit.Probe("about the deck", DECK), [cand(DECK, distance=0.69)])
    chat = fit.Result(fit.Probe(CHAT[0], ""), [cand(CHAT[1], distance=0.6)])
    assert _verdict([far, chat]) == (
        "no ceiling tried offers the most right pages (1 of 1) without also "
        "offering more to a message that should find nothing"
    )


def test_the_ceiling_marked_is_the_one_fly_toml_ships():
    assert fit.configured_ceiling() == pytest.approx(0.6)


# --- the connection -------------------------------------------------------------


class _Conn:
    def __init__(self, *, read_only: str = "on") -> None:
        self.read_only = read_only
        self.statements: list[str] = []
        self.closed = False

    async def fetchval(self, sql: str, *_args: Any) -> Any:
        self.statements.append(sql)
        return self.read_only if sql.startswith("SHOW") else 1

    async def fetch(self, sql: str, *_args: Any) -> list[dict[str, Any]]:
        self.statements.append(sql)
        if "FROM paths WHERE filetype" in sql:
            return [{"path": DECK}, {"path": "skills/ingest/SKILL.md"}]
        return [
            {
                "path": DECK,
                "heading": "Deck",
                "score": 0.03,
                "dense_rank": 1,
                "lexical_rank": None,
                "distance": 0.45,
                "matched": 0,
                "terms": 5,
            }
        ]

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def connected(monkeypatch):
    """A fake database, and the app state the script swaps put back after."""
    state: dict[str, Any] = {"conn": _Conn(), "settings": None}

    async def connect(_url: str, **kw: Any) -> _Conn:
        state["settings"] = kw["server_settings"]
        return state["conn"]

    async def embedded(_text: str, _seconds: float) -> list[float]:
        return [0.0, 1.0]

    def no_start() -> None:
        pytest.fail("search.start() creates tables; the script must not call it")

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(kb, "fetch", kb.fetch)
    monkeypatch.setattr(search, "_state", search._state)
    monkeypatch.setattr(search, "_embed_within", embedded)
    monkeypatch.setattr(search.embed, "enabled", lambda: True)
    monkeypatch.setattr(search, "start", no_start)
    return state


def test_the_connection_is_read_only_and_only_ever_reads(connected):
    probes = [fit.Probe("the deck wants refinishing soon", DECK)]
    results, warnings = asyncio.run(fit.measure(probes, "postgresql://x@db/kb"))

    assert connected["settings"]["default_transaction_read_only"] == "on"
    conn = connected["conn"]
    assert conn.statements[0] == "SHOW transaction_read_only", "checked first"
    for sql in conn.statements:
        verb = sql.split()[0].upper()
        assert verb in {"SHOW", "SELECT", "WITH"}, sql[:80]
        assert not any(
            word in sql.upper().split()
            for word in ("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP")
        ), sql[:80]
    assert conn.closed
    assert warnings == []
    ((result),) = results
    assert [c.path for c in result.candidates] == [DECK]
    assert result.dense is True


def test_a_connection_that_is_not_read_only_runs_nothing(connected):
    connected["conn"] = _Conn(read_only="off")
    with pytest.raises(RuntimeError, match="not read-only"):
        asyncio.run(fit.measure([fit.Probe("anything at all here")], "postgresql://x"))
    assert connected["conn"].statements == ["SHOW transaction_read_only"]
    assert connected["conn"].closed


def test_a_page_that_cannot_be_found_is_run_but_not_scored(connected):
    probes = [
        fit.Probe("is there a page about the moon", "wiki/space/moon.md"),
        fit.Probe("how do I ingest a page", "skills/ingest/SKILL.md"),
        fit.Probe("the deck wants refinishing soon", DECK),
    ]
    results, warnings = asyncio.run(fit.measure(probes, "postgresql://x@db/kb"))
    assert [r.probe.expect for r in results] == [None, None, DECK]
    assert [w.what for w in warnings] == [
        "no such page in this wiki, so not scored",
        "never offered, by design, so not scored",
    ]
    assert warnings[0].private == "wiki/space/moon.md"
    assert related._offerable(DECK)


def test_a_message_the_app_would_not_look_up_is_not_sent(connected):
    """Under four words `related.find` returns before any search or
    embedding call, so the script must not embed or score one either."""
    probes = [fit.Probe("deck stain", DECK), fit.Probe("ok then", "")]
    results, warnings = asyncio.run(fit.measure(probes, "postgresql://x@db/kb"))
    assert results == []
    assert [w.private for w in warnings] == ["deck stain", "ok then"]
    assert not any("kb_chunks c" in sql for sql in connected["conn"].statements[3:])
    assert not related.worth_asking("deck stain")


def test_a_page_below_the_dense_top_ten_does_not_set_the_ceiling():
    """The rule offers on distance from the dense top ten only, so a right
    page ranked twelfth at 0.50 is offered at no ceiling. The summary line
    once said a ceiling above 0.50 found it, over a table that said 0 of 1."""
    results = [
        fit.Result(
            fit.Probe("a paraphrase of the deck page", DECK),
            [cand(DECK, dense_rank=12, distance=0.5)],
        ),
        fit.Result(
            fit.Probe("ok thanks, go ahead", ""),
            [cand("wiki/recipes/ragu.md", distance=0.72)],
        ),
    ]
    text = "\n".join(fit.summarise(results, ceiling=0.6, max_pages=5))
    assert "no ceiling tried offers a right page" in text
    assert "outside the dense top ten, so offered at no ceiling: 1" in text
    assert fit.reachable([cand(DECK, dense_rank=10, distance=0.5)], DECK) == 0.5


def test_redacted_output_names_no_database_page_or_message(
    connected, monkeypatch, tmp_path, capsys
):
    """`describe` is tested above; this is everything `main` prints around
    it, which is what gets pasted somewhere."""
    monkeypatch.setattr("dotenv.load_dotenv", lambda *_a, **_k: False)
    monkeypatch.setattr(
        config_module,
        "config",
        dataclasses.replace(
            config_module.config,
            kb_database_url="postgresql://someone:hunter2@db.internal.example/kbprod",
        ),
    )
    messages = tmp_path / "messages.txt"
    messages.write_text(
        "the deck wants refinishing soon => wiki/projects/deck.md\n"
        "is there a page about the moon => wiki/space/moon.md\n"
        "deck stain => wiki/projects/deck.md\n"
    )

    assert fit.main([str(messages), "--redact", "--no-chat"]) == 0
    out = capsys.readouterr().out
    for private in (
        "db.internal.example",
        "kbprod",
        "hunter2",
        "wiki/",
        "moon",
        "deck",
    ):
        assert private not in out, private
    assert "database: (withheld) (read-only)" in out
    assert "warning: no such page in this wiki, so not scored: (withheld)" in out
    assert "2 messages, each sent to Voyage" in out

    assert fit.main([str(messages), "--no-chat"]) == 0
    plain = capsys.readouterr().out
    assert "database: db.internal.example/kbprod (read-only)" in plain
    assert "so not sent: deck stain" in plain
    assert "hunter2" not in plain
