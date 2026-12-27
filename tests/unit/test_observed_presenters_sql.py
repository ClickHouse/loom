"""The presenter table's statements (server/knowledge/store/presenters.py): one builder
for every column, a person's own rows read FINAL on the sort key, and the count of a
source's presenters that a present checks against the cap.

A defect these fail on: a row written without the identity tuple, its spaces unsorted or
repeated, a read that takes an older version or another person's row, a count that
counts stopped rows or the caller's own, and a write that returns before it commits.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from server.knowledge.domain.observed import PresenterState
from server.knowledge.store import presenters as store

ORG = "acme"
SID = "5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e"


class _Client:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, Any, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append(("query_all", sql, params))
        return self.rows

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.calls.append(("query_one", sql, params))
        return {"n": 7}

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.calls.append(("insert", table, (rows, kw)))


def _row() -> store.PresenterRow:
    return store.presenter_row(
        ORG,
        "support",
        SID,
        "reader@example.com",
        connection_id="conn-1",
        consented_at=datetime(2026, 12, 20, tzinfo=UTC),
        notice_version=1,
        version=9,
        opt_in_spaces=["space-b", "space-a", "space-b"],
    )


def test_a_present_s_row_carries_every_column_and_the_identity_tuple() -> None:
    client = _Client()
    asyncio.run(store.write([_row()], ch=client))  # type: ignore[arg-type]
    [(kind, table, (rows, kw))] = client.calls
    assert (kind, table) == ("insert", "loom.knowledge_source_presenters")
    [row] = rows
    assert row["opt_in_spaces"] == ["space-a", "space-b"]
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "reader@example.com", "-")
    assert row["state"] == "presenting" and row["first_listing_state"] == "in_progress"
    assert row["last_complete_listing_at"] == store.NEVER and row["listing_failed_at"] is None
    assert kw["settings"], "a present is read back at once: the insert waits for its commit"


def test_no_row_writes_nothing() -> None:
    client = _Client()
    asyncio.run(store.write([], ch=client))  # type: ignore[arg-type]
    assert client.calls == []


def test_a_person_s_own_rows_are_read_final_by_source_and_person() -> None:
    stored = {
        "namespace": "support",
        "source_id": SID,
        "person": "reader@example.com",
        "connection_id": "conn-1",
        "consented_at": datetime(2026, 12, 20, tzinfo=UTC),
        "notice_version": 1,
        "state": "waiting",
        "version": 9,
        "single_presenter_opt_in": 0,
        "opt_in_spaces": [],
        "first_listing_state": "complete",
        "complete_pass": "p1",
        "last_complete_listing_at": datetime(2026, 12, 20, 8, tzinfo=UTC),
        "listing_failed_at": None,
    }
    client = _Client([stored])
    found = asyncio.run(store.own_rows(ORG, [SID], ["reader@example.com"], ch=client))  # type: ignore[arg-type]
    assert found[SID].state == "waiting" and found[SID].complete_pass == "p1"
    [(_, sql, params)] = client.calls
    assert f"FROM {store.TABLE} FINAL" in sql and "LIMIT 1 BY source_id" in sql
    assert params == {"org": ORG, "ids": [SID], "persons": ["reader@example.com"]}
    assert asyncio.run(store.own_rows(ORG, [], ["x"], ch=client)) == {}  # type: ignore[arg-type]


def test_the_count_takes_only_others_presenting_or_waiting() -> None:
    client = _Client()
    n = asyncio.run(store.joined_count(ORG, SID, besides="reader@example.com", ch=client))  # type: ignore[arg-type]
    assert n == 7
    [(_, sql, params)] = client.calls
    assert "FINAL" in sql and "person != {besides:String}" in sql
    assert params["joined"] == [PresenterState.PRESENTING, PresenterState.WAITING]
    assert PresenterState.STOPPED not in params["joined"]
