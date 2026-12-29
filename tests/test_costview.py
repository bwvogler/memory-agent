"""app/costview.py: the Costs view's arithmetic, on rows with known answers.

Pure, so no database: each test builds the ledger rows `store.cost_rows`
would return and reads the dict `static/costs.js` paints.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app import costview

NOW = datetime(2026, 12, 29, 15, 0, tzinfo=UTC)


def _row(n: int = 0, **over) -> dict:
    row = {
        "turn_id": f"t{n}",
        "recorded_at": NOW - timedelta(hours=n),
        "kind": "chat",
        "outcome": "ok",
        "effort": "medium",
        "cost_usd": 0.10,
        "model_rounds": 2,
        "models": {
            "sonnet": {
                "cost_usd": 0.10,
                "input_tokens": 10,
                "cache_read_tokens": 9_000,
                "cache_write_tokens": 500,
                "output_tokens": 490,
            }
        },
        "input_tokens": 10,
        "cache_read_tokens": 9_000,
        "cache_write_tokens": 500,
        "cache_write_1h_tokens": 500,
        "output_tokens": 490,
        "conversation_id": "c1",
        "person": "a@example.test",
        "started_at": NOW - timedelta(hours=n, minutes=1),
        "ended_at": NOW - timedelta(hours=n),
        "prev_ended_at": NOW - timedelta(hours=n, minutes=5),
        "title": "Boiler",
        "skills": ["kb-curator"],
    }
    row.update(over)
    return row


def _params(**raw) -> costview.Params:
    return costview.normalise(raw, NOW)


def _check(view: dict, name: str) -> dict:
    (found,) = [c for c in view["checks"] if c["id"] == name]
    return found


# --- the knobs ---------------------------------------------------------------


def test_defaults_are_thirty_days_by_day_and_kind():
    p = _params()

    assert p.range == "30d"
    assert p.end == datetime(2026, 12, 30, tzinfo=UTC)
    assert p.start == datetime(2026, 11, 30, tzinfo=UTC)
    assert (p.bucket, p.group) == ("day", "kind")
    assert p.previous_start == datetime(2026, 10, 31, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw",
    [
        {"range": "forever"},
        {"bucket": "minute"},
        {"group": "turn_id; DROP TABLE turn_outcomes"},
        {"group": ["kind"]},
        {"from": "2026-12-20", "to": "2026-12-01"},
        {"from": "yesterday", "to": "2026-12-01"},
        # Each of these once broke the view: an overflow in the earlier
        # period's start, a third of a million empty bars, a period that has
        # not happened.
        {"from": "1000-01-01", "to": "2026-12-01"},
        {"from": "1100-01-01", "to": "2026-12-01", "bucket": "day"},
        {"from": "2026-12-01", "to": "2027-06-01"},
    ],
)
def test_a_value_the_view_does_not_offer_becomes_the_default(raw):
    p = _params(**raw)

    assert (p.range, p.group) == ("30d", "kind")
    assert p.bucket in costview.BUCKETS


def test_a_long_range_is_drawn_by_week_and_all_has_no_start():
    assert _params(range="90d").bucket == "week"
    everything = _params(range="all")
    assert everything.start is None
    assert everything.previous_start is None
    assert everything.bucket == "week"


def test_explicit_dates_are_inclusive_of_the_last_day():
    p = _params(**{"from": "2026-12-01", "to": "2026-12-07"})

    assert p.range == "custom"
    assert p.start is not None
    assert p.end - p.start == timedelta(days=7)
    assert p.as_dict()["to"] == "2026-12-07"


def test_filter_values_are_bounded_and_deduplicated():
    p = _params(kind=["chat", "chat", " ", 7, "x" * 500] + [f"k{i}" for i in range(50)])

    assert p.filters["kind"][:2] == ("chat", "x" * costview.MAX_VALUE_CHARS)
    assert len(p.filters["kind"]) == costview.MAX_FILTER_VALUES


# --- sums --------------------------------------------------------------------


def test_unknown_cost_is_counted_and_never_priced():
    rows = [_row(1), _row(2, cost_usd=None, models=None), _row(3, cost_usd=0.30)]

    t = costview.totals(rows)

    assert (t["turns"], t["costed"]) == (3, 2)
    assert t["cost_usd"] == pytest.approx(0.40)
    assert t["median_cost_usd"] == pytest.approx(0.20)


def test_cache_hit_share_is_read_over_the_whole_prompt():
    t = costview.totals([_row(1)])

    assert t["cache_hit_share"] == pytest.approx(9_000 / 9_510)
    assert costview.cache_hit_share({}) is None


def test_the_view_says_how_many_turns_a_filter_hid():
    rows = [_row(1), _row(2, kind="reflection"), _row(3, kind="reflection")]

    view = costview.build(rows, _params(kind=["reflection"]))

    assert (view["total"], view["shown"]) == (3, 2)
    assert view["summary"]["turns"] == 2
    # The choices are counted over the range, not over what the filter left,
    # or picking one value would remove every other from the list.
    assert {c["value"]: c["turns"] for c in view["choices"]["kind"]} == {
        "reflection": 2,
        "chat": 1,
    }


def test_the_range_before_is_summed_and_never_shown():
    rows = [_row(1), _row(24 * 40, cost_usd=0.50)]

    view = costview.build(rows, _params())

    assert view["total"] == 1
    assert view["previous"]["cost_usd"] == pytest.approx(0.50)
    assert [t["turn_id"] for t in view["turns"]] == ["t1"]
    assert costview.build(rows, _params(range="all"))["previous"] is None


# --- grouping ----------------------------------------------------------------


def test_a_turn_on_two_models_is_split_between_them_exactly():
    both = _row(
        1,
        cost_usd=0.12,
        models={
            "sonnet": {"cost_usd": 0.10, "output_tokens": 400},
            "haiku": {"cost_usd": 0.02, "output_tokens": 90},
        },
    )

    lines = {b["key"]: b for b in costview.breakdown([both], "model")}

    assert lines["sonnet"]["cost_usd"] == pytest.approx(0.10)
    assert lines["haiku"]["cost_usd"] == pytest.approx(0.02)
    assert lines["haiku"]["tokens"] == 90
    assert sum(b["cost_usd"] for b in lines.values()) == pytest.approx(0.12)


def test_skill_rows_overlap_and_the_series_says_so():
    rows = [_row(1, skills=["ingest", "kb-curator"]), _row(2, skills=[])]

    view = costview.build(rows, _params(group="skill"))

    assert {b["key"] for b in view["breakdown"]} == {
        "ingest",
        "kb-curator",
        "no skill read",
    }
    assert view["series"]["additive"] is False
    assert costview.build(rows, _params())["series"]["additive"] is True


def test_a_conversation_is_keyed_by_id_and_labelled_by_title():
    rows = [
        _row(1),
        _row(2, conversation_id="c2", title=None),
        _row(3, conversation_id=None),
    ]

    lines = {b["key"]: b["label"] for b in costview.breakdown(rows, "conversation")}

    assert lines == {"c1": "Boiler", "c2": "untitled", "none": "not in a conversation"}


def test_every_bucket_in_the_range_is_present_even_when_empty():
    view = costview.build([_row(1), _row(24 * 3)], _params(range="7d"))

    series = view["series"]
    assert len(series["buckets"]) == 7
    assert series["buckets"][-1] == "2026-12-29"
    (group,) = series["groups"]
    assert [p["turns"] for p in group["points"]] == [0, 0, 0, 1, 0, 0, 1]
    assert len(series["tokens"]) == 7


def test_the_tail_of_a_long_grouping_is_summed_into_one_series():
    rows = [
        _row(i, conversation_id=f"c{i}", title=f"T{i}", cost_usd=0.01 * (i + 1))
        for i in range(12)
    ]

    series = costview.build(rows, _params(group="conversation"))["series"]

    assert len(series["groups"]) == costview.MAX_SERIES + 1
    assert series["groups"][0]["key"] == "c11"
    rest = series["groups"][-1]
    assert (rest["key"], rest["label"]) == (costview.OTHER, "4 more")
    assert sum(p["turns"] for p in rest["points"]) == 4
    # Nothing is folded in the table.
    assert len(costview.build(rows, _params(group="conversation"))["breakdown"]) == 12


# --- one turn ----------------------------------------------------------------


def test_a_turn_line_names_the_person_and_carries_no_text():
    line = costview.turn_line(
        _row(1), lambda email: {"a@example.test": "Ana"}.get(email, email)
    )

    assert line["person"] == "Ana"
    assert line["seconds"] == 60
    assert line["minutes_since_last"] == pytest.approx(4)
    assert line["models"]["sonnet"]["cache_read_tokens"] == 9_000
    assert not {"prompt", "reply", "text", "data"} & set(line)


def test_a_turn_outside_a_conversation_has_no_clock_or_gap():
    line = costview.turn_line(
        _row(
            1,
            kind="reflection",
            conversation_id=None,
            person=None,
            started_at=None,
            ended_at=None,
            prev_ended_at=None,
        ),
        str,
    )

    assert (line["person"], line["seconds"], line["minutes_since_last"]) == (
        None,
        None,
        None,
    )


# --- checks ------------------------------------------------------------------


def test_every_check_is_listed_even_when_it_found_nothing():
    view = costview.build([], _params())

    assert [c["id"] for c in view["checks"]] == [
        "cold_resumes",
        "low_cache_hit",
        "round_heavy",
        "paid_for_nothing",
        "reflection",
        "scheduled",
        "other_models",
        "uncosted",
        "rate_outliers",
    ]
    assert {c["count"] for c in view["checks"]} == {0}


def test_a_turn_over_an_hour_after_the_last_is_a_cold_resume():
    warm = _row(1)
    cold = _row(2, prev_ended_at=NOW - timedelta(hours=5), cache_write_tokens=40_000)
    first = _row(3, prev_ended_at=None)

    check = _check(costview.build([warm, cold, first], _params()), "cold_resumes")

    assert check["count"] == 1
    assert check["turns"][0]["turn_id"] == "t2"
    assert check["note"] == "40,000 tokens written to cache again"


def test_a_warm_resume_that_missed_the_cache_is_flagged_and_a_cold_one_is_not():
    missed = _row(1, cache_read_tokens=100, cache_write_tokens=9_000)
    cold = _row(
        2,
        cache_read_tokens=100,
        cache_write_tokens=9_000,
        prev_ended_at=NOW - timedelta(hours=9),
    )

    check = _check(costview.build([missed, cold], _params()), "low_cache_hit")

    assert [t["turn_id"] for t in check["turns"]] == ["t1"]


def test_a_warm_resume_that_read_nothing_from_cache_is_the_worst_case_not_a_pass():
    """A share of exactly zero is falsy, and `or 1` once made it the one
    turn the check could not see."""
    nothing = _row(1, cache_read_tokens=0, cache_write_tokens=9_000)
    unknown = _row(
        2, input_tokens=0, cache_read_tokens=0, cache_write_tokens=0, output_tokens=5
    )

    check = _check(costview.build([nothing, unknown], _params()), "low_cache_hit")

    assert [t["turn_id"] for t in check["turns"]] == ["t1"]


def test_a_scheduled_run_resumes_nothing_so_it_is_neither_cold_nor_a_cache_miss():
    """It starts a session of its own, whatever the gap since the chat's last
    turn, and writing its prompt to the cache is not writing history again."""
    weekly = _row(
        1,
        kind="scheduled",
        prev_ended_at=NOW - timedelta(days=7),
        cache_read_tokens=0,
        cache_write_tokens=30_000,
    )
    soon = _row(
        2,
        kind="scheduled",
        cache_read_tokens=0,
        cache_write_tokens=30_000,
    )

    view = costview.build([weekly, soon], _params())

    assert _check(view, "cold_resumes")["count"] == 0
    assert _check(view, "low_cache_hit")["count"] == 0
    assert _check(view, "scheduled")["count"] == 2


def test_turns_and_rounds_cannot_be_stacked_by_model_though_money_can():
    """A two-model turn stands whole under each model: five of them are ten
    under the model split and five in all. The series says so, and the page
    draws the undivided total for those two measures."""
    two = {
        "sonnet": {"cost_usd": 0.06, "input_tokens": 5},
        "opus": {"cost_usd": 0.04, "input_tokens": 5},
    }
    rows = [_row(n, models=two, model_rounds=3) for n in range(1, 6)]

    by_model = costview.build(rows, _params(group="model"))["series"]
    by_kind = costview.build(rows, _params(group="kind"))["series"]

    assert (by_model["additive"], by_model["additive_counts"]) == (True, False)
    assert by_kind["additive_counts"] is True
    stacked = sum(p["turns"] for g in by_model["groups"] for p in g["points"])
    assert (stacked, sum(p["turns"] for p in by_model["total"])) == (10, 5)
    assert sum(p["model_rounds"] for p in by_model["total"]) == 15
    spend = sum(p["cost_usd"] for g in by_model["groups"] for p in g["points"])
    assert spend == pytest.approx(0.50)


def test_paid_for_nothing_is_everything_that_did_not_end_ok():
    rows = [
        _row(1),
        _row(2, outcome="reverted", cost_usd=0.40),
        _row(3, outcome="error"),
    ]

    check = _check(costview.build(rows, _params()), "paid_for_nothing")

    assert check["count"] == 2
    assert check["cost_usd"] == pytest.approx(0.50)
    assert check["turns"][0]["turn_id"] == "t2"


def test_round_heavy_takes_the_cut_off_turn_and_the_top_of_its_kind():
    rows = [_row(i, model_rounds=2) for i in range(10)]
    rows += [_row(10, model_rounds=30), _row(11, outcome="max_turns", model_rounds=1)]

    check = _check(costview.build(rows, _params()), "round_heavy")

    assert {t["turn_id"] for t in check["turns"]} == {"t10", "t11"}


def test_other_models_counts_only_what_the_side_model_cost():
    rows = [
        _row(1),
        _row(
            2,
            cost_usd=0.12,
            models={
                "sonnet": {"cost_usd": 0.10, "output_tokens": 400},
                "haiku": {"cost_usd": 0.02, "output_tokens": 90},
            },
        ),
    ]

    check = _check(costview.build(rows, _params()), "other_models")

    assert check["count"] == 1
    assert check["cost_usd"] == pytest.approx(0.02)


def test_a_turn_with_no_figure_is_unknown_not_free():
    check = _check(
        costview.build([_row(1), _row(2, cost_usd=None)], _params()), "uncosted"
    )

    assert (check["count"], check["cost_usd"]) == (1, 0)


def test_a_turn_charged_its_whole_session_stands_out_from_its_own_tokens():
    # The defect this check is for: the same small turn, recorded at the
    # running total of a long conversation.
    rows = [_row(i) for i in range(6)] + [_row(6, cost_usd=2.88)]

    check = _check(costview.build(rows, _params()), "rate_outliers")

    assert [t["turn_id"] for t in check["turns"]] == ["t6"]


def test_too_few_turns_to_compare_flags_nothing():
    rows = [_row(1), _row(2, cost_usd=2.88)]

    assert _check(costview.build(rows, _params()), "rate_outliers")["count"] == 0


def test_a_five_minute_write_weighs_less_than_an_hours():
    hour = costview.weighted_tokens(_row(1))
    short = costview.weighted_tokens(_row(1, cache_write_1h_tokens=0))
    unknown = costview.weighted_tokens(_row(1, cache_write_1h_tokens=None))

    assert hour == unknown
    assert hour - short == pytest.approx(0.75 * 500)


def test_a_person_is_keyed_by_address_and_shown_by_name():
    view = costview.build(
        [_row(1), _row(2, person=None)],
        _params(group="person"),
        name_of=lambda email: {"a@example.test": "Ana"}.get(email, email),
    )

    assert {b["key"]: b["label"] for b in view["breakdown"]} == {
        "a@example.test": "Ana",
        "unknown": "unknown",
    }
    assert view["series"]["groups"][0]["label"] in {"Ana", "unknown"}


def test_the_total_series_counts_each_turn_once_under_any_grouping():
    rows = [_row(1, skills=["ingest", "kb-curator"]), _row(2)]

    total = costview.build(rows, _params(group="skill", range="7d"))["series"]["total"]

    assert sum(p["turns"] for p in total) == 2
    assert sum(p["cost_usd"] for p in total) == pytest.approx(0.20)


def test_a_turn_after_the_range_is_in_none_of_its_figures():
    view = costview.build(
        [_row(1), _row(24 * 10)], _params(**{"from": "2026-12-15", "to": "2026-12-20"})
    )

    assert (view["total"], view["summary"]["turns"]) == (1, 1)
    assert view["previous"]["turns"] == 0
