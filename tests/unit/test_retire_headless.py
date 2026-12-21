"""What `loom restore-carry apply` retires of a deleted key a restored copy holds no row
of (`handlers.retire_headless`): the rows `_retire_derived` retires that a backup which
copied loom.memory before the key was written holds, and none a later write made, counted
without writing in a dry run."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.memory.app import handlers, set_chunks
from tests.unit import clickhouse_local

KEY = ("acme", "shop", "a", "u", "-", "k")
BEFORE = datetime(2000, 1, 1, 0, 0, 10)


@pytest.fixture
def copy(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The copy's rows derived from the key, and every write and count asked for."""
    held: dict[str, Any] = {"versions": [], "chunks": 0, "records": 0, "runs": 0, "asked": []}

    async def live(keys: list[Any], **_: Any) -> list[dict[str, Any]]:
        assert keys == [KEY]
        return [{"version": v} for v in held["versions"]]

    async def heads_chunks(key: Any, head: Any) -> frozenset[tuple[int, str]]:
        assert key == KEY and head is None
        return frozenset({(0, "kept")})

    async def chunks(*, apply: bool, keep: Any, user_id: str, before: Any, **_: Any) -> int:
        assert keep == frozenset({(0, "kept")}) and (user_id, before) == ("u", BEFORE)
        held["asked"].append(("chunks", apply))
        return int(held["chunks"])

    async def records(
        org: str,
        ns: str,
        key: str,
        writer: Any,
        *,
        schema: str,
        version: int,
        apply: bool,
        **_: Any,
    ) -> int:
        assert (org, ns, key, writer, version) == ("acme", "shop", "k", ("a", "u", "-"), 10)
        held["asked"].append((schema, apply))
        return int(held["records"])

    async def runs(org: str, ns: str, key: str, before: Any, *, apply: bool, **_: Any) -> int:
        assert (org, ns, key, before) == ("acme", "shop", "k", BEFORE)
        held["asked"].append(("runs", apply))
        return int(held["runs"])

    async def vectors(*key: Any, version: int, **_: Any) -> None:
        assert key == KEY
        held["asked"].append(("vectors", version))

    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(memory_repo, "live_rows_for_keys", live)
    monkeypatch.setattr(set_chunks, "copy_heads_chunks", heads_chunks)
    monkeypatch.setattr(set_chunks, "tombstone_set_chunks", chunks)
    monkeypatch.setattr(memory_repo, "close_writer_records", records)
    monkeypatch.setattr(memory_repo, "delete_procedure_runs_before", runs)
    monkeypatch.setattr(memory_repo, "tombstone_embeddings_for_key", vectors)
    return held


async def _retire(kinds: tuple[str, ...], *, apply: bool) -> bool:
    return await handlers.retire_headless(KEY, kinds, version=10, before=BEFORE, apply=apply)


@pytest.mark.parametrize("apply", [False, True])
async def test_the_search_rows_below_the_tombstone_and_the_stale_chunks_go(
    copy: dict[str, Any], apply: bool
) -> None:
    """A search row below the delete's tombstone and a chunk no live head of the copy
    writes, created by the delete, are retired; a dry run counts them and writes
    nothing."""
    copy |= {"versions": [3, 12], "chunks": 2}
    assert await _retire(("semantic",), apply=apply)
    vectors = [("vectors", 10)] if apply else []
    assert copy["asked"] == [*vectors, ("chunks", apply)]


async def test_a_later_write_s_search_row_stays(copy: dict[str, Any]) -> None:
    copy["versions"] = [10, 12]
    assert not await _retire(("semantic",), apply=True)
    assert copy["asked"] == [("chunks", True)]


@pytest.mark.parametrize(
    ("kinds", "asked"),
    [
        (("semantic",), []),
        (("decision",), [("decision", True)]),
        (("procedural",), [("runs", True)]),
        # The key's deletes removed rows of two types: each type's rows go.
        (("semantic", "procedural", "decision"), [("decision", True), ("runs", True)]),
    ],
)
async def test_a_kind_s_records_and_a_procedure_s_runs_go_by_the_deleted_rows_types(
    copy: dict[str, Any], kinds: tuple[str, ...], asked: list[tuple[str, bool]]
) -> None:
    """A kind's records of the deleted writer from before the tombstone, and a
    procedure's runs recorded by the delete, are read by the types of the rows the key's
    deletes removed, and only for them."""
    copy |= {"records": 1, "runs": 1}
    assert await _retire(kinds, apply=True) is bool(asked)
    assert copy["asked"] == [("chunks", True), *asked]


_SKIP = pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")


def _record(agent: str, version: int, rid: int) -> dict[str, Any]:
    return {
        "record_id": f"00000000-0000-0000-0000-{rid:012d}",
        "org": "acme",
        "namespace": "shop",
        "schema_id": "00000000-0000-0000-0000-000000000000",
        "schema_name": "decision",
        "memory_key": "k",
        "identity_agent": agent,
        "user_id": "u",
        "session_id": "-",
        "status": "active",
        "version": version,
    }


@_SKIP
def test_a_headless_delete_closes_its_writer_s_records_from_before_it_alone(
    tmp_path: Path,
) -> None:
    """On clickhouse-local: of the key's active records, the deleted writer's from before
    the tombstone closes, at its version; a later write's and another writer's stay. A
    dry run counts it and closes nothing, and a second run finds none."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory_records"))
    rows = [_record("a", 5, 1), _record("a", 12, 2), _record("b", 5, 3)]

    async def run() -> list[int]:
        await ch.insert("loom.memory_records", rows)
        counts = []
        for apply in (False, True, True):
            counts.append(
                await memory_repo.close_writer_records(
                    "acme",
                    "shop",
                    "k",
                    ("a", "u", "-"),
                    schema="decision",
                    version=10,
                    apply=apply,
                    ch=ch,
                )
            )
        return counts

    assert asyncio.run(run()) == [1, 1, 0]
    held = asyncio.run(
        ch.query_all(
            "SELECT toString(record_id) AS rid, toString(status) AS status, version "
            "FROM loom.memory_records FINAL ORDER BY rid"
        )
    )
    assert [(r["status"], int(r["version"])) for r in held] == [
        ("tombstoned", 10),
        ("active", 12),
        ("active", 5),
    ]


@_SKIP
def test_a_headless_delete_deletes_the_runs_recorded_by_it_alone(tmp_path: Path) -> None:
    """On clickhouse-local: the key's runs recorded by the delete go, a later write's and
    another key's stay; a dry run counts them and deletes none."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("procedure_runs"))
    rows = [
        {"org": "acme", "namespace": "shop", "memory_key": key, "ok": True, "ts": ts}
        for key, ts in (("k", "2000-01-01 00:00:05"), ("k", "2000-01-01 00:00:20"))
        + (("other", "2000-01-01 00:00:05"),)
    ]

    async def run() -> list[int]:
        await ch.insert("loom.procedure_runs", rows)
        return [
            await memory_repo.delete_procedure_runs_before(
                "acme", "shop", "k", BEFORE, apply=apply, ch=ch
            )
            for apply in (False, True, True)
        ]

    assert asyncio.run(run()) == [1, 1, 0]
    left = asyncio.run(
        ch.query_all("SELECT memory_key, toString(ts) AS ts FROM loom.procedure_runs ORDER BY ts")
    )
    assert [(r["memory_key"], str(r["ts"])[:19]) for r in left] == [
        ("other", "2000-01-01 00:00:05"),
        ("k", "2000-01-01 00:00:20"),
    ]
