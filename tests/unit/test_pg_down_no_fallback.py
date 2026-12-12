"""Under the Postgres authority, with Postgres refusing every connection, an op whose
rows Postgres holds answers 503 POSTGRES_UNAVAILABLE and writes nothing to ClickHouse:
it never falls back to a ClickHouse-only path.

The ops are the ones the statement-shape test drives, and the reads and writes beside
them that Postgres heads back. ClickHouse answers a live shared copy and a matching
chunk, so a demotion and a document search reach the step that asks Postgres, and no
other row. The only ClickHouse write allowed is a lease in `loom._migration_lock`, taken
before the commit and released after it (store-fit 2's key lease, until N+1).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core import ch, pg
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, Statement

_IDENT = {"org": "o", "namespace": "n", "agent": "a"}
_KEY = {**_IDENT, "memory_key": "k"}
_TEXT = {**_KEY, "memory_type": "semantic", "value": "a stored text"}
_DOC = {"org": "o", "namespace": "n", "source_uri": "doc://shapes/0"}
_ID = str(uuid.UUID(int=7))
_SPAN = {"valid_from": "2020-01-05T00:00:00Z", "valid_to": "2020-01-15T00:00:00Z"}

BODIES: dict[str, tuple[str, dict[str, Any]]] = {
    "memory.set": ("memory.set", _TEXT),
    "memory.set.if_match": ("memory.set", {**_TEXT, "if_match_sha256": "0" * 64}),
    "memory.set.proposed": (
        "memory.set",
        {
            **_TEXT,
            "proposed": True,
            "citations": [{"ref": {"key": _DOC["source_uri"]}, "quote": "a document"}],
        },
    ),
    "memory.pin": ("memory.pin", _TEXT),
    "memory.unpin": ("memory.unpin", _KEY),
    "memory.update": ("memory.update", {**_KEY, "value": "another text"}),
    "memory.update_by_id": ("memory.update_by_id", {**_IDENT, "memory_id": _ID, "value": "v"}),
    "memory.amend": ("memory.amend", {**_KEY, "value": "v", **_SPAN}),
    "memory.delete": ("memory.delete", _KEY),
    "memory.delete_version": ("memory.delete_version", {**_KEY, "version": "1"}),
    "memory.restore": ("memory.restore", _KEY),
    "memory.move": ("memory.move", {**_IDENT, "from_key": "k", "to_key": "k2"}),
    "memory.bulk_set": (
        "memory.bulk_set",
        {**_IDENT, "entries": [{"memory_key": "k", "memory_type": "semantic", "value": "v"}]},
    ),
    "memory.promote": ("memory.promote", _KEY),
    "memory.demote": ("memory.demote", _KEY),
    "memory.redact": ("memory.redact", {"org": "o", "memory_id": _ID, "version": "1"}),
    "memory.get": ("memory.get", _KEY),
    "memory.get_by_id": ("memory.get_by_id", {"org": "o", "memory_id": _ID}),
    "memory.bulk_get": ("memory.bulk_get", {**_IDENT, "memory_keys": ["k"]}),
    "memory.history": ("memory.history", _KEY),
    "memory.list": ("memory.list", _IDENT),
    "memory.search": ("memory.search", {**_IDENT, "query": "stored text"}),
    "erasure.request.user_id": (
        "erasure.request",
        {"org": "o", "scope_type": "user_id", "scope_value": "u", "requester": "ops@example.com"},
    ),
    "knowledge.add": ("knowledge.add", {**_DOC, "content": "a document"}),
    "knowledge.get": ("knowledge.get", _DOC),
    "knowledge.delete": ("knowledge.delete", _DOC),
    "knowledge.restore": ("knowledge.restore", _DOC),
    "knowledge.search": ("knowledge.search", {"org": "o", "namespace": "n", "query": "document"}),
}

_SHARED = {
    "value": "a stored text",
    "memory_type": "semantic",
    "confidence": 1.0,
    "promoted_from": [],
    "promotion_event": "manual",
    "promoted_from_candidate_id": None,
    "promoted_by": "a",
    "rationale": "",
    "promoted_at": datetime(2026, 1, 1),
    "reversible_until": None,
    "tombstoned_at": None,
    "version": 1,
}
_CHUNK = {
    "namespace": "n",
    "source_uri": "doc://shapes/0",
    "chunk_idx": 0,
    "doc_version": 1,
    "content": "a document",
    "context": "",
    "tags": [],
    "chunk_metadata": "",
    "ingested_at": None,
    "agent": "-",
    "session_id": "-",
    "source_class": "",
    "distance": 0.1,
}


@pytest.fixture
def down(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A Postgres-authority server whose Postgres refuses every connection, over a
    ClickHouse that answers a live shared copy, a chunk and no other row, and records
    each call."""
    import asyncpg

    from server.transport import http as http_mod

    attempts: list[str] = []

    async def refused(*_a: Any, **_k: Any) -> Any:
        attempts.append("connect")
        raise ConnectionRefusedError(111, "Connection refused")

    async def admit(*_a: Any, **_k: Any) -> None:
        return None

    recording = (
        RecordingCH(strict=False)
        .on("FROM loom.shared FINAL", [_SHARED])
        .on(re.compile(r"AS distance\s+FROM loom\.chunks\b"), [_CHUNK])
    )
    monkeypatch.setattr(ch, "_ch", recording)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_dsn", "postgres://loom@db.invalid:5432/loom")
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(asyncpg, "create_pool", refused)
    monkeypatch.setattr(asyncpg, "connect", refused)
    monkeypatch.setattr(pg, "_pools", {})
    # The admission gates read their own registries; the op's storage path is the subject.
    monkeypatch.setattr("server.transport.gates.admitted", admit)
    monkeypatch.setattr("server.knowledge.app.session_admission.require", admit)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield {"client": client, "ch": recording, "attempts": attempts}


def _writes(calls: list[Statement]) -> list[str]:
    """The ClickHouse writes among `calls`, a lease in `loom._migration_lock` aside."""
    out = []
    for s in calls:
        if s.kind == "insert":
            target = str(s.table)
        elif s.kind == "execute" and not s.sql.lstrip().upper().startswith(("SELECT", "WITH")):
            target = " ".join(s.sql.split())[:80]
        else:
            continue
        if "_migration_lock" not in target:
            out.append(target)
    return out


@pytest.mark.parametrize("case", list(BODIES))
def test_an_op_postgres_backs_answers_503_and_writes_no_clickhouse_row(
    down: dict[str, Any], case: str
) -> None:
    # Fails when the op answers from ClickHouse alone, or writes a ClickHouse row, while
    # Postgres is unreachable.
    op, body = BODIES[case]
    r = down["client"].post(f"/v1/{op}", json=body)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "POSTGRES_UNAVAILABLE", r.text
    assert down["attempts"], f"{case} answered 503 without trying Postgres"
    assert _writes(down["ch"].calls) == []
