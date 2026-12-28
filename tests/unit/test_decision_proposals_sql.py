"""The decision proposal store on real SQL (clickhouse-local over schema.sql): the id read
answers every stored proposal's id, in any state and version, by its writer's key, and
only of the keys asked for; and a proposal reads back as stored, a state change copying
every column it does not set, the class of its statement among them."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import as_aware_utc
from server.memory.domain.lineage import MemoryKey, Quote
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
        source_class="derived",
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


@pytest.mark.parametrize("stated", ["external", ""])
async def test_a_state_change_keeps_the_class_a_proposal_was_stored_with(
    tmp_path: Path, stated: str
) -> None:
    """Fails when a proposal's class is not stored, not read, or left out of the row a
    state change writes, which the merged row then reads as '': the settled proposal
    would not say which class its statement declared. '' is a proposal stored with no
    class."""
    ch = KeptCH(tmp_path, ddl("decision_proposals"))
    quote = Quote("ship Friday", 2, "Ana", None, None, None, "")
    stored = _proposal("p-1", source_class=stated, quotes=(quote,))
    await store.insert("o", stored, ch=ch)
    assert await _read(ch, "p-1") == stored
    assert await store.set_state("o", stored, "superseded", ch=ch)
    assert await _read(ch, "p-1") == replace(stored, state="superseded", version=2)


async def _read(ch: KeptCH, proposal_id: str) -> store.Proposal:
    """The stored proposal `proposal_id` of `KEY`, its times in the session's zone (UTC):
    clickhouse-local prints a time without its zone."""
    read = await store.by_id("o", KEY, proposal_id, ch=ch)
    assert read is not None
    return replace(
        read, said_at=as_aware_utc(read.said_at), created_at=as_aware_utc(read.created_at)
    )
