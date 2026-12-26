"""A namespace's erasure and its legal holds: the census lists the table under the step
that owns it, the step runs after the living-documents step, a released hold is scrubbed
to its number and its older versions deleted, an active one is marked and kept, and the
step records the scrubbed rows it wrote."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.erasure.app import saga_steps
from server.erasure.store import census, steps_ledgers
from tests.unit.schema_ddl import column_names

ORG, NS = "acme", "legal"
CUT = datetime(2026, 12, 5, 12, 0)


def test_the_census_names_the_table_under_its_step() -> None:
    assert census.STEP_ONLY_TABLES["legal_holds.release_erased"] == ("loom.legal_holds",)


def test_the_step_runs_after_the_living_documents_step() -> None:
    names = [name for name, _ in saga_steps.NAMESPACE_STEPS]
    at = names.index("legal_holds.release_erased")
    assert names[at - 1] == "living_documents.delete"


class _Client:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.inserted: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append((sql, params))
        return self.rows

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "loom.legal_holds"
        self.inserted.extend(rows)


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    async def delete_scoped(table: str, **kw: Any) -> int:
        seen.append({"table": table, **kw})
        return 0

    monkeypatch.setattr(steps_ledgers, "delete_scoped", delete_scoped)
    return seen


def test_a_released_hold_is_scrubbed_and_its_older_versions_deleted(
    deletes: list[dict[str, Any]],
) -> None:
    released = datetime(2026, 12, 4, 10, 0)
    client = _Client(
        [
            {
                "namespace": NS,
                "hold_no": 2,
                "placed_at": datetime(2026, 12, 1),
                "released_at": released,
                "erased_at": None,
                "version": 40,
            }
        ]
    )
    scrubbed = asyncio.run(
        steps_ledgers.scrub_released_holds_by_namespace(ORG, NS, placed_before=CUT, ch=client)  # type: ignore[arg-type]
    )
    assert scrubbed == client.inserted and len(scrubbed) == 1  # the rows it inserted
    sql, params = client.queries[0]
    assert "FINAL" in sql and "state = 'released'" in sql and params["cut"] == CUT
    (row,) = client.inserted
    assert sorted(row) == sorted(column_names("legal_holds"))  # FINAL serves it whole
    assert row["hold_no"] == 2 and row["state"] == "released" and row["released_at"] == released
    assert row["reason"] == "" and row["targets"] == []
    assert row["placed_by"] == row["updated_by"] == row["released_by"] == ""
    assert row["version"] > 40
    (delete,) = deletes
    assert delete["table"] == "loom.legal_holds"
    assert "version < {v:UInt64}" in delete["scope_where"]
    assert delete["params"]["nos"] == [(NS, 2)] and delete["params"]["v"] == row["version"]


def test_nothing_released_writes_nothing(deletes: list[dict[str, Any]]) -> None:
    client = _Client([])
    scrubbed = asyncio.run(
        steps_ledgers.scrub_released_holds_by_namespace(ORG, NS, placed_before=CUT, ch=client)  # type: ignore[arg-type]
    )
    assert scrubbed == [] and client.inserted == [] and deletes == []


def test_the_step_marks_active_holds_then_scrubs_released_ones_and_records_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step answers the holds it marked and scrubbed, and hands the scrubbed rows the
    scrub inserted, at their ClickHouse version, to the holds' record. Without the record
    call the record keeps a released hold's matter name and targets."""
    from server.erasure.store import mutations
    from server.knowledge.app import legal_holds

    calls: list[tuple[str, Any]] = []
    scrubbed = [
        {"hold_no": no, "reason": "", "targets": [], "placed_by": "", "version": 41}
        for no in (2, 3)
    ]

    async def mark(org: str, namespaces: list[str], *, placed_before: datetime) -> int:
        calls.append(("mark", (namespaces, placed_before)))
        return 1

    async def scrub(org: str, namespace: Any, *, placed_before: datetime) -> list[dict[str, Any]]:
        calls.append(("scrub", placed_before))
        return scrubbed

    async def record(rows: list[dict[str, Any]]) -> None:
        calls.append(("record", rows))

    monkeypatch.setattr(legal_holds, "mark_erased", mark)
    monkeypatch.setattr(legal_holds, "record", record)
    monkeypatch.setattr(steps_ledgers, "scrub_released_holds_by_namespace", scrub)
    with mutations.recorded_scope(CUT):
        assert asyncio.run(saga_steps._step_release_erased(ORG, NS)) == 3
    assert calls == [("mark", ([NS], CUT)), ("scrub", CUT), ("record", scrubbed)]
