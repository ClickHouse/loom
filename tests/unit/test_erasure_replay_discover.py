"""An erasure the governance journal holds, run again after a restore
(`server/erasure/app/replay.py`): its entry from the request record and the receipt, and a
speaker erasure that finds its decisions again (`discover`) where the restore took back
what its saga recorded. CH-free."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.app import replay, speaker_saga

REQUESTED = datetime(2026, 3, 1, 10, 1, 0, 250_000, tzinfo=UTC)
COMPLETED = datetime(2026, 3, 1, 10, 4, 0, 500_000, tzinfo=UTC)
SPEAKER = json.dumps(
    {"v": "speaker:v1", "namespaces": ["team"], "identifiers": {"emails": ["a" * 64]}}
)


def _request(scope_type: str = "user_id", scope_value: str = "ada", **asked: str) -> dict[str, Any]:
    """An `erasure.request` record opened: its columns, its body under `body`, with the
    requester and urgency `asked` names (none, as an earlier build wrote it)."""
    return {
        "record_id": "r-1",
        "committed_at": "2026-03-01T10:01:00.250000Z",
        "org": "acme",
        "namespace": "",
        "kind": "erasure.request",
        "body": {
            "erasure_id": "e-1",
            "scope_type": scope_type,
            "scope_value": scope_value,
            **asked,
        },
    }


def _receipt() -> dict[str, Any]:
    return {
        "org": "acme",
        "kind": "erasure.receipt",
        "body": {
            "erasure_id": "e-1",
            "scope_type": "user_id",
            "requester": "dpo@example.com",
            "urgency": "urgent",
            "requested_at": "2026-03-01T10:01:00.250Z",
            "completed_at": "2026-03-01T10:04:00.500Z",
            "steps_completed": ["vectors.delete", "memory.delete"],
            "residue": 0,
            "mirror_marked": True,
        },
    }


def test_a_receipt_gives_the_entry_its_requester_times_steps_and_mark() -> None:
    entry = replay.entry_from_journal(_request(), _receipt())
    assert entry == {
        "id": "e-1",
        "org": "acme",
        "scope_type": "user_id",
        "scope_value": "ada",
        "requester": "dpo@example.com",
        "urgency": "urgent",
        "requested_at": REQUESTED,
        "completed_at": COMPLETED,
        "steps_completed": ["memory.delete", "vectors.delete"],
        "mirror_marked": True,
    }
    # As the replay's ledger row takes it.
    input, row = replay._request(entry)
    assert (input.requester, input.urgency) == ("dpo@example.com", "urgent")
    assert row["requested_at"] == REQUESTED.replace(tzinfo=None)


# Fails when an erasure the recovery worker resumes from the journal names the reconcile
# as its requester, or resumes an urgent erasure as a normal one.
def test_with_no_receipt_the_entry_has_no_completion_and_the_records_requester() -> None:
    """The saga writes its request record as it starts: its commit stands for the request
    time, nothing says the erasure completed, and the record names who asked and how
    urgently."""
    asked = {"requester": "dpo@example.com", "urgency": "urgent"}
    entry = replay.entry_from_journal(_request(**asked), None)
    assert entry["completed_at"] is None
    assert entry["requested_at"] == REQUESTED
    assert entry["steps_completed"] == [] and entry["mirror_marked"] is False
    input, _row = replay._request(entry)
    assert (input.requester, input.urgency) == ("dpo@example.com", "urgent")
    # An earlier build's record names neither: the reconcile's actor and the default.
    input, _row = replay._request(replay.entry_from_journal(_request(), None))
    assert (input.requester, input.urgency) == (replay.REPLAY_ACTOR, "normal")


def test_a_speaker_saga_that_discovers_runs_its_steps_as_a_first_run() -> None:
    """`replay_steps` starts its run as a replay, which purges only the recorded keys,
    unless it discovers them again."""
    started: list[bool] = []

    class Claim:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *a: Any) -> None:
            return None

    async def start_run(*a: Any, **kw: Any) -> Any:
        started.append(kw["replay"])

        class Run:
            detail: dict[str, Any] = {}
            save: Any = None
            shards_held = 0

        return Run()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(speaker_saga, "saga_claim", lambda org, eid: Claim())
        mp.setattr(speaker_saga, "start_run", start_run)
        asyncio.run(speaker_saga.replay_steps("acme", "e-1", SPEAKER, {}, []))  # type: ignore[arg-type]
        asyncio.run(speaker_saga.replay_steps("acme", "e-1", SPEAKER, {}, [], discover=True))  # type: ignore[arg-type]
    assert started == [True, False]


def test_a_replay_hands_discover_to_a_speaker_sagas_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a ClickHouse restore, every step but those the restored row names as done
    runs, and `discover` reaches the speaker saga; another scope ignores it."""
    handed: list[tuple[str, bool]] = []
    written: list[str] = []

    async def replay_steps(
        org: str, erasure_id: str, scope: str, row: Any, steps: Any, *, discover: bool = False
    ) -> None:
        handed.append(("speaker", discover))

    async def nothing(*a: Any, **kw: Any) -> None:
        return None

    async def checkpoint(**kw: Any) -> None:
        written.append(kw["status"])

    monkeypatch.setattr(speaker_saga, "replay_steps", replay_steps)
    monkeypatch.setattr(replay, "_retain_mark", nothing)
    # The wait until every replica finishes is checked in test_erasure_mutation_wait.py.
    monkeypatch.setattr(replay, "every_replica_done", nothing)
    monkeypatch.setattr(replay.erasure_ledger, "trusted_row", nothing)
    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(replay.audit, "emit", nothing)
    entry = replay.entry_from_journal(_request("speaker", SPEAKER), _receipt())
    point = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    assert asyncio.run(replay.replay(entry, "clickhouse", point, discover=True)) == "completed"
    assert asyncio.run(replay.replay(entry, "clickhouse", point)) == "completed"
    assert handed == [("speaker", True), ("speaker", False)]
    assert written == ["failed", "completed"] * 2
