"""A calibration row is applied by the next `code.search` on the branch that holds it and
on the members that read the repository's, repeated queries included.

`code.calibrate` writes the namespace's row, the branches without a row of their own
resolve their repository's (`resolve_code_thresholds`), and a served answer is memoised
(`server/code/app/search_memo.py`). The memo replays the explanation, the abstain verdict
and the retrieval confidence a search computed, so its key has to name the thresholds the
search applied: a query asked before the row and again after it must not be answered from
the earlier thresholds.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app import search_memo
from server.code.app.common import resolve_code_thresholds
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.app.search.handler import handle_code_search
from server.code.store.index import content_store
from server.memory.app import embedder_calibration as ec
from server.settings import settings
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ROW_ABSTAIN = 0.52


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    async def eligible(_org: str, _ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_search_memo_enabled", True)
    ec.clear_ns_overrides()
    try:
        yield await sw.build(unique_org("store-calib"), 2)
    finally:
        ec.clear_ns_overrides()
        sw.reset()


def _row() -> ec.CalibrationResult:
    return ec.CalibrationResult(
        similar_pairs_n=30,
        distractor_pairs_n=20,
        similar_p10=0.8,
        similar_p25=0.85,
        similar_p50=0.9,
        similar_p75=0.95,
        distractor_p50=0.3,
        distractor_p90=0.4,
        noise_floor=ROW_ABSTAIN - 0.05,
        rerank_skip_above=0.9,
        hyde_fallback_threshold=0.6,
        query_rewrite_threshold=0.55,
        abstain_threshold=ROW_ABSTAIN,
        conflict_threshold=0.9,
        duplicate_threshold=0.95,
        embedder_model=ec._served_model(),
        is_fake=False,
    )


async def _applied(w: sw.World, ns: str, query: str) -> float:
    """The abstain threshold the search of `query` on `ns` reports having applied, asked
    the way a client asks: no `fresh`, so the memo may answer."""
    inp = sw.search_input(w, ns, query).model_copy(update={"fresh": False, "legs": "hybrid"})
    out = await handle_code_search(inp)
    await asyncio.gather(*search_memo._TASKS)
    found = re.search(r"abstain_threshold=([0-9.]+)", out.calibration_explanation)
    assert found, out.calibration_explanation
    return float(found.group(1))


async def test_a_calibration_row_is_applied_to_a_repeated_query_by_the_branch_and_its_members(
    world: sw.World,
) -> None:
    w = world
    pinned, member = w.members
    await store_pin.pin(w.org, pinned, repo=w.repo)
    query = "shared helper returns sharednugget"
    scalar = (await resolve_code_thresholds(w.org, pinned))[0]
    assert scalar != ROW_ABSTAIN
    for ns in (pinned, member):
        assert await _applied(w, ns, query) == pytest.approx(scalar, abs=0.005)

    await ec.persist_namespace_calibration(w.org, pinned, _row())

    # What `resolve_code_thresholds` serves, and what the same question now reports.
    assert (await resolve_code_thresholds(w.org, pinned))[0] == pytest.approx(ROW_ABSTAIN)
    assert (await resolve_code_thresholds(w.org, member))[0] == pytest.approx(ROW_ABSTAIN)
    for ns in (pinned, member):
        assert await _applied(w, ns, query) == pytest.approx(ROW_ABSTAIN, abs=0.005)
