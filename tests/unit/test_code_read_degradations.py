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
async def test_an_enrichment_cut_by_its_bound_is_noted() -> None:
    from server.code.app.enrich import bounded

    async def _slow() -> list[int]:
        await asyncio.sleep(1)
        return [1]

    assert await bounded(_slow(), [], seconds=0.001) == []
    assert degradations.current() == ["code_index: enrichment_skipped (TimeoutError)"]


@pytest.mark.asyncio
async def test_a_dropped_coverage_leg_names_the_leg() -> None:
    from server.code.app.coverage import _leg

    async def _boom() -> list[dict[str, Any]]:
        raise ConnectionError("replica gone")

    assert await _leg(_boom(), "calls") == []
    assert degradations.current() == ["code_index: calls_tests_dropped (ConnectionError)"]
