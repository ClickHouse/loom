"""memory.bulk_set returns memory.set's value and type advisories on each entry,
and the wire op chunks a long searchable value so a passage past the excerpt
can be found."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.memory.api.models_bulk import MemoryBulkSetInput, MemoryBulkSetOutput, _BulkSetEntry
from server.memory.api.models_crud import MemorySetOutput
from server.memory.app import bulk_labels, bulk_set
from server.memory.app.bulk_labels import Labelled, handle_memory_bulk_set_op
from server.memory.app.set_chunks import plan_set_chunks
from server.memory.domain.excerpt import EXCERPT_LIMIT, build_excerpt
from server.memory.domain.labels import LabelSet
from server.memory.domain.memory_types import NOT_SEARCHABLE_ADVISORIES
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs

_HEAD = "The nightly export retried its upload and the queue drained. "
_TAIL = "The export bucket is named saffron-ledger."
_LONG = _HEAD * 40 + _TAIL  # past the 1,200-character excerpt, inside the chunk cap
_HUGE = "Deploys happen on Thursday after the on-call handover. " * 750


@pytest.fixture(autouse=True)
def _no_delete_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    no_delete_in_flight(monkeypatch)


def _batch(*entries: _BulkSetEntry) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        entries=list(entries),
    )


def _wire(monkeypatch: pytest.MonkeyPatch) -> StubCH:
    ch = StubCH()
    wire_stubs(monkeypatch, ch, BatchEmbedder(), [])
    return ch


@pytest.mark.asyncio
async def test_each_entry_carries_the_lines_memory_set_would(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Episodic and profile say not_searchable, a plain fact says nothing, and a
    base64 or oversized value says so, a dry run included. The rows are stored."""
    import base64

    blob = base64.b64encode(b'{"severity":"page","symbol":"cpu_steal_high"}' * 4).decode()
    ch = _wire(monkeypatch)
    entries = [
        _BulkSetEntry(memory_key="turn", value="USER: I rented 101 chairs", memory_type="episodic"),
        _BulkSetEntry(memory_key="who", value="On call this week: Ada.", memory_type="profile"),
        _BulkSetEntry(memory_key="plain", value="Deploys happen on Thursday."),
        _BulkSetEntry(memory_key="blob", value=blob),
        _BulkSetEntry(memory_key="huge", value=_HUGE),
        _BulkSetEntry(memory_key="steps", value="not a procedure", memory_type="procedural"),
    ]
    out = await bulk_set.handle_memory_bulk_set(_batch(*entries))
    dry = await bulk_set.handle_memory_bulk_set(_batch(*entries), dry_run=True)
    by_key = {r.memory_key: r for r in out.written}
    assert by_key["turn"].advisories == [NOT_SEARCHABLE_ADVISORIES["episodic"]]
    assert by_key["who"].advisories == [NOT_SEARCHABLE_ADVISORIES["profile"]]
    assert by_key["plain"].advisories == []
    assert by_key["blob"].advisories and "base64" in by_key["blob"].advisories[0]
    assert by_key["huge"].advisories and "knowledge.add" in by_key["huge"].advisories[0]
    assert by_key["steps"].advisories == []
    assert [r.advisories for r in dry.written] == [r.advisories for r in out.written]
    assert {r["memory_key"] for r in ch.rows_for("loom.memory")} == {
        "turn",
        "who",
        "plain",
        "blob",
        "huge",
        "steps",
    }
    assert "not_searchable" not in json.dumps(by_key["plain"].model_dump())


@pytest.mark.asyncio
async def test_a_refused_entry_still_says_why_search_misses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = StubCH(
        lookup_rows=[
            {
                "memory_key": "turn",
                "memory_id": "11111111-1111-1111-1111-111111111111",
                "content_sha256": "0" * 64,
                "pinned": 1,
                "created_at": datetime(2025, 1, 2, 3, 4, 5),
            }
        ]
    )
    wire_stubs(monkeypatch, ch, BatchEmbedder(), [])
    out = await bulk_set.handle_memory_bulk_set(
        _batch(
            _BulkSetEntry(
                memory_key="turn", value="USER: I rented 101 chairs", memory_type="episodic"
            )
        )
    )
    (row,) = out.written
    assert row.version == 0 and row.advisories == [NOT_SEARCHABLE_ADVISORIES["episodic"]]
    assert ch.rows_for("loom.memory") == []


@pytest.mark.asyncio
async def test_branch_unknown_follows_the_type_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch)
    out = await bulk_set.handle_memory_bulk_set(
        _batch(
            _BulkSetEntry(
                memory_key="turn",
                value="USER: I rented 101 chairs",
                memory_type="episodic",
                only_for="branch",
            )
        )
    )
    (row,) = out.written
    assert row.version > 0
    assert row.advisories[0] == NOT_SEARCHABLE_ADVISORIES["episodic"]
    assert row.advisories[1].startswith("branch_unknown:")


@pytest.mark.asyncio
async def test_a_long_searchable_value_is_chunked_past_the_excerpt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tail sits past the excerpt and inside a chunk. The wire option asks for
    those chunks; the batch default, and an episodic value, do not."""
    assert len(_LONG) > EXCERPT_LIMIT
    assert _TAIL not in build_excerpt(json.dumps(_LONG), memory_key="notes")
    chunks, clipped = plan_set_chunks(_LONG, "semantic", "notes")
    assert clipped == 0 and any(_TAIL in text for text, _, _ in chunks)
    assert plan_set_chunks(_LONG, "episodic", "notes") == ([], 0)

    asked: list[Any] = []

    async def _write(inp: Any, **_: Any) -> int:
        asked.append(inp)
        return 2

    monkeypatch.setattr("server.memory.app.set_chunks.write_set_chunks_fail_open", _write)
    ch = _wire(monkeypatch)
    batch = _batch(
        _BulkSetEntry(memory_key="notes", value=_LONG),
        _BulkSetEntry(memory_key="turn", value=_LONG, memory_type="episodic"),
        _BulkSetEntry(memory_key="short", value="Deploys happen on Thursday."),
    )
    plain = await bulk_set.handle_memory_bulk_set(batch)
    assert asked == []
    assert plain.written[0].advisories == []
    assert plain.written[1].advisories == [NOT_SEARCHABLE_ADVISORIES["episodic"]]

    chunked = await bulk_set.handle_memory_bulk_set(batch, chunk_long_values=True)
    assert [w.memory_key for w in asked] == ["notes"]
    assert asked[0].value == _LONG
    assert chunked.written[0]._set_chunks.chunked
    stored = {r["memory_key"]: r for r in ch.rows_for("loom.memory")}
    assert _TAIL in json.loads(stored["notes"]["value"])


@pytest.mark.asyncio
async def test_the_wire_op_chunks_long_values(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def _labelled(inp: MemoryBulkSetInput, **kwargs: Any) -> Labelled:
        seen["op"] = kwargs.get("op")
        seen["chunk_long_values"] = kwargs.get("chunk_long_values")
        return Labelled(MemoryBulkSetOutput(written=[]), [], None)

    monkeypatch.setattr(bulk_labels, "write_labelled", _labelled)
    await handle_memory_bulk_set_op(_batch(_BulkSetEntry(memory_key="k", value="v")))
    assert seen == {"op": "memory.bulk_set", "chunk_long_values": True}


def test_an_entry_written_alone_keeps_the_set_advisories() -> None:
    entry = _BulkSetEntry(memory_key="turn", value="a turn", memory_type="episodic")
    label = LabelSet(entries=(), reach_removed=(), writer_rule="", writer_kind="")
    out = MemoryBulkSetOutput(written=[])
    lines = [NOT_SEARCHABLE_ADVISORIES["episodic"]]
    done = MemorySetOutput(version=7, conflict_verdict="clear", advisories=lines)
    result = bulk_labels._answer_alone(entry, label, done, out, skipped=())
    assert result.advisories == lines

    refused = MemorySetOutput(version=0, conflict_verdict="rejected", advisories=lines)
    refused._refusal = {"code": "PINNED_CONFLICT", "message": "pinned", "memory_key": "turn"}
    kept = bulk_labels._answer_alone(entry, label, refused, out, skipped=())
    assert kept.version == 0 and kept.advisories == lines
