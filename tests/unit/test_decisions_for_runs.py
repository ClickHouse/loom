"""`decisions_for_runs`: the decisions recorded under each of several runs, read with one
key statement, one record statement and one read of the writers' rows for a namespace,
whatever the number of runs."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import pytest

from server.memory.app.decision import decisions_for_runs
from tests.unit.ch_fake import RecordingCH

KEYS_BY_RUN = "JSONExtractString(record_json, 'run_id') IN"


def _record(key: str, run_id: str, minute: int) -> dict[str, Any]:
    payload = {"category": "deploy", "scenario": key, "outcome": f"o-{key}", "run_id": run_id}
    return {
        "memory_key": key,
        "rid": f"rec-{key}",
        "record_json": json.dumps(payload),
        "valid_at": None,
        "created_at": datetime(2026, 9, 11, 12, minute),
        "proposed": False,
        "identity_agent": "a",
        "user_id": "-",
        "session_id": "-",
    }


@pytest.fixture
def heads(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[str, ...]]]:
    """Each read of the writers' live rows, by its identity keys; none is found."""
    reads: list[list[tuple[str, ...]]] = []

    async def _heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], Any]:
        reads.append(keys)
        return {}

    monkeypatch.setattr("server.memory.app.decision.memory_rows_by_identity_keys", _heads)
    return reads


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch, heads: list[list[tuple[str, ...]]]) -> RecordingCH:
    store = RecordingCH()
    store.on(
        KEYS_BY_RUN,
        [
            {"rid": "r1", "memory_key": "d3", "made": datetime(2026, 9, 11, 12, 3)},
            {"rid": "r2", "memory_key": "d2", "made": datetime(2026, 9, 11, 12, 2)},
            {"rid": "r1", "memory_key": "d1", "made": datetime(2026, 9, 11, 12, 1)},
            # A key whose record is no longer active by the time it is read.
            {"rid": "r2", "memory_key": "gone", "made": datetime(2026, 9, 11, 12, 0)},
        ],
    )
    store.on(
        "AS proposed", [_record("d1", "r1", 1), _record("d2", "r2", 2), _record("d3", "r1", 3)]
    )
    return store.install(monkeypatch, "server.memory.app.decision")


def test_each_run_gets_its_decisions_newest_first(
    ch: RecordingCH, heads: list[list[tuple[str, ...]]]
) -> None:
    found = asyncio.run(decisions_for_runs("o", "n", ["r1", "r2", "r3"], per_run=10))
    assert {rid: [d.memory_key for d in rows] for rid, rows in found.items()} == {
        "r1": ["d3", "d1"],
        "r2": ["d2"],
    }
    assert found["r1"][0].outcome == "o-d3" and found["r1"][0].run_id == "r1"
    # One statement each for the keys and the records, for every run of the namespace.
    (keys,) = ch.statements(KEYS_BY_RUN)
    assert keys.params["rids"] == ["r1", "r2", "r3"] and keys.params["per"] == 10
    assert (keys.params["org"], keys.params["ns"], keys.params["schema"]) == ("o", "n", "decision")
    (records,) = ch.statements("AS proposed")
    assert records.params["keys"] == ["d3", "d2", "d1", "gone"]
    assert heads == [[("o", "n", "a", "-", "-", k) for k in ("d1", "d2", "d3")]]


def test_no_runs_read_nothing(ch: RecordingCH) -> None:
    assert asyncio.run(decisions_for_runs("o", "n", [])) == {}
    assert ch.calls == []


def test_a_runs_decisions_are_dated_and_ordered_by_when_they_were_made(
    monkeypatch: pytest.MonkeyPatch, heads: list[list[tuple[str, ...]]]
) -> None:
    """A decision recorded last but said earlier (a mined meeting decision's valid_at) is
    dated by when it was said and sorts after the decisions made since."""
    said = datetime(2026, 9, 1, 9, 30)
    store = RecordingCH()
    store.on(
        KEYS_BY_RUN,
        [
            {"rid": "r1", "memory_key": "d3", "made": datetime(2026, 9, 11, 12, 3)},
            {"rid": "r1", "memory_key": "d1", "made": datetime(2026, 9, 11, 12, 1)},
        ],
    )
    store.on("AS proposed", [_record("d1", "r1", 1), {**_record("d3", "r1", 3), "valid_at": said}])
    store.install(monkeypatch, "server.memory.app.decision")
    found = asyncio.run(decisions_for_runs("o", "n", ["r1"]))
    assert [(d.memory_key, d.made_at) for d in found["r1"]] == [
        ("d1", datetime(2026, 9, 11, 12, 1).isoformat()),
        ("d3", said.isoformat()),
    ]
