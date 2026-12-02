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


@pytest.mark.asyncio
async def test_a_dropped_coverage_leg_names_the_leg() -> None:
    from server.code.app.coverage import _leg

    async def _boom() -> list[dict[str, Any]]:
        raise ConnectionError("replica gone")

    assert await _leg(_boom(), "calls") == []
    assert degradations.current() == ["code_index: calls_tests_dropped (ConnectionError)"]
