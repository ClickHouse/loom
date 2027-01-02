"""`omit_below_threshold`: memory.search leaves out the hits its verdict flagged
`below_threshold`, on the first answer and on its later pages; the verdict stays."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.fanout import Fanout
from server.core.ch import sequential_reads_active
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    _MemorySearchHit,
)
from server.memory.app import memory_readers, retrieval, search_llm, search_pages
from server.memory.app import search as search_package
from server.memory.app.search import consistency, handler, output
from server.memory.app.search.budget import SearchBudget
from server.memory.domain.search_types import SearchHit
from server.settings import settings
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit._search_pages_fakes import PageStore
from tests.unit.memory_search_fakes import install_search_fakes


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    env = install_search_fakes(monkeypatch)

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        row = {"version": 1, "status": "active", "tags": [], "memory_type": "semantic"}
        return {key: row | {"content_sha256": key[-1]} for key in keys}

    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)
    store = PageStore()
    patch_handler_name(monkeypatch, "get_client", lambda: store)
    monkeypatch.setattr(search_pages, "get_client", lambda: store)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.3)
    return env


@pytest.fixture
def row_readers(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    readers: dict[str, list[str]] = {}

    async def table(org: str, hits: list[Any]) -> dict[tuple[str, str], list[dict[str, Any]]]:
        keys = [
            (hit.get("namespace"), hit.get("memory_key"))
            if isinstance(hit, dict)
            else (hit.namespace, hit.memory_key)
            for hit in hits
        ]
        return {
            (ns, key): [{"agent": "a", "user_id": "-", "readers": readers[key]}]
            for ns, key in keys
            if key in readers
        }

    monkeypatch.setattr(memory_readers, "_reader_table", table)
    return readers


def _hold(world: SimpleNamespace, **similarity: float) -> None:
    """Store a row of each key at its similarity, ranked in the order given."""
    world.hits_by_ns["ns"] = [
        SearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=f"fact about {key}",
            distance=1.0 - sim,
            rank_score=0.9 - i / 100,
            version=1,
            identity=("a", "-", "-"),
            content_sha256=key,
        )
        for i, (key, sim) in enumerate(similarity.items())
    ]


def _asked(**more: Any) -> MemorySearchInput:
    base = {"org": "o", "namespace": "ns", "agent": "a", "query": "what is the rule", "top_k": 5}
    return MemorySearchInput(**{**base, "auto_touch": False, **more})


def _keys(out: MemorySearchOutput) -> list[str]:
    return [h.memory_key for h in out.results]


def _verdict(out: MemorySearchOutput) -> tuple[bool, str, str]:
    return out.abstain, out.abstain_code, out.abstain_reason


async def test_unset_serves_the_flagged_rows_and_names_no_count(world: SimpleNamespace) -> None:
    _hold(world, a=0.2, b=0.1)
    out = await handler.handle_memory_search_op(_asked())
    assert _keys(out) == ["a", "b"]
    assert all(h.below_threshold for h in out.results)
    assert "below_threshold_dropped" not in out.model_dump()


async def test_omitting_leaves_an_unrelated_query_empty_with_the_same_verdict(
    world: SimpleNamespace,
) -> None:
    _hold(world, a=0.2, b=0.1)
    served = await handler.handle_memory_search_op(_asked())
    out = await handler.handle_memory_search_op(_asked(omit_below_threshold=True))
    assert _keys(out) == []
    assert _verdict(out) == _verdict(served)
    assert out.abstain_code == "below_threshold"


async def test_omitting_keeps_the_rows_that_clear_the_threshold(world: SimpleNamespace) -> None:
    _hold(world, strong=0.9, weak=0.2)
    out = await handler.handle_memory_search_op(_asked(omit_below_threshold=True, render="reader"))
    assert _keys(out) == ["strong"]
    assert not out.abstain
    assert "fact about strong" in out.reader_block
    assert "fact about weak" not in out.reader_block


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "restricted"])
@pytest.mark.parametrize(
    ("reply", "position", "first_size", "served"),
    [
        pytest.param("first", "slice", 4, ["a", "b", "c"], id="first-slice"),
        pytest.param("first", "tail", 2, ["a", "b"], id="first-tail"),
        pytest.param("later", "slice", 3, [], id="later-slice"),
        pytest.param("later", "tail", 1, ["b"], id="later-tail"),
        pytest.param("cut", "slice", 4, ["b", "c"], id="cut-slice"),
        pytest.param("cut", "earlier", 4, ["b", "c"], id="cut-earlier"),
        pytest.param("cut", "tail", 4, ["b"], id="cut-tail"),
    ],
)
async def test_omitted_row_counts_by_reply_slice(
    world: SimpleNamespace,
    row_readers: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    reply: str,
    position: str,
    first_size: int,
    served: list[str],
    readable: bool,
) -> None:
    _hold(world, a=0.9, b=0.8, c=0.7, weak=0.2)
    monkeypatch.setattr(settings, "memory_search_pool_multiplier_standard", 4)
    if reply == "first":
        asked = _asked(paging=True, top_k=first_size)
    else:
        start = _asked(paging=reply == "later", top_k=first_size, omit_below_threshold=False)
        first = await handler.handle_memory_search_op(start)
        prefix = ["a", "b", "c", "weak"][:first_size]
        assert _keys(first) == prefix
        if position == "earlier":
            assert [hit.memory_key for hit in first.results if hit.below_threshold] == ["weak"]
            start = start.model_copy(update={"omit_below_threshold": True})
            first = await handler.handle_memory_search_op(start)
            assert _keys(first) == [key for key in prefix if key != "weak"]
        if reply == "later":
            assert first.next_page
            asked = _asked(page=first.next_page, top_k=1)
        else:
            cut = await search_pages.memory_search_parker(first, None, start)(
                [{}] * (len(first.results) - 1), 1
            )
            assert cut is not None
            asked = MemorySearchInput(**cut.arguments)
            if position == "tail":
                # A smaller read of the cut's page leaves part of it for the next call.
                asked = asked.model_copy(update={"top_k": 1})

    if position != "earlier":
        unomitted = await handler.handle_memory_search_op(
            asked.model_copy(update={"omit_below_threshold": False})
        )
        if position == "tail":
            assert _keys(unomitted) == served and unomitted.next_page
            unomitted = await handler.handle_memory_search_op(
                _asked(page=unomitted.next_page, omit_below_threshold=False)
            )
            assert _keys(unomitted) == ["c", "weak"]
        else:
            assert _keys(unomitted) == [*served, "weak"]
        assert [hit.memory_key for hit in unomitted.results if hit.below_threshold] == ["weak"]

    asked = asked.model_copy(update={"omit_below_threshold": True})
    if not readable:
        row_readers["weak"] = ["other"]
    out = await handler.handle_memory_search_op(asked)
    assert _keys(out) == served
    if position == "tail":
        assert out.next_page
        following = await handler.handle_memory_search_op(
            _asked(page=out.next_page, omit_below_threshold=True)
        )
        assert _keys(following) == ["c"]
    else:
        assert not out.next_page

    assert out.coverage is not None
    assert (
        out.candidates_total,
        out.below_threshold_dropped,
        out.coverage.withheld.get("readers", 0),
    ) == (4, int(position == "slice" and readable), int(position == "slice" and not readable))

    if not readable:
        monkeypatch.setattr(memory_readers, "caller_principals", lambda _: frozenset({"other"}))
        opened = await handler.handle_memory_search_op(asked)
        assert _keys(opened) == served
        assert opened.candidates_total == out.candidates_total


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "restricted"])
async def test_later_reply_counts_a_weak_row_omitted_on_an_earlier_page(
    world: SimpleNamespace,
    row_readers: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    readable: bool,
) -> None:
    _hold(world, first=0.9, last=0.8, earlier_weak=0.2, later_weak=0.1)
    monkeypatch.setattr(settings, "memory_search_pool_multiplier_standard", 4)
    first = await handler.handle_memory_search_op(
        _asked(top_k=2, paging=True, omit_below_threshold=False)
    )
    assert _keys(first) == ["first", "last"] and first.next_page
    earlier = await handler.handle_memory_search_op(
        _asked(top_k=1, page=first.next_page, omit_below_threshold=True)
    )
    assert _keys(earlier) == [] and earlier.next_page
    assert earlier.below_threshold_dropped == 1

    if not readable:
        row_readers["earlier_weak"] = ["other"]
    asked = _asked(top_k=1, page=earlier.next_page, omit_below_threshold=False)
    kept = await handler.handle_memory_search_op(asked)
    assert _keys(kept) == ["later_weak"]
    assert kept.results[-1].below_threshold

    out = await handler.handle_memory_search_op(
        asked.model_copy(update={"omit_below_threshold": True})
    )
    assert _keys(out) == [] and not out.next_page
    assert out.candidates_total == kept.candidates_total == first.candidates_total == 4
    assert out.below_threshold_dropped == 1  # Only later_weak belongs to this slice.
    assert out.coverage is not None
    assert out.coverage.withheld.get("readers", 0) == 0


async def test_the_deployment_default_applies_to_the_op_alone(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(world, a=0.2)
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", True)
    assert _keys(await handler.handle_memory_search_op(_asked())) == []
    # a call's False wins over the default
    kept = await handler.handle_memory_search_op(_asked(omit_below_threshold=False))
    assert _keys(kept) == ["a"]
    assert "below_threshold_dropped" not in kept.model_dump()
    # a search another op runs inside reads the flagged rows
    assert _keys(await handler.handle_memory_search(_asked())) == ["a"]


async def test_saved_page_withholds_a_weak_row_even_with_omission_off(
    world: SimpleNamespace, row_readers: dict[str, list[str]]
) -> None:
    _hold(world, first=0.9, weak=0.2)
    first = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, omit_below_threshold=False)
    )
    assert _keys(first) == ["first"] and first.next_page
    row_readers["weak"] = ["other"]

    page = await handler.handle_memory_search_op(
        _asked(top_k=1, page=first.next_page, omit_below_threshold=False)
    )

    assert _keys(page) == []
    assert page.coverage is not None and page.coverage.withheld == {"readers": 1}
    assert page.below_threshold_dropped is None


@pytest.mark.parametrize("asked", [False, None], ids=["call-said-false", "default-turned-on"])
async def test_a_later_page_keeps_the_first_calls_choice_over_the_default(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, asked: bool | None
) -> None:
    _hold(world, first=0.9, weak=0.2, weaker=0.1)
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", asked is False)
    out = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, omit_below_threshold=asked)
    )
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", True)
    seen = _keys(out)
    while out.next_page:
        out = await handler.handle_memory_search_op(_asked(top_k=1, page=out.next_page))
        seen += _keys(out)
        assert "below_threshold_dropped" not in out.model_dump()
    assert seen == ["first", "weak", "weaker"]


@pytest.mark.parametrize(
    ("default", "asked"),
    [(True, None), (False, True)],
    ids=["deployment-omitted", "call-omitted"],
)
async def test_a_later_page_inherits_omission_unless_the_call_overrides_it(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, default: bool, asked: bool | None
) -> None:
    _hold(world, first=0.9, weak=0.2, second=0.8)
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", default)
    out = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, omit_below_threshold=asked)
    )
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", False)
    page = await handler.handle_memory_search_op(_asked(top_k=1, page=out.next_page))
    assert _keys(page) == ["second"]
    assert page.below_threshold_dropped is not None
    assert not page.next_page
    # the page call's own word wins, and brings back nothing the first call left out
    said = await handler.handle_memory_search_op(
        _asked(top_k=1, page=out.next_page, omit_below_threshold=False)
    )
    assert (_keys(said), said.below_threshold_dropped) == (["second"], None)


async def test_a_page_of_a_reply_cut_keeps_the_first_calls_choice(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(world, first=0.9, weak=0.2)
    asked = _asked()
    out = await handler.handle_memory_search_op(asked)
    assert _keys(out) == ["first", "weak"]
    cut = await search_pages.memory_search_parker(out, None, asked)([{}], 1)
    assert cut is not None
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", True)
    page = await handler.handle_memory_search_op(MemorySearchInput(**cut.arguments))
    assert _keys(page) == ["weak"]


async def test_a_cut_of_a_later_page_keeps_the_first_calls_choice(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(world, first=0.9, second=0.8, weak=0.2)
    first = await handler.handle_memory_search_op(_asked(top_k=1, paging=True))
    asked = _asked(top_k=2, page=first.next_page)
    out = await handler.handle_memory_search_op(asked)
    assert _keys(out) == ["second", "weak"]
    cut = await search_pages.memory_search_parker(out, None, asked)([{}], 1)
    assert cut is not None
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", True)
    page = await handler.handle_memory_search_op(MemorySearchInput(**cut.arguments))
    assert _keys(page) == ["weak"]


async def test_a_cut_of_a_page_that_left_nothing_out_still_omits(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A count of 0 is a choice too: a row flagged as the cut is read stays out."""
    _hold(world, first=0.9, second=0.8, third=0.7)
    first = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, omit_below_threshold=True)
    )
    asked = _asked(top_k=2, page=first.next_page)
    out = await handler.handle_memory_search_op(asked)
    assert (_keys(out), out.below_threshold_dropped) == (["second", "third"], 0)
    cut = await search_pages.memory_search_parker(out, None, asked)([{}], 1)
    assert cut is not None

    async def flag(_: Any, hits: list[Any]) -> None:
        for hit in hits:
            hit.below_threshold = True

    monkeypatch.setattr(output, "recheck_promoted", flag)
    page = await handler.handle_memory_search_op(MemorySearchInput(**cut.arguments))
    assert _keys(page) == []


@pytest.mark.parametrize("fresh_hit", [False, True], ids=["empty-pool", "fresh-hit"])
async def test_a_retry_whose_rows_are_all_omitted_still_answers(
    monkeypatch: pytest.MonkeyPatch, fresh_hit: bool
) -> None:
    retry = MemorySearchOutput(results=[], embedding_model="m", below_threshold_dropped=2)

    async def sequential_pass(*args: Any) -> tuple[MemorySearchOutput, list]:
        return retry, []

    monkeypatch.setattr(consistency, "_sequential_pass", sequential_pass)
    monkeypatch.setattr(consistency, "_fresh_hit_reread_wanted", lambda *a, **k: fresh_hit)
    monkeypatch.setattr(consistency, "_newest_hit_age_s", lambda hits: 1.0)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    ctx = SimpleNamespace(
        input=_asked(omit_below_threshold=True),
        search_budget=SearchBudget(),
        namespaces=["ns"],
    )
    held = [object()] if fresh_hit else []
    assert await consistency._consistency_reread(ctx, held) is retry


@pytest.mark.parametrize(
    ("restricted", "omit", "code"),
    [
        pytest.param(True, False, "no_match", id="restricted-omit-off"),
        pytest.param(True, True, "no_match", id="restricted-omit-on"),
        pytest.param(False, True, "below_threshold", id="readable-omit-on"),
    ],
)
async def test_empty_pool_retry_answers_when_the_weak_row_is_readable(
    world: SimpleNamespace,
    row_readers: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    restricted: bool,
    omit: bool,
    code: str,
) -> None:
    _hold(world, weak=0.2)
    if restricted:
        row_readers["weak"] = ["other"]
    monkeypatch.setattr(settings, "ch_read_your_writes", True)
    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", 0.0)
    plain_vector_search = retrieval.vector_search
    passes: list[bool] = []

    async def lagging_vector_search(query: Any, **kwargs: Any) -> list[SearchHit]:
        sequential = sequential_reads_active()
        passes.append(sequential)
        return await plain_vector_search(query, **kwargs) if sequential else []

    monkeypatch.setattr(retrieval, "vector_search", lagging_vector_search)
    out = await handler.handle_memory_search_op(_asked(omit_below_threshold=omit))

    assert passes == [False, True]
    assert out.abstain and out.abstain_code == code
    assert _keys(out) == []
    assert bool(out.retrieval_work.get("read_your_writes_retry")) is (not restricted)


async def test_a_pass_merged_into_another_keeps_its_rows_for_that_one_to_omit(
    world: SimpleNamespace,
) -> None:
    _hold(world, a=0.2)
    asked = _asked(omit_below_threshold=True)
    asked._merged_into_parent = True
    assert _keys(await handler.handle_memory_search(asked)) == ["a"]


async def test_a_retry_pass_records_its_search_when_every_row_is_omitted(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(world, a=0.2)
    traced: list[MemorySearchOutput] = []
    monkeypatch.setattr(output, "_schedule_trace_log", lambda i, out, *a, **k: traced.append(out))
    asked = _asked(omit_below_threshold=True)
    asked._pass_depth = 1
    answer = await handler.handle_memory_search(asked)
    assert _keys(answer) == []
    assert traced == [answer]


def _ask_for_a_retry(monkeypatch: pytest.MonkeyPatch, then: Any = lambda: None) -> None:
    """Have the iterative judge ask for its one follow-up search, running `then` first."""

    async def judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        then()
        return False, "what else does the rule say"

    monkeypatch.setattr(search_llm, "judge_results_iteratively", judge)


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_weak_row_the_retry_added_is_counted_whether_or_not_it_is_left_out(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _hold(world, a=0.6)
    _ask_for_a_retry(monkeypatch, then=lambda: _hold(world, a=0.6, b=0.2))
    out = await handler.handle_memory_search(
        _asked(recipe="quality", top_k=2, omit_below_threshold=omit)
    )
    served, dropped = (["a"], 1) if omit else (["a", "b"], None)
    assert (_keys(out), out.below_threshold_dropped, out.candidates_total) == (served, dropped, 2)


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_weak_private_note_the_retry_added_stays_counted_as_a_note(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _hold(world, a=0.6)
    note = _MemorySearchHit(
        memory_key="b",
        memory_type="semantic",
        content_excerpt="a private note about b",
        similarity=0.2,
        distance=0.8,
        rank_score=0.1,
        namespace="mine",
        private=True,
    )

    async def retry(asked: MemorySearchInput) -> MemorySearchOutput:
        return MemorySearchOutput(results=[note], embedding_model="m")

    _ask_for_a_retry(monkeypatch)
    monkeypatch.setattr(search_package, "handle_memory_search", retry)
    out = await handler.handle_memory_search(
        _asked(recipe="quality", top_k=2, omit_below_threshold=omit)
    )
    assert (len(out.results), out.candidates_total) == (1 if omit else 2, 2)
    assert out._counted_notes == ("mine",)


def _reads(monkeypatch: pytest.MonkeyPatch, *namespaces: str) -> None:
    """The namespaces the caller's fan-out answers, for a search and for a later page."""

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=namespaces, cap=32)

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", fanout)
    monkeypatch.setattr("server.auth.fanout.resolve_fanout", fanout)


def _team_row(key: str, similarity: float, rank: float) -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"fact about {key}",
        distance=1.0 - similarity,
        rank_score=rank,
        version=1,
        identity=("a", "-", "-"),
        content_sha256=key,
    )


async def _later_total(page: str) -> int:
    return (await handler.handle_memory_search_op(_asked(page=page))).candidates_total


async def _a_page_over_two_namespaces(world: SimpleNamespace, **more: Any) -> MemorySearchOutput:
    asked = _asked(namespace_scope="all_mine", paging=True, top_k=2, **more)
    return await handler.handle_memory_search_op(asked)


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_narrower_reader_is_not_told_of_an_omitted_row(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, c=0.5, d=0.45)
    world.hits_by_ns["team"] = [_team_row("t", 0.2, 0.895)]
    first = await _a_page_over_two_namespaces(world, omit_below_threshold=omit)

    assert await _later_total(first.next_page) == first.candidates_total == 4
    _reads(monkeypatch, "ns")
    assert await _later_total(first.next_page) == 3


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
@pytest.mark.parametrize(
    "rows",
    [{"w": 0.2, "c": 0.5, "d": 0.45}, {"a": 0.6, "c": 0.5, "w": 0.2}],
    ids=["on-the-answer", "on-the-tail"],
)
async def test_a_narrower_reader_keeps_a_readable_omitted_row_in_the_total(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[str, float],
    omit: bool,
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, **rows)
    world.hits_by_ns["team"] = [_team_row("t", 0.6, 0.895)]
    first = await _a_page_over_two_namespaces(world, omit_below_threshold=omit)

    _reads(monkeypatch, "ns")
    assert await _later_total(first.next_page) == 3


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_label_condition_covers_an_omitted_row(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _hold(world, a=0.6, w=0.2, c=0.5)
    first = await handler.handle_memory_search_op(
        _asked(paging=True, top_k=2, omit_below_threshold=omit)
    )

    async def withheld(_: object, hits: list[Any]) -> list[int]:
        return [i for i, hit in enumerate(hits) if hit.memory_key == "w"]

    monkeypatch.setattr(output, "label_withheld", withheld)
    assert await _later_total(first.next_page) == 2


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_narrower_reader_of_a_reply_cut_is_not_told_of_a_retry_row(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, c=0.5)
    _ask_for_a_retry(monkeypatch)
    weak = _MemorySearchHit(
        memory_key="t",
        memory_type="semantic",
        content_excerpt="fact about t",
        similarity=0.2,
        distance=0.8,
        namespace="team",
    )
    weak._row_identity = ("a", "-", "-")

    async def retry(asked: MemorySearchInput) -> MemorySearchOutput:
        return MemorySearchOutput(results=[weak], embedding_model="m")

    monkeypatch.setattr(search_package, "handle_memory_search", retry)
    asked = _asked(recipe="quality", omit_below_threshold=omit)
    out = await handler.handle_memory_search_op(asked)
    parker = search_pages.memory_search_parker(out, None, asked)
    cut = await parker([{}] * (len(out.results) - 1), 1)
    assert cut is not None

    assert await _later_total(cut.arguments["page"]) == 3
    _reads(monkeypatch, "ns")
    assert await _later_total(cut.arguments["page"]) == 2


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_reply_cut_of_a_paged_answer_leaves_the_ranked_tail_out(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, w=0.2, d=0.45)
    world.hits_by_ns["team"] = [_team_row("t", 0.6, 0.895)]
    asked = _asked(namespace_scope="all_mine", paging=True, top_k=2, omit_below_threshold=omit)
    out = await handler.handle_memory_search_op(asked)
    cut = await search_pages.memory_search_parker(out, None, asked)([{}], 1)
    assert cut is not None

    # the cut parks the two rows of the answer; "w" and "d" stay on `next_page`
    _reads(monkeypatch, "ns")
    assert await _later_total(cut.arguments["page"]) == 1


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_row_the_head_read_drops_is_not_counted_for_being_omitted(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        row = {"version": 1, "status": "active", "tags": [], "memory_type": "semantic"}
        return {
            key: row | {"content_sha256": key[-1]} | ({"status": "archived"} if "z" in key else {})
            for key in keys
        }

    patch_handler_name(monkeypatch, "guidance_heads", heads)
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, c=0.5, d=0.45, z=0.2)
    world.hits_by_ns["team"] = [_team_row("t", 0.6, 0.895)]
    first = await _a_page_over_two_namespaces(world, omit_below_threshold=omit)

    _reads(monkeypatch, "ns")
    assert await _later_total(first.next_page) == 3


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_reply_cut_of_a_later_page_counts_what_that_page_left_out(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, c=0.5, w=0.2, d=0.45)
    world.hits_by_ns["team"] = [_team_row("t", 0.6, 0.895), _team_row("u", 0.55, 0.885)]
    first = await _a_page_over_two_namespaces(world)
    asked = _asked(page=first.next_page, omit_below_threshold=omit)
    second = await handler.handle_memory_search_op(asked)
    parker = search_pages.memory_search_parker(second, None, asked)
    cut = await parker([{}] * (len(second.results) - 1), 1)
    assert cut is not None

    _reads(monkeypatch, "ns")
    assert await _later_total(cut.arguments["page"]) == 3


async def test_a_reply_cut_keeps_the_scope_of_a_restricted_flagged_row_on_page_two(
    world: SimpleNamespace, row_readers: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, c=0.5, w=0.2, d=0.45)
    world.hits_by_ns["team"] = [_team_row("t", 0.6, 0.895), _team_row("u", 0.55, 0.885)]
    first = await _a_page_over_two_namespaces(world)
    row_readers["w"] = ["other"]
    asked = _asked(page=first.next_page, omit_below_threshold=True)
    second = await handler.handle_memory_search_op(asked)
    cut = await search_pages.memory_search_parker(second, None, asked)(
        [{}], len(second.results) - 1
    )
    assert cut is not None

    monkeypatch.setattr(memory_readers, "caller_principals", lambda _: frozenset({"other"}))
    # Losing the team namespace forces a recount from the cut's stored rows.
    _reads(monkeypatch, "ns")
    assert await _later_total(cut.arguments["page"]) == 3
    _reads(monkeypatch, "ns", "team")
    assert await _later_total(cut.arguments["page"]) == first.candidates_total == 6


async def test_a_page_keeps_no_text_of_an_omitted_row(world: SimpleNamespace) -> None:
    _hold(world, w=0.2, a=0.6, c=0.5, x=0.1)
    await handler.handle_memory_search_op(_asked(paging=True, top_k=2, omit_below_threshold=True))
    (content,) = search_pages.get_client().by_key.values()

    assert [row["memory_key"] for row in json.loads(content)["omitted_scope"]] == ["w", "x"]
    assert "fact about w" not in content and "fact about x" not in content


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_the_parked_tail_splits_on_the_flag_of_the_rows_the_head_read_returns(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    real = output.attach_search_guidance

    async def copying(*args: Any, **kwargs: Any) -> list[_MemorySearchHit]:
        hits = await real(*args, **kwargs)
        return [h.model_copy() for h in hits] if kwargs.get("snapshot_only") else hits

    monkeypatch.setattr(output, "attach_search_guidance", copying)
    _hold(world, a=0.6, c=0.5, w=0.2)
    await handler.handle_memory_search_op(_asked(paging=True, top_k=1, omit_below_threshold=omit))
    (content,) = search_pages.get_client().by_key.values()
    page = json.loads(content)

    assert [row["memory_key"] for row in page["hits"]] == (["c"] if omit else ["c", "w"])
    assert [row["memory_key"] for row in page.get("omitted_scope", [])] == (["w"] if omit else [])
    assert ("fact about w" in content) is not omit


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_reply_cut_of_a_later_page_is_not_told_of_an_omitted_row(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, b=0.5, c=0.5, d=0.45)
    world.hits_by_ns["team"] = [_team_row("w", 0.2, 0.885)]
    first = await _a_page_over_two_namespaces(world, omit_below_threshold=omit)
    asked = _asked(page=first.next_page)
    second = await handler.handle_memory_search_op(asked)
    parker = search_pages.memory_search_parker(second, None, asked)
    cut = await parker([{}] * (len(second.results) - 1), 1)
    assert cut is not None

    _reads(monkeypatch, "ns")
    assert await _later_total(cut.arguments["page"]) == 2


async def _cut_to_one_row(page: str) -> str:
    """Read the parked `page`, cut its reply to one row and answer the handle of the rest."""
    asked = _asked(page=page)
    answer = await handler.handle_memory_search_op(asked)
    parker = search_pages.memory_search_parker(answer, None, asked)
    cut = await parker([{}] * (len(answer.results) - 1), 1)
    assert cut is not None
    return cut.arguments["page"]


@pytest.mark.parametrize("omit", [False, True], ids=["default", "omitting"])
async def test_a_cut_of_a_later_page_recounts_no_row_left_out_before_it(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, omit: bool
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, w=0.2, a=0.6, c=0.5, d=0.45)
    world.hits_by_ns["team"] = [_team_row("t", 0.6, 0.885)]
    first = await _a_page_over_two_namespaces(world, omit_below_threshold=omit)
    page = await _cut_to_one_row(first.next_page)
    _reads(monkeypatch, "ns")

    assert await _later_total(page) == 2


async def test_a_cut_of_a_cut_is_still_recounted_over_a_row_left_out_before_it(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, b=0.5, c=0.5, d=0.45)
    world.hits_by_ns["team"] = [_team_row("w", 0.2, 0.895)]
    first = await _a_page_over_two_namespaces(world, omit_below_threshold=True)
    page = await _cut_to_one_row(await _cut_to_one_row(first.next_page))
    assert await _later_total(page) == 5
    _reads(monkeypatch, "ns")

    assert await _later_total(page) == 2


async def test_a_page_already_counted_without_a_row_keeps_its_total_when_cut(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reads(monkeypatch, "ns", "team")
    _hold(world, a=0.6, b=0.5, c=0.5, d=0.45)
    world.hits_by_ns["team"] = [_team_row("w", 0.2, 0.895)]
    first = await _a_page_over_two_namespaces(world, omit_below_threshold=True)
    _reads(monkeypatch, "ns")
    assert await _later_total(first.next_page) == 4

    page = await _cut_to_one_row(first.next_page)
    assert await _later_total(page) == 4
    assert await _later_total(await _cut_to_one_row(page)) == 4
