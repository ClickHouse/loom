"""Per-file saturation in code.search's top-k assembly —
the 2nd, 3rd... unit from one path decays by decay^excess after
diversification and before the cut; the file's best unit never moves."""

from __future__ import annotations

import asyncio
from typing import Any

from server.code.app.search.window import (
    _same_path_in_window,
    _saturate_files,
    _saturation_skip_reason,
)
from server.code.domain.units import CodeUnit
from server.settings import settings


def _u(path: str, score: float, line: int = 1, symbol: str = "") -> CodeUnit:
    return CodeUnit(
        unit_id=f"{path}:{line}", path=path, score=score, start_line=line, symbol=symbol
    )


def test_three_units_of_one_file_decay_geometrically_and_the_best_is_untouched() -> None:
    a1 = _u("src/A.cpp", 0.040, 10, "A::f")
    a2 = _u("src/A.cpp", 0.038, 80, "A::g")
    a3 = _u("src/A.cpp", 0.036, 200, "A::h")
    b = _u("src/B.cpp", 0.030, 5, "B::x")
    out, moved = _saturate_files([a1, a2, a3, b], 0.5, top_k=4)
    assert [u.unit_id for u in out] == [a1.unit_id, b.unit_id, a2.unit_id, a3.unit_id]
    assert out[0].score == 0.040, "the file's best unit keeps its (coherence-lifted) score"
    assert out[2].score == 0.019, "second unit of A: 0.038 * 0.5^1"
    assert out[3].score == 0.009, "third unit of A: 0.036 * 0.5^2"
    assert moved == 3, "slots 2-4 changed occupant; slot 1 never does"


def test_gentler_decay_moves_less() -> None:
    a1, a2, b = _u("src/A.cpp", 0.040), _u("src/A.cpp", 0.038, 2), _u("src/B.cpp", 0.020)
    out, moved = _saturate_files([a1, a2, b], 0.7, top_k=3)
    assert [u.path for u in out] == ["src/A.cpp", "src/A.cpp", "src/B.cpp"]
    assert out[1].score == round(0.038 * 0.7, 6) and moved == 0
    out5, moved5 = _saturate_files([a1, a2, b], 0.5, top_k=3)
    assert out5[1].path == "src/B.cpp" and moved5 == 2


def test_header_and_source_are_different_paths() -> None:
    h = _u("src/Storages/MergeTree/MergeTreeData.h", 0.040)
    cpp = _u("src/Storages/MergeTree/MergeTreeData.cpp", 0.039)
    out, moved = _saturate_files([h, cpp], 0.5, top_k=2)
    assert [u.score for u in out] == [0.040, 0.039] and moved == 0


def test_top_slot_never_moves_and_order_is_stable_on_ties() -> None:
    a1 = _u("src/A.cpp", 0.010, 1)
    a2 = _u("src/A.cpp", 0.010, 2)
    b = _u("src/B.cpp", 0.005)
    out, _ = _saturate_files([a1, a2, b], 0.5, top_k=3)
    assert out[0].unit_id == a1.unit_id
    assert [u.score for u in out] == [0.010, 0.005, 0.005]
    assert [u.unit_id for u in out[1:]] == [a2.unit_id, b.unit_id], "stable sort keeps fusion order"


def test_the_first_units_keep_their_place_and_their_files_count_for_the_rest() -> None:
    a1 = _u("src/A.cpp", 0.040, 10, "A::f")
    a2 = _u("src/A.cpp", 0.038, 80, "A::g")
    a3 = _u("src/A.cpp", 0.036, 200, "A::h")
    b = _u("src/B.cpp", 0.030, 5, "B::x")
    # a reranker put a2 ahead of a1: neither moves nor decays, though a1 scores higher
    out, moved = _saturate_files([a2, a1, a3, b], 0.5, 4, 2)
    assert [u.unit_id for u in out] == [a2.unit_id, a1.unit_id, b.unit_id, a3.unit_id]
    assert [u.score for u in out] == [0.038, 0.040, 0.030, 0.009], "a3 is A's third unit"
    assert moved == 2


def test_window_counter_and_skip_reasons() -> None:
    ranked = [
        _u("src/A.cpp", 0.04),
        _u("src/A.cpp", 0.03, 2),
        _u("src/B.cpp", 0.02),
        _u("src/A.cpp", 0.01, 3),
    ]
    assert _same_path_in_window(ranked, 3) == 1
    assert _same_path_in_window(ranked, 4) == 2
    assert _same_path_in_window(ranked, 1) == 0
    assert (
        _saturation_skip_reason(route="hybrid", path_prefix="src/", query="merge selection")
        == "path_prefix"
    )
    assert (
        _saturation_skip_reason(route="symbol_miss_hybrid", path_prefix="", query="MergeTreeData")
        == "symbol"
    )
    assert (
        _saturation_skip_reason(route="hybrid", path_prefix="", query="how are flaky tests retried")
        == "test_intent"
    )
    assert (
        _saturation_skip_reason(route="hybrid", path_prefix="", query="how are parts merged") == ""
    )
    # a long report that mentions a test past its opening does not ask for tests
    report = (
        "Merges stop being scheduled after a part is moved to another disk. The selector "
        "skips every part whose disk is not the default one, the queue stays empty and "
        "the number of parts grows until inserts are throttled. Restarting the server "
        "brings the merges back for a while. Seen with two disks in one volume and with "
        "a tiered policy alike; the flaky integration test for moves shows it as well."
    )
    assert _saturation_skip_reason(route="hybrid", path_prefix="", query=report) == ""


def test_inline_identifier_in_relevance_window_skips_saturation() -> None:
    head = [_u("src/router.py", 0.04, symbol="pkg.router::RouterState::register_route")]
    for query in (
        "how does RouterState register a route",
        "register_route name option duplicate route",
        "what calls RouterState::register_route",
    ):
        assert (
            _saturation_skip_reason(route="hybrid", path_prefix="", query=query, head=head)
            == "named_symbol"
        )


def test_unmatched_identifier_or_plain_word_keeps_saturation() -> None:
    head = [_u("src/router.py", 0.04, symbol="pkg.router::RouterState::register_route")]
    for query in (
        "how does MissingState register a route",
        "how does RouterStateExtra register a route",
        "how is router state registered",
        "how is register routed",
    ):
        assert _saturation_skip_reason(route="hybrid", path_prefix="", query=query, head=head) == ""
    assert (
        _saturation_skip_reason(
            route="hybrid", path_prefix="", query="how does RouterState register", head=[]
        )
        == ""
    )


class _Repo:
    """Two legs that both put three chunks of one file ahead of one other file."""

    def __init__(self) -> None:
        self.rows = [
            {
                "chunk_id": "a1",
                "path": "src/A.cpp",
                "start_line": 1,
                "end_line": 9,
                "scope": "A::f",
                "lex_score": 9.0,
                "distance": 0.1,
            },
            {
                "chunk_id": "a2",
                "path": "src/A.cpp",
                "start_line": 20,
                "end_line": 29,
                "scope": "A::g",
                "lex_score": 8.0,
                "distance": 0.2,
            },
            {
                "chunk_id": "a3",
                "path": "src/A.cpp",
                "start_line": 40,
                "end_line": 49,
                "scope": "A::h",
                "lex_score": 7.0,
                "distance": 0.3,
            },
            {
                "chunk_id": "b1",
                "path": "src/B.cpp",
                "start_line": 1,
                "end_line": 9,
                "scope": "B::x",
                "lex_score": 6.0,
                "distance": 0.4,
            },
        ]

    async def code_corpus_stats(
        self, org: str, ns: str, tokens: list[str]
    ) -> tuple[dict[str, int], int]:
        return {}, 100, 56.0

    async def lexical_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return list(self.rows)

    async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return list(self.rows)

    async def symbols_fuzzy(self, *a: Any, **k: Any) -> list[Any]:
        return []

    async def unit_signals(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}


def _run(**kw: Any) -> Any:
    from server.code.app.search import search

    return asyncio.run(
        search(_Repo(), "o", "n", query="how are parts merged", top_k=3, bodies="none", **kw)
    )


def test_search_off_counts_the_window_and_the_setting_decays(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    monkeypatch.setattr(settings, "code_fusion_signals", False)  # bare RRF order
    off = _run()
    assert [u.path for u in off.units] == ["src/A.cpp"] * 3
    assert (
        off.retrieval_work["same_path_in_topk"] == 2 and "saturation" not in off.score_explanation
    )
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    on = _run()
    assert [u.path for u in on.units] == ["src/A.cpp", "src/B.cpp", "src/A.cpp"]
    assert on.units[0].unit_id == off.units[0].unit_id, "top slot never moves"
    assert on.retrieval_work["saturation_moved"] == 2 and "saturation=0.5" in on.score_explanation
    # Three cards either way; the only byte difference is the swapped card's own
    # identifying text (B's span and symbol vs A's third window) — the decay
    # adds no field to a served unit.
    assert len(on.units) == len(off.units) == 3
    assert abs(on.tokens_returned - off.tokens_returned) <= 2, "saturation must not add bytes"


def test_setting_turns_it_on_and_path_prefix_skips(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.7)
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    on = _run()
    assert "saturation=0.7" in on.score_explanation
    scoped = _run(path_prefix="src/")
    assert "saturation=skipped(path_prefix)" in scoped.score_explanation
    assert [u.path for u in scoped.units] == ["src/A.cpp"] * 3
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    assert "saturation" not in _run().score_explanation, "0 = off"


def test_cursor_pool_keeps_the_served_order_after_file_saturation(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    result = _run()
    served = [unit.unit_id for unit in result.units]
    continuation = [unit.unit_id for unit in result.pool[len(served) :]]

    assert served == ["a1", "b1", "a2"]
    assert continuation == ["a3"]
    assert set(served).isdisjoint(continuation)
    assert set(served + continuation) == {"a1", "a2", "a3", "b1"}


def test_named_symbol_query_preserves_relevance_and_cursor_order(monkeypatch: Any) -> None:
    from server.code.app.search import search

    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    repo = _Repo()
    repo.rows[0]["scope"] = "RouterState::register_route"
    result = asyncio.run(
        search(
            repo,
            "o",
            "n",
            query="how does register_route handle duplicate names",
            top_k=3,
            bodies="none",
        )
    )
    assert [u.unit_id for u in result.units] == ["a1", "a2", "a3"]
    assert [u.unit_id for u in result.pool] == ["a1", "a2", "a3", "b1"]
    assert "saturation=skipped(named_symbol)" in result.score_explanation
    assert "saturation_moved" not in result.retrieval_work


def _reranked(monkeypatch: Any, order: str, **kw: Any) -> Any:
    """The four units searched with a reranker that returns the units it reads in
    `order`, each digit a position in what it was given."""
    from server.code.app.search import search

    async def model_order(
        endpoint: str, query: str, units: list[Any], *, top: int, **k: Any
    ) -> Any:
        head = units[:top]
        return [head[int(i)] for i in order] + units[top:], True

    monkeypatch.setattr("server.code.app.search.rerank._rerank_units", model_order)
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    return asyncio.run(
        search(_Repo(), "o", "n", query="how are parts merged", top_k=4, bodies="none", **kw)
    )


def test_a_reranked_page_is_served_in_the_rerankers_order(monkeypatch: Any) -> None:
    # the reranker keeps A's three units ahead of B's, its second first, and changes no score
    result = _reranked(monkeypatch, "1023", rerank_endpoint="builtin:x")
    assert [u.unit_id for u in result.units] == ["a2", "a1", "a3", "b1"]
    assert [u.unit_id for u in result.pool] == ["a2", "a1", "a3", "b1"]
    assert result.units[0].score < result.units[1].score, "the scores are the fused ones"
    assert result.retrieval_work["saturation_moved"] == 0
    assert "saturation=0.5(below_reranked)" in result.score_explanation


def test_units_after_the_reranked_ones_are_still_spread_across_files(monkeypatch: Any) -> None:
    # the deployment's default reads two units and swaps them; a3, A's third unit, decays
    # below b1 as it does without a reranker
    monkeypatch.setattr(settings, "code_search_rerank_default", "builtin:x")
    monkeypatch.setattr(settings, "code_search_rerank_kinds", "any")
    monkeypatch.setattr(settings, "code_search_rerank_top", 2)
    result = _reranked(monkeypatch, "10")
    assert [u.unit_id for u in result.units] == ["a2", "a1", "b1", "a3"]
    assert result.retrieval_work["saturation_moved"] == 2
