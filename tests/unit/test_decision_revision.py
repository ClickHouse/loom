"""The key's revision a decision version is stamped with: read inside the write's own
consistency (`ch.sequential_reads_active`) by `decision_current.recompute` and by a
history version's write, which keeps the ordinal where it is."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision, decision_current
from server.memory.app import records as records_app
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import WriterRecord, records
from server.memory.store.records import KindRecord, RecordHistory

T0 = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
KEY = "decision:design_joins_hash_join_memory"
ME = (EXTRACTOR_AGENT, "-", "-")
MID = "00000000-0000-0000-0000-0000000000a1"


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _held(rid: str, said: float, status: str = "superseded", to: float | None = None) -> KindRecord:
    return KindRecord(
        KEY,
        ME,
        rid,
        json.dumps({"outcome": rid, "category": "design:joins", "scenario": "Hash join memory"}),
        _at(said),
        status,
        _at(said),
        None if to is None else _at(to),
        100 + int(said),
    )


class _Reads:
    def __init__(self, mp: pytest.MonkeyPatch, held: list[KindRecord], ordinal: int) -> None:
        self.ordinal_scopes: list[bool] = []
        self.restamps: list[dict[str, Any]] = []
        self.closed: list[Any] = []

        async def history(org: str, ns: str, schema: str, writers: Any, **kw: Any) -> Any:
            return list(held)

        async def ordinal_of(org: str, ns: str, keys: list[str], **kw: Any) -> Any:
            self.ordinal_scopes.append(sequential_reads_active())
            return {KEY: RecordHistory(ordinal, "{}", T0, "-", "-", 1)}

        async def restamp(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any) -> int:
            self.restamps.append(dict(changes))
            return len(changes)

        async def closed(inp: Any) -> str:
            self.closed.append(inp)
            return "rid-closed"

        async def nothing(*a: Any, **kw: Any) -> None:
            return None

        mp.setattr(records, "kind_record_history", history)
        mp.setattr(records, "held_decision_record_history", ordinal_of)
        mp.setattr(decision_current, "restamp_records", restamp)
        mp.setattr(decision_current, "_move_row", nothing)
        mp.setattr(records_app, "restamp_records", restamp)
        mp.setattr(records_app, "write_closed_record", closed)
        mp.setattr(decision, "ensure_kind_schema", nothing)


async def test_recompute_reads_the_ordinal_inside_the_scope_and_stamps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert await decision_current.retire_versions("o", "ns", KEY, ["v2"]) == "v1"
    assert reads.ordinal_scopes == [True]
    (changes,) = reads.restamps
    assert changes["v1"].record_json["revision"] == 3 and changes["v1"].status == "active"
    assert changes["v2"].status == "tombstoned"


async def test_a_recompute_that_changes_nothing_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=2), _held("v2", 2, "active")], ordinal=2)
    assert await decision_current.recompute("o", "ns", KEY) == "v2"
    assert reads.restamps == [] and reads.ordinal_scopes == [True]


async def test_a_history_version_keeps_the_ordinal_and_is_stitched_by_said_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_held("v1", 1, to=3), _held("v3", 3, "active")], ordinal=2)
    row = SimpleNamespace(org="o", namespace="ns", memory_key=KEY, memory_id=MID, tags=[])
    writer = WriterRecord(*ME, reads_record("v3"), _at(3))
    inp = DecisionRecordInput(
        org="o",
        namespace="ns",
        agent=EXTRACTOR_AGENT,
        category="design:joins",
        scenario="Hash join memory",
        outcome="Spill at half the limit",
        reasoning="It runs out of memory",
    )
    rid = await decision.write_version(row, writer, inp, None, said_at=_at(2), history=True)
    assert rid == "rid-closed" and reads.ordinal_scopes == [True]
    (closed,) = reads.closed
    assert closed.fields["revision"].value == 2
    assert closed.valid_at == _at(2) and closed.valid_to == _at(3)
    (changes,) = reads.restamps
    assert changes["v1"].valid_to == _at(2).replace(tzinfo=None)
    assert changes["v1"].read_version == 101


def reads_record(rid: str) -> str:
    return json.dumps({"outcome": rid, "category": "design:joins", "scenario": "Hash join memory"})
