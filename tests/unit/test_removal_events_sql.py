"""The removal-events statement on clickhouse-local over `loom.audit_log`: each address's
newest delete or move that counts for its tombstone, a move counted only by its own row,
written where the documents went, which names where they went."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.store import deletions
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _row(ts: str, event_type: str, namespace: str, subject: dict[str, Any], actor: str) -> str:
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject) VALUES "
        f"('{ts}', '{event_type}', 'acme', '{namespace}', '{actor}', '{json.dumps(subject)}')"
    )


_ROWS = [
    ddl("audit_log"),
    _row("2030-01-01 00:00:00", "knowledge.delete", "team", {"source_uri": "d.md"}, "human:ana"),
    # The move's own row, where the documents went: only the one that moved.
    _row(
        "2030-01-01 00:01:00",
        "knowledge.move",
        "col-q3",
        {"from_namespace": "team", "source_uris": ["m.md"]},
        "human:bo",
    ),
    # The transport's row in the source: every document the call asked for.
    _row(
        "2030-01-01 00:01:01",
        "knowledge.move",
        "team",
        {"namespace": "team", "to_namespace": "col-q3", "source_uris": ["m.md", "d.md"]},
        "human:bo",
    ),
    # A move into the namespace.
    _row(
        "2030-01-01 00:02:00",
        "knowledge.move",
        "team",
        {"from_namespace": "other", "source_uris": ["in.md"]},
        "human:bo",
    ),
    # A delete call from a list read before the move, half a minute after it: it found
    # the document gone.
    _row("2030-01-01 00:01:30", "knowledge.delete", "team", {"source_uri": "m.md"}, "human:cy"),
    # A bulk delete's row, written once its call ended, 90 s after its tombstones.
    _row(
        "2030-01-01 00:10:30",
        "knowledge.bulk_delete",
        "team",
        {"source_uris": ["b.md"]},
        "human:ana",
    ),
    # A move, moved back 20 s later (its own row is in the other namespace), then deleted.
    _row(
        "2030-01-01 00:20:00",
        "knowledge.move",
        "col-q3",
        {"from_namespace": "team", "source_uris": ["r.md"]},
        "human:bo",
    ),
    _row("2030-01-01 00:20:41", "knowledge.delete", "team", {"source_uri": "r.md"}, "human:ana"),
]
_T = datetime(2030, 1, 1, tzinfo=UTC)
_MOVED = ("knowledge.move", "human:bo", "col-q3")


def _events(deleted_at: dict[str, datetime]) -> dict[str, tuple[str, str, str]]:
    rows = asyncio.run(deletions.removal_events("acme", "team", deleted_at, ch=LocalCH(*_ROWS)))
    return {r["source_uri"]: (r["event_type"], r["actor"], r["moved_to"]) for r in rows}


def test_a_move_counts_only_by_its_own_row_and_names_where_it_went() -> None:
    """Fails when the transport's row in the source counts as a move: it names every
    document the call asked for, so a document a person deleted reads as moved, and
    `knowledge.restore` refuses it."""
    minute = timedelta(minutes=1)
    assert _events({"d.md": _T, "in.md": _T + 2 * minute, "m.md": _T + minute}) == {
        "d.md": ("knowledge.delete", "human:ana", ""),
        "m.md": _MOVED,
    }


def test_a_move_outranks_a_later_delete_call() -> None:
    """Fails when a delete call that found the document already gone, here half a minute
    after the move, counts over the move: `knowledge.restore` then brings the document back
    beside the moved copy. A move's own row, written once all its documents moved, counts
    however long after the tombstone it lands."""
    assert _events({"m.md": _T + timedelta(minutes=1)}) == {"m.md": _MOVED}
    assert _events({"m.md": _T - timedelta(minutes=3)}) == {"m.md": _MOVED}


def test_a_bulk_delete_that_ran_long_keeps_its_row() -> None:
    """Fails when a delete row counts only within a minute after the tombstone: a bulk
    delete stamps its tombstones when it starts, and its row lands when the call ends."""
    assert _events({"b.md": _T + timedelta(minutes=9)}) == {
        "b.md": ("knowledge.bulk_delete", "human:ana", "")
    }


def test_a_row_from_before_the_tombstone_is_not_read() -> None:
    """Fails when a move undone before a later delete names that delete: a move's row
    counts only from its own tombstone, a delete's from a minute before it."""
    assert _events({"r.md": _T + timedelta(minutes=20, seconds=40)}) == {
        "r.md": ("knowledge.delete", "human:ana", "")
    }
    # An earlier deletion a restore undid.
    assert _events({"d.md": _T + timedelta(seconds=90)}) == {}
