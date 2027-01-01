"""`omit_below_threshold`: memory.search leaves out the hits its verdict flagged
`below_threshold`, on the first answer and on its later pages; the verdict stays."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app import search_pages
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
    assert out.model_dump()["below_threshold_dropped"] == 2
    assert _verdict(out) == _verdict(served)
    assert out.abstain_code == "below_threshold"


async def test_omitting_keeps_the_rows_that_clear_the_threshold(world: SimpleNamespace) -> None:
    _hold(world, strong=0.9, weak=0.2)
    out = await handler.handle_memory_search_op(_asked(omit_below_threshold=True, render="reader"))
    assert _keys(out) == ["strong"]
    assert (out.below_threshold_dropped, out.abstain) == (1, False)
    assert "fact about strong" in out.reader_block
    assert "fact about weak" not in out.reader_block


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


async def test_no_later_page_serves_a_flagged_row(world: SimpleNamespace) -> None:
    _hold(world, first=0.9, weak=0.2, second=0.8)

    async def every_page(**first: Any) -> list[str]:
        out = await handler.handle_memory_search_op(_asked(top_k=1, paging=True, **first))
        seen = _keys(out)
        while out.next_page:
            out = await handler.handle_memory_search_op(_asked(top_k=1, page=out.next_page))
            seen += _keys(out)
        return seen

    assert await every_page() == ["first", "second", "weak"]
    assert await every_page(omit_below_threshold=True) == ["first", "second"]


async def test_a_page_that_omits_every_row_is_not_the_end_of_the_list(
    world: SimpleNamespace,
) -> None:
    _hold(world, first=0.9, weak=0.2)
    out = await handler.handle_memory_search_op(_asked(top_k=1, paging=True))
    page = await handler.handle_memory_search_op(
        _asked(top_k=1, page=out.next_page, omit_below_threshold=True)
    )
    assert _keys(page) == []
    assert (page.below_threshold_dropped, page.abstain) == (1, False)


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
async def test_a_later_page_of_an_omitting_call_still_counts(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, default: bool, asked: bool | None
) -> None:
    _hold(world, first=0.9, weak=0.2, second=0.8)
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", default)
    out = await handler.handle_memory_search_op(
        _asked(top_k=1, paging=True, omit_below_threshold=asked)
    )
    monkeypatch.setattr(settings, "memory_search_omit_below_threshold", False)
    page = await handler.handle_memory_search_op(_asked(top_k=1, page=out.next_page))
    assert (_keys(page), page.below_threshold_dropped) == (["second"], 0)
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
    assert (_keys(page), page.below_threshold_dropped) == ([], 1)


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
