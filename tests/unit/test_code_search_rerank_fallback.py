"""`_rerank_units` counts a rerank only when the service produced one.

The rerank service fails open by skipping the rerank and keeping the input order
(a provider error or an unparseable reply); that path must not count as
`inline_rerank_used = 1`.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.code.app.search.rerank import _rerank_units
from server.code.domain.units import CodeUnit
from server.memory.app import rerank as rerank_mod
from server.memory.app.rerank import RerankOutcome
from server.settings import settings


def _units(n: int = 3) -> list[CodeUnit]:
    return [
        CodeUnit(
            unit_id=f"u{i}", path=f"src/a{i}.cpp", symbol=f"f{i}", body="int x;", score=1.0 - i / 10
        )
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_fallback_returns_fused_order_and_counts_no_rerank(monkeypatch):
    async def skipped(*, endpoint, prompt_template, query, candidates, **_kw):
        return RerankOutcome(candidates, "skipped", "error")  # the service's fail-open shape

    monkeypatch.setattr("server.memory.app.rerank.rerank_outcome", skipped)
    units = _units()
    out, ordered = await _rerank_units("builtin:openai", "q", units, org="o")
    assert ordered == 0
    assert [u.unit_id for u in out] == ["u0", "u1", "u2"]


@pytest.mark.asyncio
async def test_a_real_reorder_is_counted(monkeypatch):
    async def reversed_list(*, endpoint, prompt_template, query, candidates, **_kw):
        return RerankOutcome(list(reversed(candidates)), "applied")

    monkeypatch.setattr("server.memory.app.rerank.rerank_outcome", reversed_list)
    out, ordered = await _rerank_units("builtin:openai", "q", _units(), org="o")
    assert ordered == 3
    assert [u.unit_id for u in out] == ["u2", "u1", "u0"]


@pytest.mark.asyncio
async def test_an_endpoint_reply_that_leaves_units_out_counts_only_the_ones_it_scored(
    monkeypatch,
) -> None:
    """Fails when the units an endpoint's reply leaves out, which follow the ones it scored
    in fused order, count as ordered: code.search would then keep them where they are as
    units the reranker placed, while knowledge.search counts only the scored ones."""
    payload = {
        "ranked": [
            {"memory_key": "u7", "namespace": "", "rank_score": 0.9},
            {"memory_key": "u3", "namespace": "", "rank_score": 0.4},
        ]
    }

    async def _post(
        url: str, body: Any, headers: Any, read_s: float | None = None
    ) -> httpx.Response:
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"acme": "https://rerank.example"}')
    monkeypatch.setattr(rerank_mod, "_post", _post)
    out, ordered = await _rerank_units("acme", "q", _units(50), org="o")
    assert ordered == 2
    rest = [f"u{i}" for i in range(50) if i not in (3, 7)]
    assert [u.unit_id for u in out] == ["u7", "u3", *rest]


@pytest.mark.asyncio
async def test_an_applied_order_that_agrees_with_fusion_is_counted(monkeypatch):
    """Fails when a reranker's order is taken for a skip because it equals the fused one."""

    async def agreed(*, endpoint, prompt_template, query, candidates, **_kw):
        return RerankOutcome(candidates, "applied")

    monkeypatch.setattr("server.memory.app.rerank.rerank_outcome", agreed)
    out, ordered = await _rerank_units("builtin:openai", "q", _units(), org="o")
    assert ordered == 3
    assert [u.unit_id for u in out] == ["u0", "u1", "u2"]
