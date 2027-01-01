"""A record read names the class of the text it serves: a conflict its stored class, a
record at a past time the class of the version served, and a row written before records
stored a class reads as copied."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.api.models_records import MemoryRecordConflictsInput
from server.memory.app import past_time, past_time_records
from server.memory.app import records as h

# Each stored class and the class served for it: Loom's own text names none.
_SERVED = [
    ("imported", "imported"),
    ("external", "external"),
    ("", "imported"),
    ("unknown", "imported"),
    ("asserted", ""),
    ("derived", ""),
]


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.sql.append(sql)
        return self.rows


@pytest.mark.asyncio
async def test_each_conflict_names_the_class_its_row_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH(
        [
            {
                "schema_name": "person",
                "memory_key": f"k{i}",
                "field_name": "city",
                "prior_value": '"Oslo"',
                "incoming_value": '"Bergen"',
                "prid": "p",
                "irid": "i",
                "source_class": stored,
            }
            for i, (stored, _) in enumerate(_SERVED)
        ]
    )

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(h, "get_client", lambda: ch)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    out = await h.handle_memory_record_conflicts(MemoryRecordConflictsInput(org="o", namespace="n"))
    assert [r.source_class for r in out.rows] == [served for _, served in _SERVED]
    assert out.rows[0].prior_value == "Oslo" and out.rows[0].incoming_value == "Bergen"
    assert "source_class" in ch.sql[0]


@pytest.mark.parametrize(("stored", "served"), _SERVED)
def test_a_record_at_a_past_time_names_the_class_of_the_version_served(
    stored: str, served: str
) -> None:
    row = {
        "rid": "r1",
        "memory_key": "k",
        "mid": "",
        "record_json": '{"city": "Oslo"}',
        "status": "active",
        "version": 1_700_000_000_000_000_000,
        "next_version": 0,
        "since": "current",
        "source_class": stored,
    }
    item = past_time_records._item(row, {}, "person")
    assert item.source_class == served and item.record == {"city": "Oslo"}
    assert item.schema_name == "person"
