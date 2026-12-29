#!/usr/bin/env python3
"""Measure the related-pages rule against a real wiki, read-only.

`app/related.py` offers a page on meaning alone when its cosine distance to
the message is within `RELATED_MAX_DISTANCE`. The 0.6 in fly.toml was measured
on invented pages (docs/decisions/0020), because the place it was written
could not reach a real database. This script takes the same measurement
where one is reachable: a laptop with `.env` filled in.

    .venv/bin/python scripts/related_fit.py messages.txt
    .venv/bin/python scripts/related_fit.py messages.txt --redact

`messages.txt` holds one message per line, as you would type it to the agent.
After ` => ` goes the page it should find, or `-` for a message that should
find nothing. A line with neither is reported and not scored. A message
under four words is left out, as the app never looks one up.

    the boiler pressure is reading low again => wiki/house/boiler.md
    it feels like I always do the bins => wiki/ideas/chore-rotation.md
    ok thanks, go ahead with that please => -

Eight chit-chat messages are added by default (`--no-chat` leaves them out),
so the floor is measured even if the file holds only real questions.

What it does, and does not do:

- **Reads only.** One connection, opened with
  `default_transaction_read_only=on` and checked before anything runs. It
  does not call `search.start()`, which would create tables. It runs the
  statement the app runs, through `search.candidates`, and nothing else.
- **Sends each message to Voyage** to be embedded, as the deployed app does
  for every message of four words or more. Page text is not sent: the pages'
  embeddings are read from the database.
- **Prints page paths.** They are your wiki's. `--redact` replaces every path
  with `page-01`, `page-02`, ... and every message with its number, withholds
  the database's name, and the summary is as useful without them.

Needs `KB_DATABASE_URL` and `VOYAGE_API_KEY`, from the environment or `.env`.
Without the key only the lexical half runs, which has no distances to fit.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import statistics
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

if TYPE_CHECKING:
    from app.search import Candidate

ARROW = "=>"
NOTHING = "-"
CEILINGS = (0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
NEAREST_SHOWN = 3
MAX_PAGES = 5  # RELATED_MAX_PAGES as shipped
STATEMENT_TIMEOUT_MS = 10_000

# Messages that are about nothing in any wiki. What a ceiling must stay under.
CHAT = (
    "ok thanks, go ahead with that please",
    "sounds good, let's do it that way then",
    "no wait, I meant the other one, sorry",
    "that's great, thank you so much for the help",
    "can you say that again but a bit shorter",
    "hmm I'm not sure, let me think about it",
    "yes please and then show me what changed",
    "good morning, what can you do for me today",
)


@dataclass(frozen=True)
class Probe:
    """One message. `expect` is a path, "" for nothing, None for unscored."""

    text: str
    expect: str | None = None


@dataclass(frozen=True)
class Warning:  # noqa: A001 - a line of this report, never raised
    """Something about the messages file. `private` is a path or a message."""

    what: str
    private: str = ""

    def text(self, *, redact: bool) -> str:
        if not self.private:
            return self.what
        return f"{self.what}: {'(withheld)' if redact else self.private}"


@dataclass
class Result:
    probe: Probe
    candidates: list[Candidate] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def dense(self) -> bool:
        return any(c.dense_rank is not None for c in self.candidates)


def clean_path(path: str) -> str:
    """A path as the search reports it: relative to the workspace root."""
    path = path.strip().lstrip("/")
    return path.removeprefix("memory/")


def parse_messages(text: str) -> list[Probe]:
    probes = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        message, arrow, expect = line.rpartition(ARROW)
        if not arrow:
            probes.append(Probe(line))
            continue
        expect = expect.strip()
        probes.append(
            Probe(message.strip(), "" if expect == NOTHING else clean_path(expect))
        )
    return probes


def with_chat(probes: list[Probe]) -> list[Probe]:
    have = {p.text for p in probes}
    return [*probes, *(Probe(text, "") for text in CHAT if text not in have)]


def describe_database(url: str) -> str:
    """Host and database name. Never the credentials."""
    parts = urlsplit(url)
    return f"{parts.hostname or '?'}{parts.path or ''}"


class Names:
    """Paths and messages as printed: themselves, or numbered stand-ins."""

    def __init__(self, *, redact: bool) -> None:
        self.redact = redact
        self._pages: dict[str, str] = {}

    def page(self, path: str) -> str:
        if not self.redact:
            return path
        if path not in self._pages:
            self._pages[path] = f"page-{len(self._pages) + 1:02d}"
        return self._pages[path]

    def message(self, number: int, text: str) -> str:
        if not self.redact:
            return repr(text)
        return f"message {number} ({len(text.split())} words)"


def nearest(candidates: list[Candidate]) -> list[tuple[str, float]]:
    """Each page once, at its nearest chunk, nearest first."""
    best: dict[str, float] = {}
    for c in candidates:
        if c.distance is not None and c.distance < best.get(c.path, 9.0):
            best[c.path] = c.distance
    return sorted(best.items(), key=lambda item: item[1])


def reachable(candidates: list[Candidate], path: str) -> float | None:
    """The distance at which a ceiling would offer this page, or None.

    The rule offers on distance only from the dense half's top
    `AGREE_WITHIN` chunks. A page ranked below that is offered at no ceiling,
    however near it is, so its distance says nothing about where to set one.
    """
    from app import related  # noqa: PLC0415 - after .env is loaded

    within = [
        c.distance
        for c in candidates
        if c.path == path
        and c.distance is not None
        and c.dense_rank is not None
        and c.dense_rank <= related.AGREE_WITHIN
    ]
    return min(within, default=None)


def offered(candidates: list[Candidate], ceiling: float | None, max_pages: int) -> dict:
    """What `related.select` offers: every path, with why (a guide has none)."""
    from app import related  # noqa: PLC0415 - after .env is loaded

    offer = related.select(candidates, max_pages=max_pages, max_distance=ceiling)
    return {
        **{p.path: p.why for p in offer.pages},
        **dict.fromkeys(offer.guides, "guide"),
    }


def _span(values: list[float]) -> str:
    if not values:
        return "none"
    return (
        f"min {min(values):.3f}, median {statistics.median(values):.3f}, "
        f"max {max(values):.3f}"
    )


@dataclass(frozen=True)
class Row:
    """One line of the table: what the rule offers at one ceiling."""

    ceiling: float | None
    found: int
    noisy: int
    others: int


def tally(results: list[Result], ceiling: float | None, max_pages: int) -> Row:
    found = noisy = others = 0
    for r in results:
        got = offered(r.candidates, ceiling, max_pages)
        expect = r.probe.expect
        if expect:
            found += expect in got
            others += len([p for p in got if p != expect])
        elif expect == "":
            noisy += bool(got)
    return Row(ceiling, found, noisy, others)


def verdict(rows: list[Row], wanted: int) -> str:
    """One sentence on which ceilings to consider, read off the table.

    From the rows and nothing else, because the rows go through
    `related.select`. A sentence worked out from distances alone disagreed
    with them twice: a page both halves agree on is offered at any distance,
    and a third page from one folder is offered at none.
    """
    unset, tried = rows[0], rows[1:]
    best = max(row.found for row in rows)
    if best == unset.found:
        return (
            f"no ceiling tried offers a right page the rule does not already "
            f"offer with none ({unset.found} of {wanted})"
        )
    quiet = [
        f"{row.ceiling:.2f}"
        for row in tried
        if row.found == best and row.noisy <= unset.noisy
    ]
    if not quiet:
        return (
            f"no ceiling tried offers the most right pages ({best} of {wanted}) "
            "without also offering more to a message that should find nothing"
        )
    return (
        f"the most right pages ({best} of {wanted}), with no more offered to a "
        f"message that should find nothing, at: {', '.join(quiet)}"
    )


def summarise(
    results: list[Result], *, ceiling: float | None, max_pages: int
) -> list[str]:
    """The lines that decide a ceiling. No path and no message in them."""
    wanted = [r for r in results if r.probe.expect]
    nothing = [r for r in results if r.probe.expect == ""]
    lines = ["", "=== summary ==="]

    right = []
    unseen = 0
    for r in wanted:
        at = reachable(r.candidates, r.probe.expect or "")
        if at is None:
            unseen += 1
        else:
            right.append(at)
    floor = [n[0][1] for r in nothing if (n := nearest(r.candidates))]
    lines.append(f"messages with a page to find: {len(wanted)}")
    lines.append(f"  distance to that page: {_span(right)}")
    if unseen:
        lines.append(f"  outside the dense top ten, so offered at no ceiling: {unseen}")
    lines.append(f"messages that should find nothing: {len(nothing)}")
    lines.append(f"  distance to the nearest page: {_span(floor)}")

    rows = [tally(results, value, max_pages) for value in (None, *CEILINGS)]
    lines.append("")
    lines.append("ceiling   right page offered   offered something   other pages")
    lines.append("          (of those to find)   (should be none)")
    for row in rows:
        label = "unset" if row.ceiling is None else f"{row.ceiling:.2f}"
        mark = "  <- configured" if row.ceiling == ceiling else ""
        lines.append(
            f"{label:>7}   {row.found:>3} of {len(wanted):<12}   "
            f"{row.noisy:>3} of {len(nothing):<11}   {row.others:>5}{mark}"
        )
    if wanted and nothing:
        lines.append("")
        lines.append(verdict(rows, len(wanted)))

    took = [r.seconds for r in results]
    if took:
        lines.append("")
        lines.append(
            f"lookup time from this machine: median {statistics.median(took):.2f}s, "
            f"max {max(took):.2f}s over {len(took)} messages"
        )
    fell_back = sum(1 for r in results if r.candidates and not r.dense)
    if fell_back:
        lines.append(
            f"{fell_back} message(s) got no dense ranks: the embedding call was "
            "slow or refused, and the app would have used the wording rule"
        )
    return lines


def describe(number: int, r: Result, names: Names, ceiling: float | None) -> list[str]:
    terms = r.candidates[0].terms if r.candidates else 0
    mode = "hybrid" if r.dense else "lexical"
    lines = [
        "",
        f"[{number}] {names.message(number, r.probe.text)}  "
        f"({terms} terms, {r.seconds:.2f}s, {mode})",
    ]
    expect = r.probe.expect
    if expect:
        chunks = [c for c in r.candidates if c.path == expect]
        if not chunks:
            lines.append(f"    expected {names.page(expect)}: not among the candidates")
        else:
            dense = min((c.dense_rank for c in chunks if c.dense_rank), default=None)
            lexical = min(
                (c.lexical_rank for c in chunks if c.lexical_rank), default=None
            )
            at = min(
                (c.distance for c in chunks if c.distance is not None), default=None
            )
            shared = max(c.matched for c in chunks)
            lines.append(
                f"    expected {names.page(expect)}: dense #{dense}, "
                f"lexical #{lexical}, distance "
                f"{'-' if at is None else format(at, '.3f')}, "
                f"{shared} shared word(s)"
            )
    elif expect == "":
        lines.append("    expected: nothing")
    near = nearest(r.candidates)[:NEAREST_SHOWN]
    if near:
        lines.append(
            "    nearest: " + ", ".join(f"{names.page(p)} {d:.3f}" for p, d in near)
        )
    got = offered(r.candidates, ceiling, MAX_PAGES)
    label = "unset" if ceiling is None else f"{ceiling:.2f}"
    lines.append(
        f"    offered at {label}: "
        + (", ".join(f"{names.page(p)} ({why})" for p, why in got.items()) or "nothing")
    )
    return lines


async def measure(probes: list[Probe], url: str) -> tuple[list[Result], list[Warning]]:
    """Run every probe through `search.candidates` on a read-only connection.

    Returns the results and any warnings about the probes themselves.
    """
    import asyncpg  # noqa: PLC0415 - the app's dependency, not this file's

    from app import embed, kb, related, search  # noqa: PLC0415 - after .env

    conn = await asyncpg.connect(
        url,
        timeout=20,
        server_settings={
            "default_transaction_read_only": "on",
            "statement_timeout": str(STATEMENT_TIMEOUT_MS),
            "application_name": "related-fit",
        },
    )
    try:
        if await conn.fetchval("SHOW transaction_read_only") != "on":
            msg = "the connection is not read-only; refusing to run anything on it"
            raise RuntimeError(msg)
        has_vectors = await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'kb_chunks' AND column_name = 'embedding'"
        )
        embedded = (
            await conn.fetchval("SELECT count(embedding) FROM kb_chunks")
            if has_vectors
            else 0
        )
        known = {
            r["path"]
            for r in await conn.fetch(
                kb.PATHS_CTE + "SELECT path FROM paths WHERE filetype = 'file'"
            )
        }
        # A page that is not there, or that the rule never offers, cannot be
        # found at any ceiling. Scoring it would lower every row alike, so
        # the message is still run and reported, and left out of the count.
        # A message under four words is one the app never looks up or
        # embeds (`related.worth_asking`), so it is not sent here either.
        warnings: list[Warning] = []
        scored = []
        for p in probes:
            if not related.worth_asking(p.text):
                warnings.append(
                    Warning("too short for the app to look up, so not sent", p.text)
                )
                continue
            problem = ""
            if p.expect and p.expect not in known:
                problem = "no such page in this wiki"
            elif p.expect and not related._offerable(p.expect):  # noqa: SLF001
                problem = "never offered, by design"
            if problem:
                warnings.append(Warning(f"{problem}, so not scored", p.expect or ""))
            scored.append(Probe(p.text) if problem else p)
        probes = scored

        async def read_only_fetch(sql: str, *args: Any) -> list:
            return await conn.fetch(sql, *args)

        # The app's own statement and its own one-second embedding bound,
        # with the pool swapped for the connection above. `search.start()` is
        # what normally sets the state, and it creates tables.
        kb.fetch = read_only_fetch  # ty: ignore[invalid-assignment]
        search._state = (  # noqa: SLF001
            "hybrid" if embed.enabled() and embedded else "lexical"
        )
        if search._state == "lexical":  # noqa: SLF001
            why = "VOYAGE_API_KEY is not set" if embedded else "no chunk is embedded"
            warnings.append(
                Warning(f"lexical only ({why}), so there are no distances to fit")
            )
        results = []
        for p in probes:
            started = time.perf_counter()
            got = await search.candidates(
                p.text[: related.QUERY_CHARS], never=related.NEVER_OFFERED
            )
            results.append(Result(p, got, time.perf_counter() - started))
        return results, warnings
    finally:
        await conn.close()


def configured_ceiling() -> float | None:
    """What fly.toml ships, so the report marks the row production runs."""
    try:
        env = tomllib.loads((REPO / "fly.toml").read_text()).get("env", {})
        return float(env["RELATED_MAX_DISTANCE"])
    except (OSError, KeyError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure the related-pages rule against a real wiki, read-only."
    )
    parser.add_argument("messages", type=Path, help="one message per line")
    parser.add_argument(
        "--redact", action="store_true", help="print no path and no message"
    )
    parser.add_argument(
        "--no-chat", action="store_true", help="leave the built-in chit-chat out"
    )
    parser.add_argument(
        "--ceiling",
        type=float,
        default=None,
        help="the distance to report each message at (default: fly.toml's)",
    )
    args = parser.parse_args(argv)

    from dotenv import load_dotenv  # noqa: PLC0415 - the app's dependency

    load_dotenv(REPO / ".env")
    from app.config import config  # noqa: PLC0415 - reads the environment at import

    if not config.kb_database_url:
        print("KB_DATABASE_URL is not set, here or in .env", file=sys.stderr)
        return 2
    probes = parse_messages(args.messages.read_text())
    if not args.no_chat:
        probes = with_chat(probes)
    if not probes:
        print(f"{args.messages} holds no message", file=sys.stderr)
        return 2
    ceiling = args.ceiling if args.ceiling is not None else configured_ceiling()

    logging.basicConfig(level=logging.WARNING)
    # Which database was measured is for the person running this. Output
    # made to be shared does not say.
    database = (
        "(withheld)" if args.redact else describe_database(config.kb_database_url)
    )
    print(f"database: {database} (read-only)")
    print(f"embedding model: {config.voyage_model}")

    results, warnings = asyncio.run(measure(probes, config.kb_database_url))
    print(f"{len(results)} messages, each sent to Voyage to be embedded")
    names = Names(redact=args.redact)
    for warning in warnings:
        print(f"warning: {warning.text(redact=args.redact)}")
    for number, result in enumerate(results, 1):
        print("\n".join(describe(number, result, names, ceiling)))
    print("\n".join(summarise(results, ceiling=ceiling, max_pages=MAX_PAGES)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
