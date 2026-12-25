"""memory.ask's primary retrieval keeps two kinds of row out of synthesis.

The first is a declared-`external` row nobody attested. It is held out while
LOOM_MEMORY_ASK_EXCLUDE_UNVERIFIED_EXTERNAL is on (the default). The second is
a superseded row, which leaves the pool unless the caller asked for retired
rows with `include_superseded`. Either way the search result the caller sees
is untouched: only the synthesis pool changes. The pure filters have their own
tests; these check that `_retrieve` applies them under the settings that
govern them.
"""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.app.ask import pool
from server.settings import settings


def _hit(key: str, **over: Any) -> NS:
    base: dict[str, Any] = {
        "memory_key": key,
        "source_class": "asserted",
        "verified": False,
        "status": "active",
        "content_excerpt": f"{key} fact",
        "value": f"{key} fact",
    }
    base.update(over)
    return NS(**base)


HITS = [
    _hit("vendor_doc", source_class="external"),
    _hit("vendor_doc_attested", source_class="external", verified=True),
    _hit("old_price", status="superseded"),
    _hit("price"),
]


def _run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    include_superseded: bool = False,
    hits: list[Any] | None = None,
) -> pool._AskRun:
    async def _search(_inp: Any) -> NS:
        return NS(results=list(HITS if hits is None else hits))

    async def _no_masks(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr(pool, "superseded_rows_for_pool", _no_masks)
    return pool._AskRun(
        search_input=NS(namespace="n", include_superseded=include_superseded),
        question="what does it cost?",
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
    )


def _keys(hits: list[Any]) -> list[str]:
    return [h.memory_key for h in hits]


async def test_defaults_hold_out_unattested_external_and_superseded_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert settings.memory_ask_exclude_unverified_external is True
    run = _run(monkeypatch)
    await pool._retrieve(run)
    assert _keys(run.ranked) == ["vendor_doc_attested", "price"]
    assert run.superseded_dropped == 1
    assert _keys(run.retrieval.results) == _keys(HITS), "the caller's hits are untouched"


async def test_the_probation_setting_off_lets_external_rows_through(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    settings_override(memory_ask_exclude_unverified_external=False)
    run = _run(monkeypatch)
    await pool._retrieve(run)
    assert _keys(run.ranked) == ["vendor_doc", "vendor_doc_attested", "price"]


async def test_a_caller_asking_for_retired_rows_keeps_them_in_the_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(monkeypatch, include_superseded=True)
    await pool._retrieve(run)
    assert "old_price" in _keys(run.ranked) and run.superseded_dropped == 0
    assert "vendor_doc" not in _keys(run.ranked), "probation is independent of supersession"


def _chunk_hit(index: int, classes: list[str], unattested: bool) -> Any:
    """A memory.search chunk hit as its leg builds it from a stage 2 row and the wire
    conversion keeps it."""
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.retrieval.chunks import _chunk_primary_hit
    from server.memory.app.search.vector_legs import _stamp_row_fields
    from tests.unit.test_memory_search_service import _q
    from tests.unit.test_untrusted_fence import _chunk_row

    row = {**_chunk_row(classes, "", index=index), "parent_unattested_external": int(unattested)}
    hit = _chunk_primary_hit(
        row, _q(query_text="refunds"), set(), set(), boost=0.0, parity=False, alpha=0.5
    )
    return _stamp_row_fields(
        hit,
        _MemorySearchHit(
            memory_key=hit.memory_key,
            memory_type=hit.memory_type,
            content_excerpt=hit.content_excerpt,
            distance=hit.distance,
            similarity=1.0 - hit.distance,
            rank_score=hit.rank_score,
            source=hit.source,
            source_class=hit.source_class,
        ),
    )


async def test_a_chunk_speaks_as_the_memory_it_was_cut_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk of an external memory takes the memory's attestation: it is held out when
    one of the memory's live `external` rows does not attest its content and stays when
    every one does, as the memory's own hit is, whatever class it names, so a chunk of an
    unattested `external` row beside an `imported` one, which names `imported`, is held
    too; a chunk of Loom's own text stays. The hits the caller sees are untouched."""
    hits = [
        _chunk_hit(0, ["external"], unattested=False),
        _chunk_hit(1, ["external"], unattested=True),
        _chunk_hit(2, ["asserted"], unattested=False),
        _chunk_hit(3, ["external", "imported"], unattested=True),
        _chunk_hit(4, ["external", "imported"], unattested=False),
    ]
    assert [h.source_class for h in hits] == ["external", "external", "", "imported", "imported"]
    assert all(h.verified is False for h in hits)  # the wire field is the row's alone
    run = _run(monkeypatch, hits=hits)
    await pool._retrieve(run)
    assert _keys(run.ranked) == ["chunk:s1:0", "chunk:s1:2", "chunk:s1:4"]
    assert _keys(run.retrieval.results) == _keys(hits)
