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
from server.memory.domain.delete_marks import Removed
from tests.unit import clickhouse_local

KEY = ("acme", "shop", "a", "u", "-", "k")
BEFORE = datetime(2000, 1, 1, 0, 0, 10)


@pytest.fixture
def copy(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The copy's rows derived from the key, and every write and count asked for."""
    held: dict[str, Any] = {"versions": [], "chunks": 0, "records": 0, "runs": 0, "asked": []}
    held |= {"unserved": [], "heads": [], "summaries": 0, "summarized": []}

    async def live(keys: list[Any], **_: Any) -> list[dict[str, Any]]:
        assert keys == [KEY]
        return [{"version": v} for v in held["versions"]]

    async def heads_chunks(key: Any, head: Any, *, unserved: bool) -> frozenset[tuple[int, str]]:
        assert key == KEY
        held["unserved"].append(unserved)
        held["heads"].append(head)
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

    async def summaries(org: str, ns: str, key: str, *, apply: bool, **_: Any) -> int:
        assert (org, ns, key) == ("acme", "shop", "k")
        held["summarized"].append(apply)
        return int(held["summaries"])

    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(memory_repo, "live_rows_for_keys", live)
    monkeypatch.setattr(set_chunks, "copy_heads_chunks", heads_chunks)
    monkeypatch.setattr(set_chunks, "tombstone_set_chunks", chunks)
    monkeypatch.setattr(memory_repo, "close_writer_records", records)
    monkeypatch.setattr(memory_repo, "delete_procedure_runs_before", runs)
    monkeypatch.setattr(memory_repo, "tombstone_embeddings_for_key", vectors)
    monkeypatch.setattr(memory_repo, "retire_tombstoned_dependents", summaries)
    return held


async def _retire(
    kinds: tuple[str, ...], *, apply: bool, checked: bool = False, head: Any = None
) -> bool:
    return bool(
        await handlers.retire_headless(
            KEY,
            {kind: Removed(10, BEFORE) for kind in kinds},
            version=10,
            before=BEFORE,
            checked=checked,
            apply=apply,
            head=head,
            summaries=True,
        )
    )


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


@pytest.mark.parametrize("checked", [False, True])
async def test_a_delete_version_keeps_the_chunks_of_every_live_head_of_the_key(
    copy: dict[str, Any], checked: bool
) -> None:
    """A memory.delete retired every chunk of the key's user, and its carry keeps only
    those a head search serves writes; a memory.delete_version retired only the removed
    value's, and its carry keeps those of every live head, served or not."""
    copy["chunks"] = 1
    assert await _retire(("semantic",), apply=True, checked=checked)
    assert copy["unserved"] == [checked]


@pytest.mark.parametrize("apply", [False, True])
async def test_deletes_that_were_all_clears_retire_the_search_rows_alone(
    copy: dict[str, Any], apply: bool
) -> None:
    """A clear tombstones the rows of its scope and their search rows, and leaves their
    chunks, a kind's records and the key's procedure runs, another writer's included: a
    key only clears removed keeps them, as the store does."""
    copy |= {"versions": [3], "chunks": 2, "records": 1, "runs": 1, "summaries": 1}
    found = await handlers.retire_headless(
        KEY,
        {},
        version=10,
        before=BEFORE,
        checked=False,
        apply=apply,
        summaries=True,
        cleared=True,
    )
    assert found == 2
    assert copy["asked"] == ([("vectors", 10)] if apply else [])
    assert copy["summarized"] == [apply]


async def test_a_later_write_s_search_row_stays(copy: dict[str, Any]) -> None:
    copy["versions"] = [10, 12]
    assert not await _retire(("semantic",), apply=True)
    assert copy["asked"] == [("chunks", True)]


async def test_a_later_head_keeps_its_own_chunks(copy: dict[str, Any]) -> None:
    """Under a later head of the key the copy holds, the chunks its value writes are kept
    with those of the other heads."""
    head = object()
    copy["chunks"] = 1
    assert await _retire(("semantic",), apply=True, head=head)
    assert copy["heads"] == [head]


@pytest.mark.parametrize("apply", [False, True])
async def test_a_tombstoned_summary_s_live_search_rows_go(
    copy: dict[str, Any], apply: bool
) -> None:
    """A summary built from the key, which the delete tombstoned, keeps a live search row
    in a copy whose search rows were copied before the delete: it is retired, and a dry
    run counts it and writes nothing."""
    copy["summaries"] = 1
    assert await _retire(("episodic",), apply=apply)
    assert copy["summarized"] == [apply]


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


async def test_each_type_s_records_and_runs_go_by_its_own_last_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key's deletes removed a procedure at v4 and, later, a decision at v8 and a
    semantic value at v10: the procedure's runs go by the time of its own delete, and the
    decision's records below its own version. A run another writer's procedure recorded
    at the key after the first delete stays, as no later delete removed a procedure."""
    asked: list[tuple[str, Any]] = []

    async def none(*a: Any, **k: Any) -> Any:
        return []

    async def no_chunks(**_: Any) -> int:
        return 0

    async def records(*a: Any, schema: str, version: int, **_: Any) -> int:
        asked.append((schema, version))
        return 1

    async def runs(org: str, ns: str, key: str, before: Any, **_: Any) -> int:
        asked.append(("runs", before))
        return 1

    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(memory_repo, "live_rows_for_keys", none)
    monkeypatch.setattr(set_chunks, "copy_heads_chunks", none)
    monkeypatch.setattr(set_chunks, "tombstone_set_chunks", no_chunks)
    monkeypatch.setattr(memory_repo, "close_writer_records", records)
    monkeypatch.setattr(memory_repo, "delete_procedure_runs_before", runs)
    first = datetime(2000, 1, 1, 0, 0, 4)
    types = {
        "procedural": Removed(4, first),
        "decision": Removed(8, datetime(2000, 1, 1, 0, 0, 8)),
        "semantic": Removed(10, BEFORE),
    }
    found = await handlers.retire_headless(
        KEY, types, version=10, before=BEFORE, checked=False, apply=True, summaries=False
    )
    assert found == 2 and asked == [("decision", 8), ("runs", first)]


def test_a_dry_run_counts_no_summary_an_apply_leaves(
    monkeypatch: pytest.MonkeyPatch, copy: dict[str, Any]
) -> None:
    """Of three live summaries to judge, two quote a value a delete refused. The apply
    tombstones one of them, the last source of which went, and can write no flag on the
    other: the count leaves that one out, so a dry run after the apply owes nothing."""
    flagged, orphaned, left = (("acme", "shop", "a", "u", "-", k) for k in ("s1", "s2", "s3"))

    async def refused_heads(keys: Any, **_: Any) -> dict[Any, int]:
        return {k: 3 for k in keys if k != flagged}

    async def deleted_with_source(removed: Any, version: int, asked: Any, **_: Any) -> set[Any]:
        assert (removed, version) == (KEY, 10)
        return {orphaned} & set(asked)

    monkeypatch.setattr(memory_repo, "refused_heads", refused_heads)
    monkeypatch.setattr(memory_repo, "deleted_with_source", deleted_with_source)

    def count(*unjudged: Any) -> int:
        return asyncio.run(
            handlers.retire_headless(
                KEY,
                {"semantic": Removed(10, BEFORE)},
                version=10,
                before=BEFORE,
                checked=False,
                apply=False,
                summaries=False,
                unjudged=frozenset(unjudged),
            )
        )

    assert count(flagged, orphaned, left) == 2
    assert count(left) == 0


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
    """On clickhouse-local: the key's runs recorded by the delete's second go, one within
    it too, a later write's and another key's stay; a dry run counts them and deletes
    none."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("procedure_runs"))
    rows = [
        {"org": "acme", "namespace": "shop", "memory_key": key, "ok": True, "ts": ts}
        for key, ts in (
            ("k", "2000-01-01 00:00:05"),
            ("k", "2000-01-01 00:00:10.400"),  # in the delete's second, before its tombstone
            ("k", "2000-01-01 00:00:20"),
            ("other", "2000-01-01 00:00:05"),
        )
    ]

    async def run() -> list[int]:
        await ch.insert("loom.procedure_runs", rows)
        return [
            await memory_repo.delete_procedure_runs_before(
                "acme", "shop", "k", BEFORE, apply=apply, ch=ch
            )
            for apply in (False, True, True)
        ]

    assert asyncio.run(run()) == [2, 2, 0]
    left = asyncio.run(
        ch.query_all("SELECT memory_key, toString(ts) AS ts FROM loom.procedure_runs ORDER BY ts")
    )
    assert [(r["memory_key"], str(r["ts"])[:19]) for r in left] == [
        ("other", "2000-01-01 00:00:05"),
        ("k", "2000-01-01 00:00:20"),
    ]


@_SKIP
def test_the_chunk_tombstone_stops_at_the_delete_s_second(tmp_path: Path) -> None:
    """On clickhouse-local: of the user's live memory.set chunks of the key, those created
    by the delete's second go, the one kept and a later write's stay; a dry run counts
    them and writes nothing, and a second run finds none."""
    from server.memory.domain.set_chunk_session import set_chunk_session_id

    # A chunk insert reads the refusals and the erasure ledger first, as every content write.
    tables = ("memory_chunks", "memory_refusals", "erasure_requests")
    ch = clickhouse_local.KeptCH(
        tmp_path, "SET enable_quantized_codec = 1", *(clickhouse_local.ddl(t) for t in tables)
    )
    rows = [
        {
            "org": "acme",
            "namespace": "shop",
            "agent": "a",
            "user_id": "u",
            "session_id": set_chunk_session_id("k"),
            "chunk_index": i,
            "content_sha256": f"{i}" * 64,
            "content": f"chunk {i}",
            "embedding": [0.0] * 3072,
            "embedding_model": "m",
            "embedding_dim": 3072,
            "parent_memory_key": "k",
            "created_at": at,
        }
        for i, at in enumerate(
            ("2000-01-01 00:00:05", "2000-01-01 00:00:10", "2000-01-01 00:00:20")
        )
    ]
    rows.append(rows[0] | {"chunk_index": 3, "content_sha256": "3" * 64})

    async def run() -> list[int]:
        await ch.insert("loom.memory_chunks", rows)
        return [
            await set_chunks.tombstone_set_chunks(
                org="acme",
                namespace="shop",
                memory_key="k",
                user_id="u",
                keep=frozenset({(3, "3" * 64)}),
                ch=ch,
                strong=True,
                apply=apply,
                before=BEFORE,
            )
            for apply in (False, True, True)
        ]

    assert asyncio.run(run()) == [2, 2, 0]
    live = asyncio.run(
        ch.query_all(
            "SELECT chunk_index FROM loom.memory_chunks FINAL WHERE tombstoned_at IS NULL "
            "ORDER BY chunk_index"
        )
    )
    assert [int(r["chunk_index"]) for r in live] == [2, 3]


def _head(session: str, version: int, **row: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "shop",
        "agent": "a",
        "user_id": "u",
        "session_id": session,
        "memory_key": "k",
        "memory_id": f"00000000-0000-0000-0000-{version:012d}",
        "memory_type": "semantic",
        "value": f'"the value of {session}"',
        "version": version,
        "status": "active",
        **row,
    }


@_SKIP
def test_the_live_heads_of_a_key_are_read_whether_or_not_search_serves_them(
    tmp_path: Path,
) -> None:
    """On clickhouse-local: every live head of the key under another identity is read,
    an expired one, one past its validity and a high one too, which search does not
    serve; a tombstoned head, a type that writes no chunk and the asker's own are not."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory"))
    past = datetime(2000, 1, 1)
    rows = [
        _head("-", 1, tombstoned_at=past),  # the asker's, deleted
        _head("s1", 2),
        _head("s2", 3, expires_at=past),
        _head("s3", 4, valid_to=past),
        _head("s4", 5, sensitivity="high"),
        _head("s5", 6, tombstoned_at=past),
        _head("s6", 7, memory_type="profile"),
    ]

    async def run() -> tuple[list[str], list[str]]:
        await ch.insert("loom.memory", rows)
        besides = ("a", "u", "-")
        live = await memory_repo.live_key_rows("acme", "shop", "k", besides=besides, ch=ch)
        from server.identity.domain.read_scope import WHOLE_NAMESPACE

        served = await memory_repo.served_key_rows(
            "acme", "shop", "k", besides=besides, scope=WHOLE_NAMESPACE, ch=ch
        )
        return sorted(str(r["value"]) for r in live), sorted(str(r["value"]) for r in served)

    live, served = asyncio.run(run())
    assert live == [f'"the value of {s}"' for s in ("s1", "s2", "s3", "s4")]
    assert served == ['"the value of s1"']


@pytest.mark.parametrize(("own_type", "summaries"), [(True, True), (False, False), (False, True)])
async def test_a_carried_tombstone_a_clear_alone_wrote_leaves_its_own_type_s_records(
    monkeypatch: pytest.MonkeyPatch, own_type: bool, summaries: bool
) -> None:
    """`loom restore-carry` carries a tombstone of a copy's head, a decision, for deletes of
    the key that removed a note: the search rows go below the delete, and the note's type
    bounds what else goes. When a delete of a type removed the head too, its own records
    close, as that delete did; when a clear removed it first, they stay, as the store keeps
    them. The summaries built from the key go when a delete but a clear's removed it or a
    later row, which downgraded them by the key, and stay when only clears did."""
    from types import SimpleNamespace

    asked: list[Any] = []

    async def vectors(*key: Any, version: int, **_: Any) -> None:
        asked.append(("vectors", version))

    async def chunks(row: Any, **_: Any) -> None:
        asked.append("chunks")

    async def records(org: str, ns: str, key: str, writer: Any, *, schema: str, **_: Any) -> int:
        asked.append(("records", schema))
        return 0

    async def summaries(*_: Any, **__: Any) -> tuple[int, int]:
        asked.append("summaries")
        return 0, 0

    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(memory_repo, "tombstone_embeddings_for_key", vectors)
    monkeypatch.setattr(set_chunks, "tombstone_row_chunks", chunks)
    monkeypatch.setattr(memory_repo, "close_writer_records", records)
    monkeypatch.setattr(memory_repo, "downgrade_consolidated_dependents", summaries)
    head = SimpleNamespace(
        org="acme",
        namespace="shop",
        agent="a",
        user_id="u",
        session_id="-",
        memory_key="k",
        memory_type="decision",
    )
    await handlers._retire_derived(
        head,
        version=8,
        op="memory.delete",
        strict=True,
        carried=(8, BEFORE),
        types={"semantic": Removed(6, BEFORE)},
        own_type=own_type,
        summaries=summaries,
    )
    own = [("records", "decision")] if own_type else []
    assert asked == [("vectors", 8), "chunks", *own, *(["summaries"] if summaries else [])]
