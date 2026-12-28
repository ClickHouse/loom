"""The decision proposal store's id read on real SQL (clickhouse-local over schema.sql):
every stored proposal's id, in any state and version, by its writer's key, and only of
the keys asked for."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.memory.domain.lineage import MemoryKey
from server.memory.store import decision_proposals as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

AT = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
KEY: MemoryKey = ("trunk", "loom-decisions", "-", "-", "decision:k")
OTHER: MemoryKey = ("trunk", "loom-decisions", "-", "-", "decision:other")


def _proposal(proposal_id: str, key: MemoryKey = KEY, **over: Any) -> store.Proposal:
    base = store.Proposal(
        key=key,
        proposal_id=proposal_id,
        base_record_id="r1",
        record_json='{"outcome": "ship Friday"}',
        said_at=AT,
        doc_namespace="docs",
        source_uri="thread.md",
        doc_user_id="u",
        quotes=(),
        state="pending",
        decided_by="",
        decided_at=None,
        created_at=AT,
        version=1,
    )
    return replace(base, **over)


async def test_the_ids_of_every_stored_proposal_are_read_by_key(tmp_path: Path) -> None:
    """Fails when the id read leaves out a settled proposal, answers one id twice for a
    proposal stored at two versions, or reads a key it was not asked for."""
    ch = KeptCH(tmp_path, ddl("decision_proposals"))
    for p in (
        _proposal("p-1"),
        _proposal("p-1", state="superseded", version=2),
        _proposal("p-2", state="accepted"),
        _proposal("p-3", key=OTHER),
    ):
        await store.insert("o", p, ch=ch)
    assert await store.ids_of("o", "trunk", ["decision:k"], ch=ch) == {
        KEY: frozenset({"p-1", "p-2"})
    }
    assert await store.ids_of("o", "trunk", [], ch=ch) == {}
