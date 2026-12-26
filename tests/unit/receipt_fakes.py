"""Shared fakes of the read receipt tests: the inserts an answer's receipts reach, a run
of a receipted handler, a receipt as a tuple, and the served things the content ops'
cases answer with (a unit of code, a live leg)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances
from server.memory.app import after_write, read_batch
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import Noted, Notes, add_note
from server.memory.store import read_receipts as store
from server.settings import settings

SHA = "a" * 64
OTHER_SHA = "b" * 64
INPUT = SimpleNamespace(org="o", namespace="n", agent="codex")


def captured_inserts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[dict[str, Any]]]]:
    """Receipts on and every live replica able to erase them: the rows of each insert. A
    test module's `written` fixture yields from this."""
    batches: list[list[dict[str, Any]]] = []

    async def _insert(rows: list[dict[str, Any]], **_kw: Any) -> None:
        batches.append(rows)

    monkeypatch.setattr(rr.RECEIPTS, "insert", _insert)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    monkeypatch.setattr(read_batch, "_SEND_INTERVAL_S", 0)  # the sender sends at its next turn
    rr._reset_for_tests()
    read_batch._reset_for_tests()
    yield batches
    rr._reset_for_tests()
    read_batch._reset_for_tests()


def run(handler: Any, input: Any = INPUT) -> Any:
    """`handler`'s answer to `input`, once the writes it queued are sent."""

    async def _go() -> Any:
        out = await handler(input)
        await after_write.drain()
        return out

    return asyncio.run(_go())


def notes(*noted: tuple[str, str, str, Noted]) -> Notes:
    """The notes of `noted` (kind, namespace, key, revision), as a read makes them."""
    held: Notes = {}
    for kind, namespace, key, revision in noted:
        add_note(held, kind, namespace, key, revision)
    return held


def receipt(
    kind: str,
    namespace: str,
    key: str,
    version: int,
    sha256: str = "",
    doc_version: int = 0,
    chunk_idx: int = -1,
) -> tuple[Any, ...]:
    return (kind, namespace, key, version, sha256, doc_version, chunk_idx)


def receipts_of(written: list[list[dict[str, Any]]]) -> list[tuple[Any, ...]]:
    """Each written row as `receipt` spells it."""
    return [
        receipt(
            r["kind"],
            r["namespace"],
            r["item_key"],
            r["version"],
            r["content_sha256"],
            r["doc_version"],
            r["chunk_idx"],
        )
        for rows in written
        for r in rows
    ]


def live_leg(locators: tuple[str, ...] = (), **fields: Any) -> Any:
    """A live leg `c0` of `warehouse` that answered two rows."""
    from server.live.domain import digests
    from server.live.domain.model import LegResult

    leg: dict[str, Any] = {
        "id": "c0",
        "namespace": "n",
        "registration_id": "src-live",
        "source_name": "warehouse",
        "engine": "clickhouse",
        "operation_id": "orders_by_region",
        "credential_mode": "service",
        "state": "searched",
        "reason": None,
        "rows": 2,
        "bytes": 90,
        "locators": locators,
        "digest": digests.op_digest("orders_by_region", {"region": "eu"}),
    }
    return LegResult(**{**leg, **fields})


def code_unit(**fields: Any) -> Any:
    """A served unit of code `u1` of `a.py`, its body hashed, with lesson `k`."""
    from server.code.domain.units import CodeUnit

    lesson = {"memory_key": "k", "namespace": "n", "excerpt": "e", "path": "a.py"}
    return CodeUnit(
        **{"unit_id": "u1", "path": "a.py", "body_hash": OTHER_SHA, "lessons": [lesson], **fields}
    )
