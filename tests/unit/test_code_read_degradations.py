"""A code read that serves a partial answer because a read failed says so in `degraded`,
and leaves provider health alone: the store's failure is no provider's."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.observability import degradations, provider_health


@pytest.fixture(autouse=True)
def _clean():
    degradations.begin()
    provider_health.reset()
    yield
    provider_health.reset()


class _FailingRepo:
    """Every read the index would answer raises, as an unreachable replica does."""

    def __getattr__(self, name: str) -> Any:
        async def _fail(*_a: Any, **_k: Any) -> Any:
            raise ConnectionError("replica gone")

        return _fail


@pytest.mark.asyncio
async def test_an_uncounted_declined_call_is_noted_not_read_as_zero() -> None:
    from server.code.app.symbol.coverage import _declined_outgoing_safe

    seeds = [{"path": "src/a.cpp", "qualified_name": "A::f"}]
    assert await _declined_outgoing_safe(_FailingRepo(), "o", "n", seeds) == (0, 0)  # type: ignore[arg-type]
    assert degradations.current() == ["code_index: declined_calls_uncounted (ConnectionError)"]
    assert provider_health.status()["providers"] == {}


@pytest.mark.asyncio
async def test_a_failed_or_slow_enrichment_is_noted_and_a_budget_cut_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read cut by the fixed `code_enrich_timeout_s` means the store answered slowly,
    and a failed read is a fallback; a cut by the `seconds` a caller passes is what is
    left of its budget, often nothing: the budget working."""
    from server.code.app import enrich
    from server.code.app.enrich import bounded

    async def _slow() -> list[int]:
        await asyncio.sleep(1)
        return [1]

    async def _boom() -> list[int]:
        raise ConnectionError("replica gone")

    assert await bounded(_slow(), [], seconds=0.001) == []
    assert degradations.current() == []
    monkeypatch.setattr(enrich.settings, "code_enrich_timeout_s", 0.001)
    assert await bounded(_slow(), []) == []
    assert await bounded(_boom(), []) == []
    assert degradations.current() == [
        "code_index: enrichment_skipped (TimeoutError)",
        "code_index: enrichment_skipped (ConnectionError)",
    ]


@pytest.mark.asyncio
async def test_a_cached_failed_probe_is_noted_on_every_answer_that_serves_it() -> None:
    """The constructor-coverage probe keeps its lowered answer for PROBE_ERROR_TTL_S;
    each answer served from it says so, not only the first."""
    from server.code.app.symbol import coverage
    from server.code.app.ttl_cache import clear_all

    clear_all()
    try:
        assert await coverage._ctor_edge_coverage(_FailingRepo(), "o", "n") == (False, False)  # type: ignore[arg-type]
        degradations.begin()  # the next request, served from the cache: no read
        assert await coverage._ctor_edge_coverage(None, "o", "n") == (False, False)  # type: ignore[arg-type]
        assert degradations.current() == [
            "code_index: constructor_coverage_unread (ConnectionError)"
        ]
    finally:
        clear_all()


@pytest.mark.asyncio
async def test_a_cached_failed_override_probe_is_noted_on_every_answer_that_serves_it() -> None:
    """The `overrides` probe fails closed to the heuristic walk for PROBE_ERROR_TTL_S;
    each answer that walks so says why."""
    from server.code.app.symbol import dispatch
    from server.code.app.ttl_cache import clear_all

    clear_all()
    try:
        assert await dispatch._namespace_has_override_edges(_FailingRepo(), "o", "n") is False  # type: ignore[arg-type]
        degradations.begin()  # the next request, served from the cache: no read
        assert await dispatch._namespace_has_override_edges(None, "o", "n") is False  # type: ignore[arg-type]
        assert degradations.current() == ["code_index: override_coverage_unread (ConnectionError)"]
    finally:
        clear_all()


def test_a_later_page_of_a_degraded_search_names_the_first_pages_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pool is what the first page's fallbacks left (lexical only after a dropped
    vector leg): page 2, served from it in another request, says so too."""
    from types import SimpleNamespace

    from server.code.api.models_search import CodeSearchInput
    from server.code.app import search, search_cursor
    from server.code.app.search import handler
    from server.code.domain.search_scope import build_scope
    from server.code.domain.units import CodeUnit
    from server.settings import settings
    from tests.unit.test_code_missing_vector_routes import _ModelFilteringRepo

    for name, value in {
        "code_intel_enabled": True,
        "code_org": "o",
        "code_namespace": "n",
        "code_trace_log_enabled": False,
        "code_risk_annotations": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    model = handler._embedding_model_name()
    repo = _ModelFilteringRepo(model)
    stored: dict[str, Any] = {}

    def put_pool(org: str, ns: str, key: str, payload: dict[str, Any], **_: Any) -> None:
        stored["payload"] = payload

    async def get_pool(*_: Any) -> dict[str, Any]:
        return {"payload": stored["payload"], "indexed_commit": "c" * 40}

    async def as_of(*_: Any) -> dict[str, Any]:
        return {"commit": "c" * 40}

    async def no_retrieval(*_: Any, **__: Any) -> Any:
        raise AssertionError("a later page is served from the pool")

    monkeypatch.setattr(search_cursor, "enabled", lambda: True)
    monkeypatch.setattr(search_cursor, "put_pool", put_pool)
    monkeypatch.setattr(search_cursor, "get_pool", get_pool)
    monkeypatch.setattr(handler, "CodeRepo", lambda: repo)
    monkeypatch.setattr(handler, "index_as_of", as_of)
    monkeypatch.setattr(search, "search", no_retrieval)
    request = CodeSearchInput(query="q", top_k=1)
    pool = [CodeUnit(unit_id="L1", path="src/a.cpp"), CodeUnit(unit_id="L2", path="src/b.cpp")]
    first = SimpleNamespace(
        pool=pool,
        units=pool[:1],
        abstain=False,
        failure_reason="",
        route="hybrid",
        retrieval_risk="low",
        retrieval_confidence=0.9,
        route_agreement=1.0,
        calibration_explanation="",
        top_similarity=0.5,
        score_explanation="",
    )
    degradations.partial("code_index", "vector_leg_dropped", "DatabaseError")
    cursor = handler._issue_search_cursor(
        request,
        "o",
        "n",
        first,  # type: ignore[arg-type]
        run_id="run",
        embedding_model=model,
        indexed_commit="c" * 40,
        scope=build_scope(),
    )

    async def page_two() -> tuple[Any, list[str]]:
        degradations.begin()  # another request
        out = await handler.handle_code_search(request.model_copy(update={"cursor": cursor}))
        return out, degradations.current()

    out, notes = asyncio.run(page_two())
    assert [u.unit_id for u in out.results] == ["L2"]
    assert notes == ["code_index: vector_leg_dropped (DatabaseError)"]


@pytest.mark.asyncio
async def test_a_map_without_its_hubs_says_so_and_is_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import context, fan_in

    class _Repo:
        async def get_state(self, *_: Any) -> str:
            return "head"

        async def top_summaries(self, *_: Any, **__: Any) -> list[Any]:
            return []

        async def top_files_by_callers(self, *_: Any, **__: Any) -> list[Any]:
            raise ConnectionError("replica gone")

    async def _boom(*_: Any, **__: Any) -> list[Any]:
        raise ConnectionError("replica gone")

    monkeypatch.setattr(fan_in, "top_under", _boom)
    monkeypatch.setattr(context, "_MAP_CACHE", context.TtlCache(900.0))
    artifact = await context._render_map(_Repo(), "o", "n", "", 2000)  # type: ignore[arg-type]
    assert artifact.text.startswith("# Repo map")
    assert degradations.current() == [
        "code_index: call_graph_hubs_dropped (ConnectionError)",
        "code_index: most_called_dropped (ConnectionError)",
    ]
    assert context._MAP_CACHE.get(("o", "n", "", 2000, "head")) is None


@pytest.mark.asyncio
async def test_unread_issue_titles_are_noted() -> None:
    from server.code.app.blame import _issue_titles

    assert await _issue_titles(_FailingRepo(), "o", "n", {1: [42]}, ["fix"]) == {}  # type: ignore[arg-type]
    assert degradations.current() == ["tracker: issue_titles_unread (ConnectionError)"]


@pytest.mark.asyncio
async def test_a_dropped_coverage_leg_names_the_leg() -> None:
    from server.code.app.coverage import _leg

    async def _boom() -> list[dict[str, Any]]:
        raise ConnectionError("replica gone")

    assert await _leg(_boom(), "calls") == []
    assert degradations.current() == ["code_index: calls_tests_dropped (ConnectionError)"]


@pytest.mark.asyncio
async def test_a_dropped_fan_in_read_is_noted() -> None:
    """A search ranked without fan-in, which `min_fan_in` would then empty, says so."""
    from types import SimpleNamespace

    from server.code.app import fan_in

    units = [SimpleNamespace(unit_id="u1")]
    assert await fan_in.annotate_units(_FailingRepo(), "o", "n", units) == 0  # type: ignore[arg-type]
    assert degradations.current() == ["code_index: fan_in_dropped (ConnectionError)"]
    assert provider_health.status()["providers"] == {}


@pytest.mark.asyncio
async def test_a_fallback_the_ops_own_field_reports_is_in_degraded_too() -> None:
    """`degraded` is the one field a client checks: a failed candidate-site read already
    says so in the block's note, and is listed there as well."""
    from server.code.app import candidates

    block = await candidates.caller_candidates(
        _FailingRepo(),  # type: ignore[arg-type]
        "o",
        "n",
        [{"symbol": "pkg.mod::send", "path": "a.py"}],
        [],
        max_nodes=5,
        virtual=False,
    )
    assert block.note == "candidate read failed; none listed"
    assert degradations.current() == ["code_index: candidate_sites_unread (ConnectionError)"]
    assert provider_health.status()["providers"] == {}
