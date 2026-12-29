"""A turn's own cost, out of its session's running total (app/costing.py)."""

from __future__ import annotations

import pytest

from app import costing


def _model(cost, **counts):
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        **counts,
        "cost_usd": cost,
    }


def test_with_no_baseline_the_total_is_the_turns_own():
    models = {"main": _model(0.5, output_tokens=10)}

    assert costing.turn_share(0.5, models, None, None) == (0.5, models)


def test_a_later_turn_is_the_total_less_the_one_before():
    cost, models = costing.turn_share(
        0.75,
        {"main": _model(0.7, output_tokens=30, cache_read_tokens=900)},
        0.5,
        {"main": _model(0.5, output_tokens=10, cache_read_tokens=400)},
    )

    assert cost == pytest.approx(0.25)
    assert models == {
        "main": _model(pytest.approx(0.2), output_tokens=20, cache_read_tokens=500)
    }
    assert isinstance(models["main"]["output_tokens"], int)


def test_a_total_below_its_baseline_is_a_session_that_started_over():
    """Nothing is owed for the old session, and nothing comes out negative."""
    fresh = {"main": _model(0.1, output_tokens=5)}

    cost, models = costing.turn_share(
        0.1, fresh, 0.9, {"main": _model(0.9, output_tokens=400)}
    )

    assert cost == 0.1
    assert models == fresh


def test_a_model_this_turn_did_not_use_is_left_out():
    earlier = {"main": _model(0.5, output_tokens=10), "small": _model(0.01)}
    now = {"main": _model(0.6, output_tokens=15), "small": _model(0.01)}

    _, models = costing.turn_share(0.61, now, 0.51, earlier)

    assert models is not None
    assert set(models) == {"main"}


def test_a_model_the_session_had_not_used_before_is_counted_whole():
    now = {"main": _model(0.6), "sub": _model(0.04, output_tokens=7)}

    _, models = costing.turn_share(0.64, now, 0.5, {"main": _model(0.5)})

    assert models is not None
    assert models["sub"] == _model(0.04, output_tokens=7)


def test_an_unreported_figure_stays_unknown():
    cost, models = costing.turn_share(
        None,
        {"main": _model(None, output_tokens=None, input_tokens=4)},
        0.5,
        {"main": _model(0.5, input_tokens=1)},
    )

    assert cost is None
    assert models is not None
    assert models["main"]["output_tokens"] is None
    assert models["main"]["cost_usd"] is None
    assert models["main"]["input_tokens"] == 3


def test_a_turn_that_cost_nothing_more_is_zero_not_unknown():
    cost, models = costing.turn_share(0.5, None, 0.5, None)

    assert cost == 0
    assert models is None


def test_float_noise_is_not_a_new_session():
    cost, _ = costing.turn_share(0.3, None, 0.1 + 0.2, None)

    assert cost == pytest.approx(0, abs=1e-9)
