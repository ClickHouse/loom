"""The writes of `loom.decision_proposals` (`server.memory.store.decision_proposals`): a
new proposal stored whole and read back as stored, with the class of its statement, and a
state change that lands only over the version read and copies that class."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.domain.lineage import Quote
from server.memory.store import decision_proposals as store
from tests.unit.ch_fake import RecordingCH

_SAID = datetime(2026, 4, 2, 10, 0, tzinfo=UTC)


def _proposal(**over: Any) -> store.Proposal:
    base: dict[str, Any] = dict(
        key=("ns", "loom-decisions", "-", "-", "decision:k"),
        proposal_id="p1",
        base_record_id="r1",
        record_json='{"outcome": "ship it later"}',
        source_class="external",
        said_at=_SAID,
        doc_namespace="docs",
        source_uri="thread.md",
        doc_user_id="u1",
        quotes=(Quote("ship it later", None, "", None, None, None, ""),),
        state="pending",
        decided_by="",
        decided_at=None,
        created_at=_SAID,
        version=0,
    )
    base.update(over)
    return store.Proposal(**base)


async def test_insert_stores_every_column_and_stamps_a_version() -> None:
    ch = RecordingCH()
    await store.insert("o", _proposal(), ch=ch)
    (row,) = ch.inserted(store.TABLE)
    assert set(row) == set(store.COLUMNS)
    assert row["org"] == "o" and row["memory_key"] == "decision:k" and row["doc_user_id"] == "u1"
    assert row["state"] == "pending" and row["base_record_id"] == "r1" and row["version"] > 0
    assert '"ship it later"' in row["quotes"] and row["source_class"] == "external"


@pytest.mark.parametrize("stated", ["external", "derived", "imported", ""])
async def test_a_proposal_reads_back_as_it_was_stored(stated: str) -> None:
    """Fails when the row a proposal is stored as, or the proposal read from that row,
    drops the class of its statement: an accept would then write the statement's text
    with the class of the decision alone. '' is a proposal stored with no class."""
    ch = RecordingCH()
    stored = _proposal(source_class=stated, version=7)
    await store.insert("o", stored, ch=ch)
    (row,) = ch.inserted(store.TABLE)
    ch.on("FROM loom.decision_proposals FINAL", [row])
    assert await store.by_id("o", stored.key, "p1", ch=ch) == stored


async def test_a_state_change_lands_over_the_version_read_and_is_read_back() -> None:
    ch = RecordingCH().on("SELECT state, version", [{"state": "superseded", "version": 8}])
    assert await store.set_state("o", _proposal(version=7), "superseded", ch=ch)
    write, back = ch.statements()
    assert write.sql.startswith("INSERT INTO loom.decision_proposals")
    assert "FINAL" in write.sql and "version = {ver:UInt64}" in write.sql
    assert write.params["ver"] == 7 and write.params["state"] == "superseded"
    assert "{state:String}" in write.sql and "version + 1" in write.sql
    # The class is named once in the inserted columns and once copied as stored.
    assert write.sql.count("source_class") == 2
    assert back.params["pid"] == "p1"


async def test_a_reviewers_decision_stamps_when_never_who() -> None:
    """Fails when a proposal stores who decided it: an erasure of that person reaches the
    review records and the audit rows, not a mined proposal."""
    ch = RecordingCH().on("SELECT state, version", [{"state": "declined", "version": 8}])
    assert await store.set_state("o", _proposal(version=7), "declined", decided=True, ch=ch)
    write, _ = ch.statements()
    assert write.params["decided"] == 1 and "now64(3, 'UTC')" in write.sql
    # `decided_by` is named once in the inserted columns and once copied as stored.
    assert write.sql.count("decided_by") == 2
    key = {"org", "ns", "agent", "user_id", "session_id", "key", "pid"}
    assert set(write.params) == {*key, "ver", "state", "decided"}


async def test_a_state_change_another_writer_won_is_not_counted() -> None:
    ch = RecordingCH().on("SELECT state, version", [{"state": "accepted", "version": 8}])
    assert not await store.set_state("o", _proposal(version=7), "superseded", ch=ch)


async def test_the_pending_read_keeps_pending_proposals_and_the_stored_read_every_state() -> None:
    ch = RecordingCH().on("FROM loom.decision_proposals FINAL", [])
    await store.pending_of("o", "ns", ["decision:k"], ch=ch)
    await store.stored_of("o", "ns", ["decision:k"], ch=ch)
    pending, stored = ch.statements()
    assert "state = 'pending'" in pending.sql
    assert "state" not in stored.sql.split("WHERE", 1)[1]
    assert pending.params["keys"] == stored.params["keys"] == ["decision:k"]
