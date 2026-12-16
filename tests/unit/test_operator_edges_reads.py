"""The edge reads the upstream rule and a hypothesis's status take their edges from
(`server.memory.store.operator_edges`): each reads when the edge was first declared, and
the paged evidence read reads every page of a key slice, each from the cursor at the last
page's last edge, at most `EDGE_KEYS` keys a slice, so no status is derived from part of a
hypothesis's edges."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.domain.upstream import Edge
from server.memory.store import operator_edges
from tests.unit.ch_fake import RecordingCH

pytestmark = pytest.mark.upstream_edges

# Stored naive, to the microsecond; `created_at` is stored to the second.
DECLARED = datetime(2026, 3, 1, 12, 0, 0, 250)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "from_key": "decisions/db",
        "to_key": "assumption/pg",
        "relation": "depends_on",
        "created_at": DECLARED.replace(microsecond=0),
        "author": "ana",
        "run_id": "-",
        "tombstoned_at": None,
        "declared_at": DECLARED,
    } | over


@pytest.mark.parametrize(
    "read",
    [
        lambda ch: operator_edges.counted_edges("o", "n", ["decisions/db"], ch=ch),
        lambda ch: operator_edges.edges_into("o", "n", ["assumption/pg"], ch=ch),
        lambda ch: operator_edges.counted_edge_window("o", "n", after="", end=None, ch=ch),
        lambda ch: operator_edges.evidence_into("o", "n", ["assumption/pg"], ch=ch),
    ],
    ids=["counted_edges", "edges_into", "counted_edge_window", "evidence_into"],
)
async def test_every_reader_of_as_edge_selects_declared_at(
    read: Callable[[RecordingCH], Awaitable[list[Edge]]],
) -> None:
    # Fails when a statement that feeds `as_edge` leaves the column out: every edge it
    # read would look declared by an older build.
    ch = RecordingCH().on("FROM loom.operator_edges", [_row()])
    (edge,) = await read(ch)
    assert "declared_at" in ch.calls[0].sql.split("FROM", 1)[0]
    assert edge.declared == DECLARED.replace(tzinfo=UTC)


def test_as_edge_reads_a_missing_declaration_as_none() -> None:
    edge = operator_edges.as_edge(_row(declared_at=None))
    assert edge.declared is None
    assert edge.written_at == DECLARED.replace(microsecond=0, tzinfo=UTC)


class _CH:
    """Answers each statement from `pages`, in order, and keeps the parameters sent."""

    def __init__(self, *pages: list[dict[str, Any]]) -> None:
        self.pages = list(pages)
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.params.append(params)
        return self.pages.pop(0) if self.pages else []


def _rows(n: int, start: int = 0) -> list[dict[str, Any]]:
    return [
        {
            "from_key": f"exp:{i:05d}",
            "to_key": "hyp:x",
            "relation": "refutes",
            "created_at": datetime(2026, 12, 14),
            "declared_at": datetime(2026, 12, 14, 9, 30, 0, 123456),
            "author": "agent:a",
            "run_id": "-",
            "tombstoned_at": None,
        }
        for i in range(start, start + n)
    ]


def test_evidence_into_reads_every_page() -> None:
    ch = _CH(_rows(operator_edges.EDGE_PAGE), _rows(3, operator_edges.EDGE_PAGE))
    edges = asyncio.run(operator_edges.evidence_into("o", "n", ["hyp:x"], ch=ch))  # type: ignore[arg-type]
    assert len(edges) == operator_edges.EDGE_PAGE + 3 and len(ch.params) == 2
    first, second = ch.params
    assert (first["af"], first["at"], first["ar"]) == ("", "", "")
    last = f"exp:{operator_edges.EDGE_PAGE - 1:05d}"
    assert (second["af"], second["at"], second["ar"]) == (last, "hyp:x", "refutes")
    assert first["relations"] == ["refutes", "supports", "tests", "validates"]
    # When it was declared, to the microsecond.
    assert edges[0].declared is not None and edges[0].declared.microsecond == 123456


def test_edge_reads_slice_at_edge_keys() -> None:
    ch = _CH()
    keys = [f"hyp:{i:03d}" for i in range(250)]
    assert asyncio.run(operator_edges.evidence_into("o", "n", keys, ch=ch)) == []  # type: ignore[arg-type]
    assert [len(p["keys"]) for p in ch.params] == [100, 100, 50]
    assert [k for p in ch.params for k in p["keys"]] == keys


def test_the_evidence_statement_reads_one_page_past_the_cursor() -> None:
    sql = operator_edges._EVIDENCE_INTO_SQL
    assert "declared_at" in sql and "LIMIT {page:UInt32}" in sql
    assert "ORDER BY from_key, to_key, relation" in sql and "from_key >= {af:String}" in sql
