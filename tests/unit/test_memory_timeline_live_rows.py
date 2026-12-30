"""memory.timeline serves live rows only: the latest version of a deleted row
keeps its vector (embedding_dim > 0), so the read must say tombstoned_at IS NULL,
and expired or retired rows stay out as they do on every other read."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app.curation import fetch_timeline
from server.memory.app.identity import EntityIdentity
from tests.unit import clickhouse_local


class _CH:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.sql.append(sql)
        self.params = params or {}
        return []


def test_timeline_reads_only_live_served_rows() -> None:
    ch = _CH()
    asyncio.run(
        fetch_timeline(org="o", namespace="n", entities=["nate"], ch=ch, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    )
    [sql] = ch.sql
    assert "tombstoned_at IS NULL" in sql
    assert "(expires_at IS NULL OR expires_at > now())" in sql
    assert "status IN ('active', 'conflicted')" in sql
    # the class that fences a copied row's excerpt
    assert "source_class" in sql.split("FROM", 1)[0]


def test_timeline_entity_matches_every_spelling_a_row_can_hold() -> None:
    """A row an older version wrote says "toma"; one a writer kept plural says "repos".
    With no join in the namespace, the timeline's names are the asked name's spellings."""
    for name, spellings in (("Tomas", {"toma", "tomas"}), ("repo", {"repo", "repos"})):
        assert set(EntityIdentity("o", "n").matching(name)) == spellings


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_fact_that_ended_with_no_start_sits_at_its_end() -> None:
    """A fact that ended before it was written, with no start, happened at its end: the
    timeline orders and windows it there, not at its write, and returns that time as
    `event_at`, the key its merge with per-item decisions orders by. Fails when it sits
    at its write and a window around its end misses it, or when the statement's window,
    order or `event_at` reads another expression."""
    from server.memory.app.curation import _EVENT_AT

    rows = clickhouse_local.run(
        [],
        f"""SELECT k, toString({_EVENT_AT}) AS at FROM values(
            'k String, valid_at Nullable(DateTime), valid_to Nullable(DateTime), created_at DateTime',
            ('ended', NULL, '2026-03-01 00:00:00', '2026-12-12 00:00:00'),
            ('stated', '2026-02-01 00:00:00', '2026-03-01 00:00:00', '2026-12-12 00:00:00'),
            ('undated', NULL, NULL, '2026-12-12 00:00:00'),
            ('ends_later', NULL, '2027-01-01 00:00:00', '2026-12-12 00:00:00'))
        ORDER BY k""",
    )
    assert {r["k"]: r["at"] for r in rows} == {
        "ended": "2026-03-01 00:00:00",
        "ends_later": "2026-12-12 00:00:00",
        "stated": "2026-02-01 00:00:00",
        "undated": "2026-12-12 00:00:00",
    }
    ch = _CH()
    asyncio.run(
        fetch_timeline(  # type: ignore[arg-type]
            org="o",
            namespace="n",
            entities=["x"],
            since=datetime(2026, 1, 1),
            until=datetime(2026, 4, 1),
            ch=ch,
            scope=WHOLE_NAMESPACE,
        )
    )
    for clause in (
        f"{_EVENT_AT} >= {{since:DateTime}}",
        f"{_EVENT_AT} <= {{until:DateTime}}",
        f"ORDER BY {_EVENT_AT}",
        f"{_EVENT_AT} AS event_at",
    ):
        assert clause in ch.sql[0], clause


@pytest.mark.parametrize(
    ("stored", "served"),
    [("asserted", ""), ("derived", ""), ("external", "external"), ("", "imported")],
)
def test_an_event_names_the_copied_class_its_row_was_stored_with(
    monkeypatch: pytest.MonkeyPatch, stored: str, served: str
) -> None:
    """An event names its row's class when it was copied, so its excerpt is fenced, and
    `imported` for a row that names none; a row written in Loom names none."""
    from server.memory.api.models_temporal import MemoryTimelineInput
    from server.memory.app import curation

    async def rows(**_: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": "k1",
                "memory_type": "semantic",
                "content_excerpt": "x",
                "created_at": datetime(2026, 1, 1),
                "namespace": "n",
                "source_class": stored,
                "total_matching": 1,
            }
        ]

    async def no_trust(*_: Any) -> None:
        return None

    monkeypatch.setattr(curation, "fetch_timeline", rows)
    monkeypatch.setattr(curation, "apply_head_trust", no_trust)
    out = asyncio.run(
        curation.handle_memory_timeline(
            MemoryTimelineInput(org="o", namespace="n", agent="a", tags=["ops"])
        )
    )
    assert [e.source_class for e in out.events] == [served]
