"""Completed-answer markers in `loom.idempotency` under the ClickHouse authority: a marker
is read with sequential consistency as a decision statement, written acknowledged, and
read as absent when it expired or holds no object."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import ch, idempotency
from server.core.datetimes import naive_utc_now

OWNER = idempotency.Scope(key="k" * 64, org="acme", subject="alice")


class _Client:
    """One stored row (or none), the settings each read would send, and each insert."""

    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.row = row
        self.reads: list[dict[str, Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []
        self.fail = False

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        assert "FROM loom.idempotency FINAL WHERE idempotency_key = {k:String}" in sql
        assert params == {"k": OWNER.key}
        self.reads.append(ch.statement_settings(sql, None))
        return self.row

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        if self.fail:
            raise ConnectionError("the insert was refused")
        self.inserts.append((table, rows, settings))


def _row(body: str, *, expires_at: datetime | None = None) -> dict[str, Any]:
    return {
        "body_hash": "",
        "status_code": 409,
        "response_body": body,
        "response_headers": "{}",
        "expires_at": expires_at or naive_utc_now() + timedelta(hours=1),
        "row_namespace": "",
        "handler_checks": {},
        "served_namespaces": [],
        "served_items": [],
    }


def _installed(monkeypatch: pytest.MonkeyPatch, client: _Client) -> _Client:
    monkeypatch.setattr(idempotency, "get_client", lambda: client)
    return client


@pytest.mark.parametrize(
    ("row", "read"),
    [
        (None, None),
        (_row('{"run_id": "r", "state": "completed"}'), {"run_id": "r", "state": "completed"}),
        (_row('{"run_id": "r"}', expires_at=datetime(2020, 1, 1)), None),
        (_row('["not", "an", "object"]'), None),
        (_row(""), None),
    ],
)
def test_a_marker_reads_as_its_object_or_none(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, read: dict[str, Any] | None
) -> None:
    client = _installed(monkeypatch, _Client(row))
    assert asyncio.run(idempotency.read_marker(OWNER)) == read
    # Sequential, so another replica's marker of a moment ago is seen, and a decision
    # read, so the condition cache cannot answer it.
    (sent,) = client.reads
    assert sent["select_sequential_consistency"] == 1
    assert sent["use_query_condition_cache"] == 0


def test_a_marker_is_written_acknowledged_with_its_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _installed(monkeypatch, _Client())
    body = {"run_id": "assistant-" + "0" * 32, "state": "completed"}
    before = naive_utc_now()
    asyncio.run(
        idempotency.record_marker(
            OWNER, body, operation="assistant.ask", status_code=409, ttl_s=600
        )
    )
    ((table, (row,), settings),) = client.inserts
    assert table == "loom.idempotency"
    assert settings == {"async_insert": 0, "wait_for_async_insert": 1}
    assert {k: row[k] for k in ("idempotency_key", "org", "subject", "operation")} == {
        "idempotency_key": OWNER.key,
        "org": "acme",
        "subject": "alice",
        "operation": "assistant.ask",
    }
    assert (row["body_hash"], row["status_code"], json.loads(row["response_body"])) == (
        "",
        409,
        body,
    )
    assert row["expires_at"] - row["created_at"] == timedelta(seconds=600)
    assert row["created_at"] >= before


def test_a_marker_lives_no_longer_than_an_idempotency_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _installed(monkeypatch, _Client())
    asyncio.run(
        idempotency.record_marker(
            OWNER, {"state": "completed"}, operation="assistant.ask", status_code=409, ttl_s=10**7
        )
    )
    ((_, (row,), _),) = client.inserts
    assert row["expires_at"] - row["created_at"] == idempotency.TTL


def test_a_marker_that_is_not_written_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _installed(monkeypatch, _Client())
    client.fail = True
    with pytest.raises(ConnectionError):
        asyncio.run(
            idempotency.record_marker(
                OWNER, {"state": "completed"}, operation="assistant.ask", status_code=409, ttl_s=60
            )
        )


def test_a_marker_read_that_fails_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Down(_Client):
        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            raise ConnectionError("the read was refused")

    _installed(monkeypatch, _Down())
    with pytest.raises(ConnectionError):
        asyncio.run(idempotency.read_marker(OWNER))
