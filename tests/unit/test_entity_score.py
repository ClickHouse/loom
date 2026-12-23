"""The entity name scorer: equal compact forms score 1, other names their word overlap,
and the candidates of a pool come in one order whatever the pool's."""

from __future__ import annotations

import random
from datetime import datetime

import pytest

from server.memory.domain.entity_kinds import EntityRecord
from server.memory.domain.entity_score import FormCache, candidates, name_score, name_tokens

T0 = datetime(2026, 5, 1)


def _record(key: str, *names: str) -> EntityRecord:
    return EntityRecord(
        namespace="eng",
        kind="service",
        key=key,
        origin="catalog:repos/list",
        partition="",
        names=names,
        name_keys=(),
        aliases=(),
        match_keys=(),
        attributes={},
        state="live",
        retired_at=None,
        first_seen=T0,
        last_seen=T0,
        version=1,
    )


@pytest.mark.parametrize(
    ("a", "b"),
    [("Billing API", "billing-api"), ("Ada Lovelace", "ada  lovelace"), ("ACME_Pay", "acme pay")],
)
def test_equal_compact_forms_score_one(a: str, b: str) -> None:
    assert name_score([a], [b]) == 1.0


def test_other_names_score_their_word_overlap() -> None:
    assert name_score(["billing service"], ["billing api"]) == round(1 / 3, 4)
    assert name_score(["ada lovelace"], ["Lovelace, Ada"]) == 1.0
    assert name_tokens("Lovelace, Ada") == {"lovelace", "ada"}
    assert name_score(["payments gateway eu"], ["payments gateway"]) == round(2 / 3, 4)
    # the best pair of names counts
    assert name_score(["x", "billing api"], ["y", "billing-api"]) == 1.0


def test_no_name_scores_zero() -> None:
    assert name_score([], ["billing"]) == 0.0
    assert name_score(["billing"], []) == 0.0
    assert name_score([""], [""]) == 0.0


def test_candidates_honour_the_floor_and_the_limit_in_one_order() -> None:
    pool = [
        _record("b-two", "billing api"),
        _record("a-one", "billing-api"),
        _record("c-far", "search"),
        _record("d-half", "billing gateway api"),
    ]
    got = candidates(["Billing API"], pool, limit=2, floor=0.5)
    assert [(c.record.key, c.score) for c in got] == [("a-one", 1.0), ("b-two", 1.0)]
    got = candidates(["Billing API"], pool, limit=10, floor=0.5)
    assert [c.record.key for c in got] == ["a-one", "b-two", "d-half"]
    assert candidates(["Billing API"], pool, limit=10, floor=1.0)[-1].record.key == "b-two"


def test_the_order_does_not_follow_the_pools() -> None:
    pool = [
        _record(f"svc-{i:02}", "billing api" if i % 2 else "billing gateway") for i in range(20)
    ]
    first = candidates(["billing api"], pool, limit=5, floor=0.3)
    rng = random.Random(7)
    for _ in range(100):
        shuffled = pool[:]
        rng.shuffle(shuffled)
        assert candidates(["billing api"], shuffled, limit=5, floor=0.3) == first


def test_a_form_cache_scores_as_the_names_do() -> None:
    """A pass keeps each record's compared forms across the names it scores: the
    candidates and the score of two records are what the names alone give."""
    pool = [_record(f"svc-{i:02}", f"billing api {i % 3}", "gateway") for i in range(12)]
    forms = FormCache()
    for names in (["billing api 1"], ["gateway"], ["billing"]):
        assert candidates(names, pool, limit=4, floor=0.3, forms=forms) == candidates(
            names, pool, limit=4, floor=0.3
        )
    assert forms.score(pool[0], pool[4]) == name_score(pool[0].names, pool[4].names)
