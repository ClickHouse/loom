"""Explicit-list retrieval: the detector, the item legs, and seating."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.ask.pool import _primary_search
from server.memory.app.search import supplemental
from server.memory.domain.list_split import (
    LEG_TOP_K,
    list_queries,
    place_list_hits,
    seat_list_hits,
    sink_added_list_hits,
    wants_list_split,
)

_PICKUP = (
    "what is the current pickup plan, including the pickup window, "
    "the primary adult, the backup adult and the handoff point"
)


def _hit(
    key: str,
    *,
    score: float = 1.0,
    excerpt: str = "",
    list_item: bool = False,
    list_ord: int = 0,
    added: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        namespace="ns",
        memory_key=key,
        content_excerpt=excerpt or key,
        rank_score=score,
        score_components={"rank_score": score, "rank_score_raw": score},
        similarity=score,
        distance=0.1,
        _list_item=list_item,
        _list_ord=list_ord,
        _list_added=added,
        _unmeasured=False,
    )


def _queries(question: str) -> list[str]:
    return [query for _item, query in list_queries(question)]


def test_an_including_list_becomes_one_query_per_item() -> None:
    assert _queries(_PICKUP) == [
        "current pickup plan pickup window",
        "current pickup plan primary adult",
        "current pickup plan backup adult",
        "current pickup plan handoff point",
    ]


def test_an_article_list_splits_without_an_introducer() -> None:
    assert _queries("what are the pickup window, the primary adult and the handoff point") == [
        "pickup window",
        "primary adult",
        "handoff point",
    ]


def test_an_oxford_comma_and_a_phrase_with_and_stay_intact() -> None:
    assert _queries("including the pickup window, the primary adult, and the handoff point") == [
        "pickup window",
        "primary adult",
        "handoff point",
    ]
    assert _queries("keep the black and white photo, the colour print and the slide") == [
        "keep black and white photo",
        "keep colour print",
        "keep slide",
    ]


def test_a_list_stops_at_six_items() -> None:
    assert _queries("including one, two, three, four, five, six and seven") == [
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
    ]


@pytest.mark.parametrize(
    "question",
    [
        "what is the pickup plan",
        "what is the pickup window and the handoff point",
        "including the pickup window",
        "including what he said, where he went and why he left",
        "tell me about apples, bananas, and oranges",
        "including the very long name of the entire pickup plan, the adult and the point",
    ],
)
def test_a_question_that_is_not_a_clean_list_stays_one_query(question: str) -> None:
    assert list_queries(question) == []


def test_split_list_is_off_unless_the_read_asks_and_can_spend_the_legs() -> None:
    question = _PICKUP
    asked = SimpleNamespace(
        query=question, split_list=True, recipe="", retrieval_budget="standard", _pass_depth=0
    )
    assert wants_list_split(asked) is True
    assert wants_list_split(SimpleNamespace(**{**asked.__dict__, "split_list": False})) is False
    assert wants_list_split(SimpleNamespace(**{**asked.__dict__, "recipe": "fast"})) is False
    assert (
        wants_list_split(SimpleNamespace(**{**asked.__dict__, "retrieval_budget": "fast"})) is False
    )
    assert wants_list_split(SimpleNamespace(**{**asked.__dict__, "_pass_depth": 1})) is False
    assert wants_list_split(SimpleNamespace(**{**asked.__dict__, "query": "what time"})) is False


def test_sinking_keeps_main_hits_ahead_of_item_hits() -> None:
    main = [_hit("m1", score=0.9), _hit("m2", score=0.4)]
    added = [
        _hit("late", score=5.0, list_item=True, list_ord=1, added=True),
        _hit("early", score=5.0, list_item=True, list_ord=0, added=True),
    ]
    pinned = _hit("pin", score=0.2, list_item=True, list_ord=2, added=True)
    pinned.score_components["identifier_match"] = 1.0
    ordered = sink_added_list_hits([main[0], added[0], pinned, main[1], added[1]])
    assert [hit.memory_key for hit in ordered[:3]] == ["m1", "pin", "m2"]
    assert [hit.memory_key for hit in ordered[3:]] == ["early", "late"]
    assert ordered[3].rank_score < ordered[2].rank_score
    assert ordered[4].rank_score < ordered[3].rank_score


def test_seating_keeps_a_ranked_hit_and_gives_the_tail_to_the_items() -> None:
    main = [_hit("m1"), _hit("m2"), _hit("m3"), _hit("m4")]
    held = _hit("held", list_item=True, list_ord=0)
    served = [main[0], held, main[1], main[2]]
    extra = _hit("extra", list_item=True, list_ord=1)
    parked = _hit("parked")
    out, tail = seat_list_hits(served, [*served, extra], [parked, extra], top_k=4)
    assert [hit.memory_key for hit in out] == ["m1", "held", "m2", "extra"]
    assert [hit.memory_key for hit in tail] == ["m3", "parked"]


def test_seating_appends_when_the_page_has_room() -> None:
    main = [_hit("m1"), _hit("m2")]
    extra = _hit("extra", list_item=True, list_ord=0)
    out, tail = seat_list_hits(main, [*main, extra], [extra], top_k=4)
    assert [hit.memory_key for hit in out] == ["m1", "m2", "extra"]
    assert tail == []


def test_placing_pulls_list_hits_to_the_window_edge() -> None:
    head = [_hit("m1"), _hit("inside", list_item=True, list_ord=0)]
    pull = _hit("pull", list_item=True, list_ord=1)
    rest = _hit("rest")
    ranked, window = place_list_hits([*head, rest, pull], window=2)
    assert [hit.memory_key for hit in ranked] == ["m1", "inside", "pull", "rest"]
    assert window == 3
    assert head[1]._unmeasured is False
    assert pull._unmeasured is True


def test_placing_leaves_a_window_that_already_holds_its_list_hits() -> None:
    ranked = [_hit("m1"), _hit("item", list_item=True, list_ord=0)]
    out, window = place_list_hits(ranked, window=2)
    assert out == ranked
    assert window == 2
    assert ranked[1]._unmeasured is False


def test_ask_sets_split_list_on_a_copy_of_its_search() -> None:
    src = MemorySearchInput(org="o", namespace="n", query="what is the plan")
    out = _primary_search(src)
    assert out is not src
    assert out.split_list is True
    assert src.split_list is False


@pytest.mark.parametrize("recipe, budget", [("fast", "standard"), ("", "fast")])
def test_ask_does_not_split_a_fast_search(
    recipe: Literal["", "fast"], budget: Literal["fast", "standard"]
) -> None:
    src = MemorySearchInput(
        org="o", namespace="n", query="what is the plan", recipe=recipe, retrieval_budget=budget
    )
    assert _primary_search(src) is src
    assert src.split_list is False


@pytest.mark.asyncio
async def test_the_item_legs_add_one_unmeasured_hit_and_skip_a_covered_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int]] = []

    async def leg(_ctx: Any, query: str, top_k: int, seen: set[tuple[str, str, str]]) -> list[Any]:
        calls.append((query, top_k))
        assert seen
        return [
            _hit(query, score=0.95, excerpt=query),
            _hit(query + " other", score=0.5, excerpt=query + " other"),
        ]

    monkeypatch.setattr(supplemental, "_supplemental_leg", leg)
    covered = _hit("primary", excerpt="the primary adult is Sam", score=0.8)
    ctx = SimpleNamespace(
        input=SimpleNamespace(
            query=_PICKUP,
            namespace="ns",
            split_list=True,
            recipe="",
            retrieval_budget="standard",
            _pass_depth=0,
        ),
        all_hits=[covered],
    )
    await supplemental._run_list_split(cast(Any, ctx))
    assert [query for query, _top_k in calls] == [
        "current pickup plan pickup window",
        "current pickup plan backup adult",
        "current pickup plan handoff point",
    ]
    assert calls[0][1] == LEG_TOP_K
    assert covered._list_item is True
    added = [hit for hit in ctx.all_hits if hit is not covered]
    assert [hit.memory_key for hit in added] == [query for query, _top_k in calls]
    assert all(hit._list_added and hit._unmeasured for hit in added)
    assert all(hit.rank_score < covered.rank_score for hit in added)


@pytest.mark.asyncio
async def test_a_fast_flagged_search_runs_no_item_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    async def leg(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise AssertionError("leg")

    monkeypatch.setattr(supplemental, "_supplemental_leg", leg)
    ctx = SimpleNamespace(
        input=SimpleNamespace(
            query=_PICKUP,
            namespace="ns",
            split_list=True,
            recipe="fast",
            retrieval_budget="standard",
            _pass_depth=0,
        ),
        all_hits=[],
    )
    await supplemental._run_list_split(cast(Any, ctx))
    assert ctx.all_hits == []
