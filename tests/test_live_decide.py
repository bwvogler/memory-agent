"""One real request to TypeSafe, and the only check of app/decide.py's wire
format against the service rather than against its OpenAPI document.

Needs `--live` and a `TYPESAFE_API_KEY` in the environment or `.env`; without
a key it skips and says why, rather than passing. It runs in this process and
needs no stack - `decide.ask` is a plain HTTP client - so it is deliberately
not marked `container`.

It asserts on mechanism: a response parsed, every question was answered with
a probability, and tokens were counted. The two questions are as far apart as
questions get, and the assertion on them is only that they landed on opposite
sides of 0.5 - a threshold test here would be a test of the model.

The second test is the one docs/decisions/0022 lists as unmeasured: whether a
passage carried inside a question is read as well as one carried in the
state. It checks the cheap arrangement app/search.py uses still separates an
on-topic passage from an off-topic one.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os

import pytest
from dotenv import dotenv_values

from app import decide, search

from .conftest import REPO_ROOT

pytestmark = pytest.mark.live

# Read at import, because the stack fixture blanks the variable for the
# containers it starts and this test wants the developer's own.
_KEY = os.environ.get("TYPESAFE_API_KEY") or dotenv_values(REPO_ROOT / ".env").get(
    "TYPESAFE_API_KEY"
)


@pytest.fixture
def real_key(monkeypatch):
    if not _KEY:
        pytest.skip("needs TYPESAFE_API_KEY in the environment or .env")
    monkeypatch.setattr(
        decide, "config", dataclasses.replace(decide.config, typesafe_api_key=_KEY)
    )


def test_a_real_request_parses(real_key):
    answers = asyncio.run(
        decide.ask(
            "The kettle is in the kitchen, on the shelf above the sink.",
            {
                "kitchen": decide.noul("The kettle is in the kitchen."),
                "garage": decide.noul("The kettle is in the garage."),
            },
            purpose="search",
            timeout=20,
        )
    )

    assert answers is not None, decide.status()["last_call"]
    yes, no = answers.noul("kitchen"), answers.noul("garage")
    assert yes is not None
    assert no is not None
    assert yes > 0.5 > no
    assert answers.input_tokens > 0


def test_a_passage_inside_the_question_is_still_read(real_key):
    pool = [
        search.Hit(
            path="wiki/notes/car.md",
            heading="",
            snippet="",
            score=0.03,
            dense_rank=None,
            lexical_rank=1,
            content="Rotate the tires every ten thousand miles.",
        ),
        search.Hit(
            path="wiki/notes/tea.md",
            heading="",
            snippet="",
            score=0.02,
            dense_rank=None,
            lexical_rank=2,
            content="Oolong steeps for four minutes at ninety degrees.",
        ),
    ]
    answers = asyncio.run(
        decide.ask(
            "How long should oolong steep?",
            search._relevance_questions(pool),
            purpose="search",
            timeout=20,
        )
    )

    assert answers is not None, decide.status()["last_call"]
    car, tea = answers.noul("p0"), answers.noul("p1")
    assert car is not None
    assert tea is not None
    assert tea > car
