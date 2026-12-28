"""Decision reads as memory.get, memory.search, search.query, memory.history and
memory.chain serve them, built from the ops' own output models, so a renamed field fails
the citation tests that read it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.memory.api.models_chain import ChainEdge, ChainNode, ChainRow, MemoryChainOutput
from server.memory.api.models_crud import MemoryGetOutput
from server.memory.api.models_decision import DecisionRow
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


def lineage(**fields: Any) -> dict[str, Any]:
    """One source of a decision version, as memory.history serves it (`LineageOut`)."""
    return LineageOut(**fields).model_dump(mode="json")


def decision_version(**fields: Any) -> dict[str, Any]:
    """One version of a decision, as memory.history serves it (`DecisionVersionOut`)."""
    return DecisionVersionOut(**fields).model_dump(mode="json")


def history_row(version: int, value: Any = None) -> dict[str, Any]:
    """One memory.history row of `version`, holding `value`."""
    row = _MemoryHistoryRow(
        memory_id=f"m{version}",
        version=version,
        version_text=str(version),
        value=value,
        confidence=1.0,
        created_at="2026-03-01T09:00:00Z",
    )
    return row.model_dump(mode="json")


def history(rows: list[dict[str, Any]], versions: list[dict[str, Any]]) -> dict[str, Any]:
    """A memory.history answer: its `rows` and its decision's `versions`."""
    return MemoryHistoryOutput(rows=rows, decision_versions=versions).model_dump(mode="json")


def chain(
    seed: str,
    seed_decision: dict[str, Any] | None = None,
    edges: Sequence[dict[str, Any]] = (),
    linked: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    """A memory.chain answer from `seed`: its decision record (`DecisionRow` fields), the
    `edges` (`ChainEdge` fields) and a node one hop away for each `(memory_key, namespace)`
    it links, the namespace '' for the seed's own."""
    ends = [(seed, "", 0), *((key, namespace, 1) for key, namespace in linked)]
    nodes = [
        ChainNode(
            memory_key=key,
            hop=hop,
            direction="impact" if hop else "seed",
            namespace=namespace,
            rows=[
                ChainRow(
                    memory_id=f"m-{key}",
                    agent="-",
                    user_id="-",
                    session_id="-",
                    memory_type="semantic",
                )
            ],
        )
        for key, namespace, hop in ends
    ]
    answer = MemoryChainOutput(
        seed=seed,
        seed_decision=DecisionRow(**seed_decision) if seed_decision is not None else None,
        nodes=nodes,
        edges=[ChainEdge(sentence="", at="2026-03-05T09:00:00Z", **e) for e in edges],
    )
    return answer.model_dump(mode="json")
