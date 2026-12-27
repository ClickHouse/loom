"""Decision reads as memory.get, memory.search, search.query and memory.history serve them,
built from the ops' own output models, so a renamed field fails the citation tests that
read it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.memory.api.models_crud import MemoryGetOutput
from server.memory.api.models_loom_search import DecisionQuoteHit
from server.memory.api.models_search import _MemorySearchHit
from server.memory.api.models_temporal import (
    DecisionVersionOut,
    LineageOut,
    MemoryHistoryOutput,
    _MemoryHistoryRow,
)
from server.memory.api.models_trust import QuoteOut


def quote(**fields: Any) -> dict[str, Any]:
    """A mined decision's quote as memory.get serves it (`QuoteOut`)."""
    return QuoteOut(**fields).model_dump(mode="json")


def got(**fields: Any) -> dict[str, Any]:
    """A memory.get answer that found its row."""
    return MemoryGetOutput(found=True, **fields).model_dump(mode="json")


def search_hit(**fields: Any) -> dict[str, Any]:
    """One memory.search hit."""
    hit = _MemorySearchHit(
        memory_type="semantic",
        content_excerpt="",
        distance=0.1,
        similarity=0.9,
        rank_score=0.9,
        **fields,
    )
    return hit.model_dump(mode="json")


def searched(quote: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
    """One memory hit of a search.query answer: a memory.search hit with, for a decision,
    where its quote was said (`DecisionQuoteHit`, from `quote`'s fields)."""
    hit = search_hit(**fields)
    if quote is not None:
        hit["quote"] = DecisionQuoteHit(**quote).model_dump(mode="json")
    return hit


def version(*sources: dict[str, Any], **fields: Any) -> DecisionVersionOut:
    """One version of a decision as memory.history serves it (`DecisionVersionOut`), listing
    `sources` as its lineage (`LineageOut`)."""
    return DecisionVersionOut(lineage=[LineageOut(**source) for source in sources], **fields)


def history(*decision_versions: DecisionVersionOut, **row: Any) -> dict[str, Any]:
    """A memory.history answer of a decision key: one row, of `row`'s fields, and the
    decision's `decision_versions`."""
    written = datetime(2026, 3, 1, tzinfo=UTC)
    rows = [_MemoryHistoryRow(memory_id="mem-0a1b", confidence=1.0, created_at=written, **row)]
    return MemoryHistoryOutput(rows=rows, decision_versions=list(decision_versions)).model_dump(
        mode="json"
    )
