"""A report reference is readable when what it points at exists for the caller: a run of
the namespace, the reflection memory at that key under the report's identity tuple, and a
gap of the latest build, for an admin only and while `knowledge.gaps.list` shows it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.app import gaps as gaps_app
from server.knowledge.app import report_refs
from server.settings import settings

ROW = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "bob", "session_id": "s1"}


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """What exists: runs, reflection keys and gaps; returns each lookup made."""
    asked: list[tuple[str, ...]] = []

    async def run_exists(org: str, namespace: str, run_id: str) -> bool:
        asked.append(("run", org, namespace, run_id))
        return run_id == "r1"

    async def readable_version(input: Any) -> tuple[int, str] | None:
        asked.append(("memory", input.user_id, input.session_id, input.memory_key))
        return (1, "a" * 64) if input.memory_key == "reflection:r1" else None

    async def gap_for_draft(org: str, namespace: str, gap_id: str) -> dict[str, Any] | None:
        asked.append(("gap", gap_id))
        return {"head": "x"} if gap_id == "g1" else None

    monkeypatch.setattr("server.tasks.app.run.run_exists", run_exists)
    monkeypatch.setattr("server.memory.app.handlers.readable_version", readable_version)
    monkeypatch.setattr(report_refs.gaps_store, "gap_for_draft", gap_for_draft)
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(gaps_app, "every_replica_erases_gaps", lambda: True)
    monkeypatch.setattr(gaps_app, "current_capture_level", lambda: "query")
    return asked


def test_each_kind_is_read_as_its_own_op_reads_it(held: list[tuple[str, ...]]) -> None:
    refs = ["run:r1", "run:r2", "reflection:r1", "reflection:r2", "gap:g1", "gap:g2", "x:1"]
    got = asyncio.run(report_refs.readable(ROW, refs, admin=True))
    assert got == ["run:r1", "reflection:r1", "gap:g1"]
    assert ("run", "o", "ns", "r1") in held
    # The reflection is read under the report's identity tuple, at the reference as its key.
    assert ("memory", "bob", "s1", "reflection:r1") in held


def test_a_gap_is_read_only_by_an_admin(held: list[tuple[str, ...]]) -> None:
    assert asyncio.run(report_refs.readable(ROW, ["gap:g1", "run:r1"], admin=False)) == ["run:r1"]
    # Not even looked up for a caller who may not read it.
    assert not [a for a in held if a[0] == "gap"]


@pytest.mark.parametrize(
    "switch",
    [
        ("settings", "knowledge_gaps_enabled", False),
        ("gaps", "current_capture_level", lambda: "off"),
        ("gaps", "every_replica_erases_gaps", lambda: False),
    ],
    ids=["gaps off", "capture off", "older replica"],
)
def test_a_stored_gap_is_not_read_while_the_gap_list_shows_none(
    held: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, switch: tuple[str, str, Any]
) -> None:
    # The build that holds g1 is still stored: it expires by its TTL, never shown meanwhile.
    owner, name, value = switch
    monkeypatch.setattr(settings if owner == "settings" else gaps_app, name, value)
    assert asyncio.run(report_refs.readable(ROW, ["gap:g1", "run:r1"], admin=True)) == ["run:r1"]
    assert not [a for a in held if a[0] == "gap"]
