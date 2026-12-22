"""The reranker app/search.py puts between the fusion query and the agent.

`rerank` is pure and is table-tested here. The rest pins the three promises
docs/decisions/0022 makes about it:

- with the purpose off, or on any failure, the agent gets exactly what it got
  before - same hits, same order, nothing omitted;
- in shadow mode it also gets exactly that, and does not wait for an answer
  nothing will act on;
- a trim is announced, and never trims below RERANK_KEEP_AT_LEAST.

The search itself is faked - the fusion SQL has its own coverage in the
container tier - and Jev is faked at `decide.ask`, one layer above the HTTP
client tests/test_decide.py covers.
"""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
from claude_agent_sdk.types import AssistantMessage, TextBlock, ToolUseBlock

from app import decide, search, turns
from app.config import JEV_PURPOSES
from app.search import Hit, render_results, rerank


def _hit(path: str, heading: str = "", **kw) -> Hit:
    defaults: dict[str, Any] = {
        "path": path,
        "heading": heading,
        "snippet": "a snippet",
        "score": 0.5,
        "dense_rank": None,
        "lexical_rank": 1,
        "content": f"the whole chunk of {path}",
    }
    defaults.update(kw)
    return Hit(**defaults)


POOL = [_hit(f"wiki/{name}.md") for name in ("a", "b", "c", "d", "e", "f")]


def _paths(hits):
    return [h.path for h in hits]


# --- rerank: pure -----------------------------------------------------------


def test_rerank_orders_by_relevance_and_records_it():
    hits, omitted = rerank(POOL[:3], [0.4, 0.9, 0.6], limit=3)

    assert _paths(hits) == ["wiki/b.md", "wiki/c.md", "wiki/a.md"]
    assert [h.relevance for h in hits] == [0.9, 0.6, 0.4]
    assert omitted == 0


def test_ties_keep_the_fused_order():
    hits, _ = rerank(POOL[:4], [0.5, 0.5, 0.9, 0.5], limit=4)

    assert _paths(hits) == ["wiki/c.md", "wiki/a.md", "wiki/b.md", "wiki/d.md"]


def test_a_candidate_from_beyond_the_limit_can_be_promoted_into_it():
    """The whole point of overfetching: RRF's ninth may be the right answer."""
    hits, _ = rerank(POOL, [0.5, 0.5, 0.5, 0.5, 0.5, 0.99], limit=2)

    assert _paths(hits) == ["wiki/f.md", "wiki/a.md"]


def test_low_relevance_passages_are_dropped_and_counted():
    hits, omitted = rerank(POOL, [0.9, 0.8, 0.7, 0.6, 0.1, 0.05], limit=6)

    assert _paths(hits) == ["wiki/a.md", "wiki/b.md", "wiki/c.md", "wiki/d.md"]
    assert omitted == 2


def test_at_least_three_survive_however_poorly_they_score():
    """An empty result reads as "the wiki has nothing", which Jev cannot know."""
    hits, omitted = rerank(POOL, [0.01] * 6, limit=6)

    assert len(hits) == search.RERANK_KEEP_AT_LEAST
    assert omitted == 3


def test_omitted_counts_only_what_the_caller_would_have_been_shown():
    """Candidates beyond `limit` were never going to be returned at all."""
    _, omitted = rerank(POOL, [0.9, 0.9, 0.9, 0.9, 0.1, 0.1], limit=4)

    assert omitted == 0


def test_rerank_does_not_mutate_the_pool():
    rerank(POOL[:2], [0.1, 0.9], limit=2)

    assert all(h.relevance is None for h in POOL)


def test_a_relevance_list_of_the_wrong_length_is_an_error_not_a_guess():
    with pytest.raises(ValueError, match="zip"):
        rerank(POOL[:3], [0.5, 0.5], limit=3)


# --- rendering --------------------------------------------------------------


def test_an_omission_is_announced_and_points_at_grep():
    text = render_results([_hit("wiki/a.md")], "q", "hybrid", omitted=2)

    assert "2 lower-relevance passages omitted" in text
    assert "Grep" in text


def test_one_omission_is_singular():
    text = render_results([_hit("wiki/a.md")], "q", "hybrid", omitted=1)

    assert "1 lower-relevance passage omitted" in text


def test_no_omission_no_note():
    assert "omitted" not in render_results([_hit("wiki/a.md")], "q", "hybrid")


def test_relevance_is_shown_beside_the_provenance():
    text = render_results([_hit("wiki/a.md", relevance=0.934)], "q", "hybrid")

    assert "[lexical #1; relevance 0.93]" in text


def test_a_hit_nothing_reranked_shows_no_relevance():
    text = render_results([_hit("wiki/a.md")], "q", "hybrid")

    assert "[lexical #1]" in text


def test_the_chunk_text_sent_to_the_reranker_is_never_rendered():
    text = render_results([_hit("wiki/a.md")], "q", "hybrid")

    assert "the whole chunk" not in text


# --- rank_for_agent ---------------------------------------------------------


def _config(*, enforce=()) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        typesafe_api_key="k",
        jev_model="jev-1.14.0",
        jev_purposes=list(JEV_PURPOSES),
        jev_enforce=list(enforce),
    )


class _Store:
    def __init__(self):
        self.decisions = []
        self.outcomes = {}

    async def record_decision(self, decision_id, purpose, *args, **kwargs):
        self.decisions.append({"id": decision_id, "purpose": purpose, **kwargs})
        self.verdict = args[-1]

    async def set_decision_outcome(self, decision_id, outcome):
        self.outcomes[decision_id] = outcome

    async def reflect_skips_since_reflection(self):
        return 0


@pytest.fixture
def store():
    fake = _Store()
    decide.attach_store(fake)
    search.forget_rerank()
    yield fake
    decide.attach_store(None)
    search.forget_rerank()


def _fake_search(monkeypatch, pool):
    calls = []

    async def fake(query_text, limit=8, *, fetch=None):
        calls.append((query_text, limit, fetch))
        return pool[: max(limit, fetch or 0)]

    monkeypatch.setattr(search, "search", fake)
    return calls


def _fake_jev(monkeypatch, relevance):
    """Answer p0..pn with `relevance`; None makes the call fail."""
    asked = []

    async def fake_ask(state, questions, *, purpose, **_bounds):
        asked.append((state, questions, purpose))
        if relevance is None:
            return None
        return decide.Answers(
            model="jev-1.14.0",
            input_tokens=100,
            answers={f"p{i}": {"noul": p} for i, p in enumerate(relevance)},
        )

    monkeypatch.setattr(decide, "ask", fake_ask)
    return asked


async def _rank(query="tea", limit=3):
    result = await search.rank_for_agent(query, limit)
    # Shadow mode asks on a detached task; let it finish before asserting.
    await asyncio.gather(*turns._background)
    return result


def test_with_the_purpose_off_the_search_is_untouched(monkeypatch):
    calls = _fake_search(monkeypatch, POOL)
    asked = _fake_jev(monkeypatch, [0.1] * 6)

    hits, omitted = asyncio.run(_rank())

    assert _paths(hits) == ["wiki/a.md", "wiki/b.md", "wiki/c.md"]
    assert omitted == 0
    assert calls == [("tea", 3, None)]  # no overfetch either
    assert asked == []


def test_shadow_mode_returns_the_fused_order_and_logs_what_jev_would_do(
    monkeypatch, store
):
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, [0.1, 0.2, 0.3, 0.9, 0.8, 0.7])

    hits, omitted = asyncio.run(_rank())

    assert _paths(hits) == ["wiki/a.md", "wiki/b.md", "wiki/c.md"]
    assert all(h.relevance is None for h in hits)
    assert omitted == 0
    (logged,) = store.decisions
    assert logged["purpose"] == "search"
    assert store.verdict == "reordered"
    assert logged["acted"] is False


def test_shadow_mode_does_not_wait_for_the_answer(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    release = asyncio.Event()

    async def slow_ask(*args, **kwargs):
        await release.wait()

    monkeypatch.setattr(decide, "ask", slow_ask)

    async def run():
        hits, _ = await asyncio.wait_for(search.rank_for_agent("tea", 3), 1)
        release.set()
        await asyncio.gather(*turns._background)
        return hits

    assert _paths(asyncio.run(run())) == ["wiki/a.md", "wiki/b.md", "wiki/c.md"]


def test_enforce_mode_reorders_trims_and_says_what_it_did(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    calls = _fake_search(monkeypatch, POOL)
    asked = _fake_jev(monkeypatch, [0.1, 0.2, 0.25, 0.9, 0.8, 0.1])

    hits, omitted = asyncio.run(_rank(limit=4))

    assert calls == [("tea", 4, 12)]
    # d and e are relevant; c is the best of the rest and survives only
    # because three always do; b made the top four and was dropped.
    assert _paths(hits) == ["wiki/d.md", "wiki/e.md", "wiki/c.md"]
    assert omitted == 1
    (logged,) = store.decisions
    assert logged["acted"] is True
    assert logged["detail"]["omitted"] == 1
    # The query is the state; each passage rides in its own question.
    state, questions, purpose = asked[0]
    assert (state, purpose) == ("tea", "search")
    assert "the whole chunk of wiki/d.md" in questions["p3"]["instructions"]


def test_the_log_holds_references_and_probabilities_never_the_text(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, [0.9, 0.8, 0.7, 0.6, 0.5, 0.4])

    asyncio.run(_rank())

    detail = store.decisions[0]["detail"]
    assert "the whole chunk" not in repr(detail)
    assert "tea" not in repr(detail)
    assert detail["candidates"][0] == {
        "path": "wiki/a.md",
        "heading": "",
        "rrf_rank": 1,
        "relevance": 0.9,
    }


def test_agreeing_with_the_fused_order_is_logged_as_agreement(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, [0.9, 0.8, 0.7, 0.6, 0.5, 0.4])

    hits, _ = asyncio.run(_rank())

    assert _paths(hits) == ["wiki/a.md", "wiki/b.md", "wiki/c.md"]
    assert store.verdict == "rrf"
    assert store.decisions[0]["acted"] is False


def test_no_answer_keeps_the_fused_order_even_when_enforcing(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, None)

    hits, omitted = asyncio.run(_rank())

    assert _paths(hits) == ["wiki/a.md", "wiki/b.md", "wiki/c.md"]
    assert omitted == 0
    assert store.decisions == []


def test_one_unreadable_probability_discards_the_whole_answer(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, [0.9, "high", 0.7, 0.6, 0.5, 0.4])

    hits, _ = asyncio.run(_rank())

    assert _paths(hits) == ["wiki/a.md", "wiki/b.md", "wiki/c.md"]
    assert store.decisions == []


def test_a_single_result_is_not_worth_a_request(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _fake_search(monkeypatch, POOL[:1])
    asked = _fake_jev(monkeypatch, [0.9])

    hits, _ = asyncio.run(_rank())

    assert _paths(hits) == ["wiki/a.md"]
    assert asked == []


def test_a_reranker_that_raises_costs_nothing(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _fake_search(monkeypatch, POOL)

    async def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(decide, "ask", boom)

    hits, omitted = asyncio.run(_rank())

    assert _paths(hits) == ["wiki/a.md", "wiki/b.md", "wiki/c.md"]
    assert omitted == 0


# --- the free label: which result the agent opened ---------------------------


def test_path_ranks_take_a_files_best_passage_in_each_ordering():
    pool = [
        _hit("wiki/a.md", "Intro"),
        _hit("wiki/b.md"),
        _hit("wiki/a.md", "Method"),
    ]

    ranks = search._path_ranks(pool, [0.2, 0.5, 0.9])

    assert ranks == {"wiki/a.md": (1, 1), "wiki/b.md": (2, 2)}


def _reads(path: str) -> AssistantMessage:
    return AssistantMessage(
        content=[
            TextBlock(text="Opening it."),
            ToolUseBlock(id="t1", name="Read", input={"file_path": path}),
        ],
        model="m",
    )


def _search_then_read(monkeypatch, relevance, path):
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, relevance)

    async def run():
        await _rank()
        search.observe_message(_reads(path))
        # A second read must not relabel the same decision.
        search.observe_message(_reads("/mnt/kb/memory/wiki/a.md"))
        await asyncio.gather(*turns._background)  # the label is written detached

    asyncio.run(run())


# With limit 3 over six candidates, this relevance makes Jev's order a, c, b:
# `a` is first in both, `b` and `c` swap places, and d-f are outside both.
SWAPPED = [0.9, 0.5, 0.8, 0.1, 0.1, 0.1]


@pytest.mark.parametrize(
    ("rrf", "jev", "limit", "expected"),
    [
        (3, 2, 3, "jev_better"),
        (2, 3, 3, "rrf_better"),
        (2, 2, 3, "tie"),
        (1, 3, 3, "set_aside"),  # first in RRF's order
        (3, 1, 3, "set_aside"),  # first in Jev's
        (1, 1, 3, "set_aside"),
        (4, 2, 3, "set_aside"),  # RRF would not have shown it
        (2, 4, 3, "set_aside"),  # Jev would not have
    ],
)
def test_the_label_is_a_function_of_the_two_ranks(rrf, jev, limit, expected):
    assert search.outcome_label(rrf, jev, limit) == expected


@pytest.mark.parametrize(("rrf", "jev"), [(3, 2), (2, 3), (2, 2)])
def test_a_file_jev_would_have_trimmed_is_set_aside_whatever_its_rank(rrf, jev):
    assert search.outcome_label(rrf, jev, 8, jev_shows=False) == "set_aside"


def test_swapping_the_orderings_swaps_the_label_and_nothing_else():
    """The agent is shown RRF's order in shadow and Jev's once enforced. A
    label that leans toward either - by counting the shown ordering's easy
    first hit, or by discarding only that - would read two equally good
    orderings as a lead for one of them, and flip when enforcement began.

    This holds among files Jev would show, which is what the default
    `jev_shows=True` means. The trim is Jev's alone - RRF drops nothing - so
    a trimmed file has no mirror image to swap with; it is set aside on both
    sides of the swap, which the test above pins."""
    mirror = {"jev_better": "rrf_better", "rrf_better": "jev_better"}
    limit = 8
    for rrf in range(1, 25):
        for jev in range(1, 25):
            label = search.outcome_label(rrf, jev, limit)
            assert search.outcome_label(jev, rrf, limit) == mirror.get(label, label)


def test_reading_a_result_jev_ranked_higher_is_credited_to_jev(monkeypatch, store):
    _search_then_read(monkeypatch, SWAPPED, "/mnt/kb/memory/wiki/c.md")

    (outcome,) = store.outcomes.values()
    assert outcome == {
        "result": "jev_better",
        "read": "wiki/c.md",
        "rrf_rank": 3,
        "jev_rank": 2,
        "jev_shows": True,
        "shown_rank": 3,
    }


def test_reading_a_result_rrf_ranked_higher_is_credited_to_rrf(monkeypatch, store):
    _search_then_read(monkeypatch, SWAPPED, "/mnt/kb/memory/wiki/b.md")

    (outcome,) = store.outcomes.values()
    assert outcome["result"] == "rrf_better"
    assert (outcome["rrf_rank"], outcome["jev_rank"]) == (2, 3)
    assert outcome["shown_rank"] == 2


def test_reading_the_first_hit_is_credited_to_neither(monkeypatch, store):
    _search_then_read(monkeypatch, SWAPPED, "/mnt/kb/memory/wiki/a.md")

    (outcome,) = store.outcomes.values()
    assert outcome["result"] == "set_aside"
    assert outcome["shown_rank"] == 1


def test_a_result_only_one_ordering_would_show_is_credited_to_neither(
    monkeypatch, store
):
    """d.md is fourth under RRF, so it was not shown; Jev puts it first. The
    agent finding it anyway looks like Jev's best case, and the mirror of it
    under enforcement is a file the agent could not see at all."""
    _search_then_read(
        monkeypatch, [0.1, 0.2, 0.3, 0.9, 0.8, 0.7], "/mnt/kb/memory/wiki/d.md"
    )

    (outcome,) = store.outcomes.values()
    assert outcome["result"] == "set_aside"
    assert (outcome["rrf_rank"], outcome["jev_rank"]) == (4, 1)
    assert outcome["shown_rank"] is None


# Limit 6 over six candidates. Jev agrees with RRF's order and scores the
# last three under RERANK_DROP_BELOW, so enforcement would show a, b, c only.
TRIMMED = [0.9, 0.8, 0.7, 0.1, 0.05, 0.05]


def _search_six_then_read(monkeypatch, relevance, path):
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, relevance)

    async def run():
        await _rank(limit=6)
        search.observe_message(_reads(path))
        await asyncio.gather(*turns._background)

    asyncio.run(run())


def test_a_read_of_a_passage_jev_would_have_trimmed_is_credited_to_neither(
    monkeypatch, store
):
    """d.md is fourth in both orderings and inside the limit, so by rank
    alone this read is a `tie`. But Jev scored it 0.1: an enforcing rerank
    drops it, and a file Jev would not have shown is no evidence about how
    well Jev's ordering serves (img-mx6)."""
    _search_six_then_read(monkeypatch, TRIMMED, "/mnt/kb/memory/wiki/d.md")

    (outcome,) = store.outcomes.values()
    assert outcome["result"] == "set_aside"
    assert (outcome["rrf_rank"], outcome["jev_rank"]) == (4, 4)
    assert outcome["jev_shows"] is False


def test_a_low_score_inside_the_kept_three_is_still_compared(monkeypatch, store):
    """The trim never goes below RERANK_KEEP_AT_LEAST, so a poorly scored
    file in Jev's top three is one enforcement would still show."""
    _search_six_then_read(
        monkeypatch, [0.25, 0.1, 0.2, 0.05, 0.05, 0.05], "/mnt/kb/memory/wiki/b.md"
    )

    (outcome,) = store.outcomes.values()
    assert outcome["result"] == "rrf_better"
    assert (outcome["rrf_rank"], outcome["jev_rank"]) == (2, 3)
    assert outcome["jev_shows"] is True


def test_what_jev_would_show_is_whatever_the_enforcing_rerank_returns(
    monkeypatch, store
):
    """Not a second copy of the trim rule: the label reads the paths out of
    rerank()'s own result, so changing the rule changes both together."""
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, TRIMMED)

    async def run():
        await _rank(limit=6)

    asyncio.run(run())

    kept, omitted = rerank(POOL, TRIMMED, 6)
    assert omitted == 3
    pending = search._pending_rerank
    assert pending is not None
    assert pending.jev_shows == frozenset(_paths(kept))


def test_the_limit_is_logged_so_a_label_can_be_recomputed(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, TRIMMED)

    asyncio.run(_rank(limit=6))

    assert store.decisions[0]["detail"]["limit"] == 6


def test_the_label_does_not_change_when_jevs_order_is_the_one_shown(monkeypatch, store):
    """Same ranks as the shadow case above, read under enforcement."""
    monkeypatch.setattr(decide, "config", _config(enforce=["search"]))
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, SWAPPED)

    async def run():
        hits, _ = await _rank()
        assert _paths(hits) == ["wiki/a.md", "wiki/c.md", "wiki/b.md"]
        search.observe_message(_reads("/mnt/kb/memory/wiki/c.md"))
        await asyncio.gather(*turns._background)

    asyncio.run(run())

    (outcome,) = store.outcomes.values()
    assert outcome["result"] == "jev_better"
    assert outcome["shown_rank"] == 2  # second in the list actually shown


def test_reading_something_the_search_never_returned_settles_nothing(
    monkeypatch, store
):
    _search_then_read(
        monkeypatch, [0.9, 0.8, 0.7, 0.6, 0.5, 0.4], "/mnt/kb/memory/wiki/zzz.md"
    )

    # The first read matched nothing; the helper's second read of a.md did.
    (outcome,) = store.outcomes.values()
    assert outcome["read"] == "wiki/a.md"
    assert outcome["result"] == "set_aside"


@pytest.mark.parametrize(
    ("candidate", "read"),
    [
        ("GUIDE.md", "/mnt/kb/memory/recipes/GUIDE.md"),
        ("wiki/a.md", "/mnt/kb/memory/archive/wiki/a.md"),
        ("wiki/a.md", "/work/dev/wiki/a.md"),
    ],
)
def test_a_deeper_file_of_the_same_name_is_not_the_search_result(
    monkeypatch, store, candidate, read
):
    """`recipes/GUIDE.md` is read before every write into that directory; a
    suffix match called that "opening the root GUIDE.md the search found"."""
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, [_hit(candidate), _hit("wiki/z.md")])
    _fake_jev(monkeypatch, [0.9, 0.8])

    async def run():
        await _rank()
        search.observe_message(_reads(read))
        await asyncio.gather(*turns._background)

    asyncio.run(run())

    assert store.outcomes == {}
    assert search._pending_rerank is not None  # still waiting for the real read


def test_a_path_that_merely_ends_the_same_way_is_not_a_match(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, [0.9, 0.8, 0.7, 0.6, 0.5, 0.4])

    async def run():
        await _rank()
        search.observe_message(_reads("/mnt/kb/memory/other-wiki/a.md"))
        await asyncio.gather(*turns._background)

    asyncio.run(run())

    assert store.outcomes == {}


def test_a_new_turn_forgets_a_search_nobody_followed_up(monkeypatch, store):
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, [0.9, 0.8, 0.7, 0.6, 0.5, 0.4])

    async def run():
        await _rank()
        search.forget_rerank()
        search.observe_message(_reads("/mnt/kb/memory/wiki/a.md"))
        await asyncio.gather(*turns._background)

    asyncio.run(run())

    assert store.outcomes == {}


def test_an_answer_that_arrives_after_the_turn_ended_is_not_the_next_turns(
    monkeypatch, store
):
    """A shadow rerank is detached, so Jev can answer once the next turn has
    begun. Its result must not sit in that turn's slot, where the turn's first
    Read would be credited to a search it never made."""
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    release = asyncio.Event()

    async def slow_ask(state, questions, *, purpose, **_bounds):
        await release.wait()
        return decide.Answers(
            model="jev-1.14.0",
            input_tokens=100,
            answers={f"p{i}": {"noul": 0.5} for i in range(len(POOL))},
        )

    monkeypatch.setattr(decide, "ask", slow_ask)

    async def run():
        await search.rank_for_agent("tea", 3)  # turn A searches; Jev is slow
        search.forget_rerank()  # turn B starts
        release.set()
        await asyncio.gather(*turns._background)
        search.observe_message(_reads("/mnt/kb/memory/wiki/a.md"))  # B reads
        await asyncio.gather(*turns._background)

    asyncio.run(run())

    assert len(store.decisions) == 1  # the answer is still logged
    assert store.outcomes == {}  # and labelled by nobody
    assert search._pending_rerank is None


def test_the_label_is_written_without_holding_the_turn(monkeypatch, store):
    """observe_message runs in the turn's message loop; a stalled session
    database must cost a label, not the turn."""
    monkeypatch.setattr(decide, "config", _config())
    _fake_search(monkeypatch, POOL)
    _fake_jev(monkeypatch, [0.9, 0.8, 0.7, 0.6, 0.5, 0.4])
    stalled = asyncio.Event()

    async def never(decision_id, outcome):
        await stalled.wait()

    monkeypatch.setattr(store, "set_decision_outcome", never)

    async def run():
        await _rank()
        search.observe_message(_reads("/mnt/kb/memory/wiki/a.md"))  # returns
        pending = list(turns._background)
        stalled.set()
        await asyncio.gather(*pending)
        return len(pending)

    assert asyncio.run(run()) == 1


def test_observing_a_message_never_raises():
    search.observe_message(object())
    search.observe_message(None)
