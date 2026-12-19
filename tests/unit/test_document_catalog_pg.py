"""The document catalog under the Postgres authority (`server/knowledge/store/pg_blobs.py`):
an original's catalog row and its upload records are Postgres rows, ClickHouse keeps only
the bytes rows of the originals held there, a switch to the bucket writes ClickHouse
nothing, and the sweep frees the bytes rows no catalog row holds; the first boot copies
both tables once, a Postgres restore relinks or refuses, and the erasure deletes the rows
in a Postgres-only step right after `documents.tombstone`. The ClickHouse authority keeps
main's statements and opens no Postgres pool. The statements run on Postgres in
tests/integration/test_document_catalog_pg.py."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server import boot
from server.cli import restore as cli_restore
from server.core import authority_copy, ch_params, mode_steps, pg, pg_cursors
from server.core import object_store as objects
from server.core.errors import ValidationError
from server.erasure.app.saga_steps import NAMESPACE_STEPS, PG_ONLY_STEPS, USER_STEPS
from server.erasure.domain.held_scope import HeldScope, include
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import mutations, org_scope, steps_memory, steps_pg
from server.knowledge.app import blobs_boot, originals_restore
from server.knowledge.domain import sweep_cursors
from server.knowledge.store import blobs, pg_blobs
from server.knowledge.store.archive_imports import ARCHIVE_HELD_SQL
from server.knowledge.store.documents import LIVE_ORIGINAL_SQL
from server.knowledge.store.ingestions import HELD_SQL
from server.knowledge.workers import blob_gc
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "team"
SHA = "a" * 64
BUCKET = "originals"

# Main's sweep read, which the ClickHouse authority sends unchanged.
MAIN_UNREFERENCED = f"""
            SELECT toString(sha256) AS sha
            FROM loom.document_blobs
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND sha256 > {{after:String}}
              AND toString(sha256) NOT IN (
                  SELECT arrayJoin([blob_path, artifact_sha256]) FROM loom.documents FINAL
                  WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {LIVE_ORIGINAL_SQL}
              )
              AND toString(sha256) NOT IN ({HELD_SQL})
              AND toString(sha256) NOT IN ({ARCHIVE_HELD_SQL})
            GROUP BY sha256
            HAVING max(created_at) < now64(3) - INTERVAL {{age:UInt32}} SECOND
            ORDER BY sha256
            LIMIT {{lim:UInt32}}
            """


def _no_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any Postgres statement or session."""

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("the ClickHouse authority sent a Postgres statement")

    for name in ("fetch", "fetchrow", "fetchval", "execute", "transaction", "dedicated"):
        monkeypatch.setattr(pg, name, refuse)


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...]]]:
    """The Postgres authority with every `pg_blobs` statement recorded by name."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    calls: list[tuple[str, tuple[Any, ...]]] = []

    def recorder(name: str, answer: Any = None) -> Any:
        async def call(*args: Any, **_: Any) -> Any:
            calls.append((name, args))
            return answer(*args) if callable(answer) else answer

        return call

    monkeypatch.setattr(pg_blobs, "put", recorder("put"))
    monkeypatch.setattr(pg_blobs, "record_upload", recorder("record_upload"))
    monkeypatch.setattr(pg_blobs, "switch_to", recorder("switch_to", True))
    monkeypatch.setattr(pg_blobs, "located", recorder("located", {}))
    return calls


def test_the_clickhouse_authority_sweeps_with_main_s_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _no_postgres(monkeypatch)
    ch = RecordingCH().on("FROM loom.document_blobs", [{"sha": SHA}])

    found = asyncio.run(blobs.unreferenced(ORG, NS, 60, 10, after="", ch=ch))

    assert found == blobs.Unreferenced([SHA], "")
    assert [s.sql for s in ch.calls] == [MAIN_UNREFERENCED]


def test_the_clickhouse_authority_writes_and_moves_in_clickhouse_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write, its upload record, a switch and a read of the catalog open no Postgres
    pool, and the sweep's pass runs no bytes walk."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "document_s3_bucket", "")
    _no_postgres(monkeypatch)
    ch = RecordingCH(strict=False)
    held = blobs.Held(ORG, NS, SHA, 3, 10)

    async def calls() -> None:
        await blobs.put(ORG, NS, b"abc", uploader="ana", ch=ch)
        await blobs.locate(ORG, NS, SHA, ch=ch)
        await blobs.switch_to(held, objects.Location(BUCKET, "k"), ch=ch)

    asyncio.run(calls())

    assert [r["location"] for r in ch.inserted("loom.document_blobs")] == ["", "s3://originals/k"]
    assert [r["user_id"] for r in ch.inserted("loom.blob_uploads")] == ["ana"]

    async def walked(*_: Any) -> int:
        raise AssertionError("the bytes walk ran under the ClickHouse authority")

    async def no_namespaces(*_: Any, **__: Any) -> list[tuple[str, str]]:
        return []

    monkeypatch.setattr(blob_gc, "_sweep_bytes", walked)
    monkeypatch.setattr(blobs, "namespaces", no_namespaces)
    result = asyncio.run(blob_gc.run_pass())
    assert result.bytes_rows == 0


def test_under_postgres_a_write_with_no_bucket_lands_its_bytes_before_its_catalog_row(
    monkeypatch: pytest.MonkeyPatch, postgres: list[Any]
) -> None:
    monkeypatch.setattr(settings, "document_s3_bucket", "")
    ch = RecordingCH()
    order: list[str] = []
    real_insert = ch.insert

    async def insert(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        order.append(table)
        await real_insert(table, rows, **kw)

    async def put(*args: Any) -> None:
        order.append("catalog")
        postgres.append(("put", args))

    ch.insert = insert  # type: ignore[method-assign]
    monkeypatch.setattr(pg_blobs, "put", put)

    sha = asyncio.run(blobs.put(ORG, NS, b"abc", uploader="ana", ch=ch))

    assert order == ["loom.document_blobs", "catalog"]
    assert ch.inserted("loom.document_blobs")[0]["data"] == b"abc"
    assert ch.inserted("loom.blob_uploads") == []
    assert ("record_upload", (ORG, NS, sha, "ana", "")) in postgres
    assert ("put", (ORG, NS, sha, 3, "")) in postgres


def test_under_postgres_a_write_refuses_text_postgres_cannot_store_before_any_statement(
    monkeypatch: pytest.MonkeyPatch, postgres: list[Any]
) -> None:
    ch = RecordingCH()
    for kwargs in ({"org": "a\x00"}, {"namespace": "t\ud800"}, {"uploader": "a\x00"}):
        args = {"org": ORG, "namespace": NS, "uploader": "ana", **kwargs}
        with pytest.raises(ValidationError, match="Postgres cannot store"):
            asyncio.run(
                blobs.put(args["org"], args["namespace"], b"abc", uploader=args["uploader"], ch=ch)
            )
    assert ch.calls == [] and postgres == []


def test_under_postgres_a_service_write_records_no_upload(
    monkeypatch: pytest.MonkeyPatch, postgres: list[Any]
) -> None:
    monkeypatch.setattr(settings, "document_s3_bucket", "")
    asyncio.run(blobs.put(ORG, NS, b"abc", ch=RecordingCH()))
    assert [name for name, _ in postgres] == ["put"]


def test_under_postgres_a_held_copy_is_read_back_before_its_catalog_row(
    postgres: list[Any],
) -> None:
    """The copy's bytes row read back with its size writes the catalog row; a row the
    copy did not land, or of another size, writes none."""
    landed = RecordingCH().on("SELECT size FROM loom.document_blobs", [{"size": 3}])
    assert asyncio.run(blobs.copy_held(ORG, NS, SHA, "other", size=3, uploader="ana", ch=landed))
    assert landed.statements("INSERT INTO loom.document_blobs")[0].params["to_ns"] == "other"
    assert ("put", (ORG, "other", SHA, 3, "")) in postgres

    postgres.clear()
    short = RecordingCH().on("SELECT size FROM loom.document_blobs", [{"size": 2}])
    assert not asyncio.run(blobs.copy_held(ORG, NS, SHA, "other", size=3, ch=short))
    missing = RecordingCH().on("SELECT size FROM loom.document_blobs", [])
    assert not asyncio.run(blobs.copy_held(ORG, NS, SHA, "other", size=3, ch=missing))
    assert [name for name, _ in postgres] == []


def test_the_clickhouse_authority_locates_many_originals_in_a_read_a_chunk_of_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each sha's latest row, read without its data; a value that is no sha256, which the
    FixedString key would refuse, is never bound."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _no_postgres(monkeypatch)
    shas = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(2000)]

    def rows(_: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"sha": s, "size": 7, "location": "s3://originals/k"} for s in params["shas"][:1]]

    ch = RecordingCH().on("FROM loom.document_blobs", rows)

    found = asyncio.run(blobs.locate_many(ORG, NS, [*shas, shas[0], "x", "A" * 64], ch=ch))

    reads = ch.statements("FROM loom.document_blobs")
    assert len(reads) > 1
    assert [s for r in reads for s in r.params["shas"]] == shas
    assert found == {r.params["shas"][0]: blobs.Stored(7, "s3://originals/k") for r in reads}
    assert all((r.params["org"], r.params["ns"]) == (ORG, NS) for r in reads)
    assert "argMax(location, created_at)" in reads[0].sql and "data" not in reads[0].sql
    assert asyncio.run(blobs.locate_many(ORG, NS, ["x"], ch=ch)) == {}
    assert len(ch.calls) == len(reads)


def test_under_postgres_reads_of_the_catalog_send_clickhouse_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    entry = pg_blobs.Entry(SHA, 3, "", 1_700_000_000_123)
    moved = pg_blobs.Entry("b" * 64, 4, "s3://originals/k", 1_700_000_000_124)

    async def locate(org: str, ns: str, sha: str) -> pg_blobs.Entry | None:
        return entry if sha == SHA else None

    async def locate_many(org: str, ns: str, shas: list[str]) -> list[pg_blobs.Entry]:
        return [e for e in (entry, moved) if e.sha in shas]

    async def page(org: str, ns: str, after: str, limit: int) -> list[pg_blobs.Entry]:
        return [entry, moved][:limit]

    monkeypatch.setattr(pg_blobs, "locate", locate)
    monkeypatch.setattr(pg_blobs, "locate_many", locate_many)
    monkeypatch.setattr(pg_blobs, "page", page)
    ch = RecordingCH()
    held = blobs.Held(ORG, NS, SHA, 3, entry.version_ms)

    assert asyncio.run(blobs.locate(ORG, NS, SHA, ch=ch)) == blobs.Stored(3, "")
    assert asyncio.run(blobs.locate(ORG, NS, "c" * 64, ch=ch)) is None
    assert asyncio.run(blobs.locate_many(ORG, NS, [moved.sha, "c" * 64], ch=ch)) == {
        moved.sha: blobs.Stored(4, "s3://originals/k")
    }
    assert asyncio.run(blobs.latest(held, ch=ch)) == blobs.Latest("", entry.version_ms)
    full = asyncio.run(blobs.held_in_clickhouse(ORG, NS, "", 2, ch=ch))
    assert full == blobs.HeldPage([held], moved.sha)
    assert asyncio.run(blobs.held_in_clickhouse(ORG, NS, "", 3, ch=ch)).after == ""
    assert ch.calls == []


def test_under_postgres_a_switch_is_a_compare_and_set_of_the_catalog_row(
    postgres: list[Any],
) -> None:
    ch = RecordingCH()
    held = blobs.Held(ORG, NS, SHA, 3, 1_700_000_000_123)
    asyncio.run(blobs.switch_to(held, objects.Location(BUCKET, "k"), ch=ch))
    assert postgres == [("switch_to", ((ORG, NS, SHA), held.version_ms, "s3://originals/k"))]
    assert ch.calls == []


def test_a_switch_writes_nothing_once_a_re_upload_restamped_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(sql: str, *args: Any) -> str:
        statements.append((sql, args))
        return "UPDATE 0"

    monkeypatch.setattr(pg, "execute", execute)
    switched = asyncio.run(pg_blobs.switch_to((ORG, NS, SHA), 1_700_000_000_123, "s3://b/k"))
    assert not switched
    sql, args = statements[0]
    assert "location = '' AND written_at = $5" in sql
    assert args[-1] == datetime(2023, 11, 14, 22, 13, 20, 123000, tzinfo=UTC)


def test_a_move_whose_switch_wrote_nothing_deletes_its_object_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres a lost compare-and-set is final: no row names the new object, and
    the move deletes it instead of leaving it to the bucket walk."""
    from server.knowledge.app import originals

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "document_s3_bucket", BUCKET)
    data = b"abc"
    sha = hashlib.sha256(data).hexdigest()
    held = blobs.Held(ORG, NS, sha, 3, 1_700_000_000_123)
    dropped: list[str] = []

    async def now_s(**_: Any) -> int:
        return 1

    async def read(*_: Any, **__: Any) -> bytes:
        return data

    async def latest(h: Any, **_: Any) -> blobs.Latest:
        return blobs.Latest("", held.version_ms)

    async def no_erasures(*_: Any) -> list[Any]:
        return []

    async def put(*_: Any) -> None:
        return None

    async def read_back(loc: Any) -> bytes:
        return data

    async def lost(key: Any, version_ms: int, location: str) -> bool:
        return False

    async def delete(bucket: str, keys: list[str]) -> None:
        dropped.extend(keys)

    monkeypatch.setattr(blobs, "ch_now_s", now_s)
    monkeypatch.setattr(blobs, "read", read)
    monkeypatch.setattr(blobs, "latest", latest)
    monkeypatch.setattr(originals, "_erasures_since", no_erasures)
    monkeypatch.setattr(objects, "put", put)
    monkeypatch.setattr(objects, "read", read_back)
    monkeypatch.setattr(objects, "delete", delete)
    monkeypatch.setattr(pg_blobs, "switch_to", lost)

    assert asyncio.run(originals.move_to_bucket(held, ch=RecordingCH())) is False
    assert len(dropped) == 1 and dropped[0].startswith(objects.original_prefix(ORG, NS, sha))


def test_the_clickhouse_store_s_switch_always_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    held = blobs.Held(ORG, NS, SHA, 3, 10)
    loc = objects.Location(BUCKET, "k")
    assert asyncio.run(blobs.switch_to(held, loc, ch=RecordingCH(strict=False))) is True


def test_reads_binding_text_postgres_cannot_store_answer_as_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_postgres(monkeypatch)
    assert asyncio.run(pg_blobs.locate("a\x00", NS, SHA)) is None
    assert asyncio.run(pg_blobs.locate_many("a\x00", NS, [SHA])) == []
    assert asyncio.run(pg_blobs.locate_many(ORG, NS, ["\x00", "\ud800"])) == []
    assert asyncio.run(pg_blobs.page(ORG, NS, "\ud800", 5)) == []
    assert not asyncio.run(pg_blobs.row_names((ORG, "\x00", SHA), "s3://b/k"))
    assert asyncio.run(pg_blobs.located([(ORG, NS, "\x00")])) == {}
    assert asyncio.run(pg_blobs.namespaces(("", ""), 5, org="\x00")) == []
    assert asyncio.run(pg_blobs.delete("a\x00", NS, [SHA], 0, "")) == pg_blobs.Deleted([], 0)


class _Objects:
    """The bucket: which keys were deleted, refusing when told to."""

    def __init__(self, refuse: bool = False) -> None:
        self.deleted: list[str] = []
        self.refuse = refuse

    async def delete(self, bucket: str, keys: list[str]) -> None:
        if self.refuse and keys:
            raise objects.ObjectStoreError("refused", operation="delete")
        self.deleted += keys


def _delete_world(
    monkeypatch: pytest.MonkeyPatch, store: _Objects
) -> tuple[RecordingCH, list[tuple[str, tuple[Any, ...]]]]:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "document_s3_bucket", BUCKET)
    monkeypatch.setattr(objects, "delete", store.delete)
    calls: list[tuple[str, tuple[Any, ...]]] = []
    stored = "s3://originals/documents/acme/team/" + "b" * 64 + "/w"

    async def delete(*args: Any) -> pg_blobs.Deleted:
        calls.append(("delete", args))
        return pg_blobs.Deleted([(SHA, ""), ("b" * 64, stored)], 1)

    async def delete_uploads(*args: Any) -> None:
        calls.append(("delete_uploads", args))

    monkeypatch.setattr(pg_blobs, "delete", delete)
    monkeypatch.setattr(pg_blobs, "delete_uploads", delete_uploads)
    return RecordingCH().on("AS cutoff_ms", [{"cutoff_ms": 5}]), calls


def test_under_postgres_a_delete_takes_the_catalog_rows_then_objects_then_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The objects of the rows the transaction returned, the bytes rows of the keys whose
    row held them in ClickHouse under the same age bound, then those keys' upload records;
    a row naming an object out of reach is counted kept."""
    store = _Objects()
    ch, calls = _delete_world(monkeypatch, store)

    result = asyncio.run(blobs.delete(ORG, NS, [SHA, "b" * 64], min_age_s=60, ch=ch))

    assert (result.gone, result.kept, result.error) == (2, 1, None)
    assert calls[0] == ("delete", (ORG, NS, [SHA, "b" * 64], 60, "s3://originals/"))
    assert store.deleted == ["documents/acme/team/" + "b" * 64 + "/w"]
    (bytes_delete,) = ch.statements("DELETE FROM loom.document_blobs")
    assert bytes_delete.params["shas"] == [SHA] and "location = ''" in bytes_delete.sql
    assert bytes_delete.params["cutoff_ms"] == 5
    assert calls[1] == ("delete_uploads", (ORG, NS, [SHA, "b" * 64], 60))


def test_under_postgres_a_refused_object_delete_keeps_the_bytes_and_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch, calls = _delete_world(monkeypatch, _Objects(refuse=True))

    result = asyncio.run(blobs.delete(ORG, NS, [SHA, "b" * 64], min_age_s=60, ch=ch))

    assert result.gone == 2 and isinstance(result.error, objects.ObjectStoreError)
    assert ch.statements("DELETE FROM") == []
    assert [name for name, _ in calls] == ["delete"]


def test_under_postgres_the_sweep_reads_one_page_of_catalog_candidates_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call reads `limit` candidates and one ClickHouse read of what names them, and
    answers those left with the page's last candidate as the next cursor, so a page all
    of whose originals ClickHouse names answers none and the walk moves on; a short page
    ends the namespace. The owed originals are the caller's, as there."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    shas = [f"{i:064x}" for i in range(5)]
    asked: list[str] = []
    checked: list[list[str]] = []

    async def candidates(org: str, ns: str, after: str, age: int, limit: int) -> list[str]:
        asked.append(after)
        return [s for s in shas if s > after][:limit]

    async def named(org: str, ns: str, page: list[str], ch: Any) -> set[str]:
        checked.append(page)
        return {shas[0], shas[1], shas[3]}

    monkeypatch.setattr(pg_blobs, "candidates", candidates)
    monkeypatch.setattr(blobs, "_held_by_clickhouse", named)

    def call(after: str) -> blobs.Unreferenced:
        return asyncio.run(blobs.unreferenced(ORG, NS, 60, 2, after=after, ch=RecordingCH()))

    assert call("") == blobs.Unreferenced([], shas[1])
    assert call(shas[1]) == blobs.Unreferenced([shas[2]], shas[3])
    assert call(shas[3]) == blobs.Unreferenced([shas[4]], "")
    assert call(shas[4]) == blobs.Unreferenced([], "")
    assert asked == ["", shas[1], shas[3], shas[4]]
    assert checked == [shas[0:2], shas[2:4], shas[4:5]], "no ClickHouse read for no candidate"


class _Positions:
    """loom.cursors under the sweep's consumers: the namespaces' positions and the walk
    across namespaces, and the writes of each."""

    def __init__(self, stored: dict[tuple[str, str], str], walk: str = "") -> None:
        self.stored = stored
        self.walk = walk
        self.reads: list[list[Any]] = []
        self.written: list[tuple[str, str, str]] = []
        self.walked: list[list[str]] = []

    async def get_many(self, consumer: str, keys: list[Any]) -> list[Any]:
        if consumer == sweep_cursors.NAMESPACES_CURSOR:
            assert keys == [("", "", "", "")]
            return [pg_cursors.Head("", "", "", self.walk, "")] if self.walk else []
        assert consumer == sweep_cursors.SWEEP_POSITIONS
        self.reads.append(keys)
        return [
            pg_cursors.Head(org, ns, "", self.stored[(org, ns)], "")
            for org, ns, _, _ in keys
            if (org, ns) in self.stored
        ]

    async def put(self, org: str, consumer: str, ns: str, scope: str, row: Any) -> None:
        if consumer == sweep_cursors.NAMESPACES_CURSOR:
            assert (org, ns, scope) == ("", "", "")
            self.walk = row.value
            self.walked.append(json.loads(row.value))
            return
        assert consumer == sweep_cursors.SWEEP_POSITIONS and scope == ""
        self.written.append((org, ns, row.value))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(blob_gc.pg_cursors, "get_many", self.get_many)
        monkeypatch.setattr(blob_gc.pg_cursors, "put", self.put)


def test_under_postgres_a_namespace_walk_goes_on_from_where_the_last_pass_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The positions of a page of namespaces are read at once; a namespace walk starts
    after its stored sha, reads at most _MAX_BATCHES pages, and writes its stop after each
    page that moved it: '' once the namespace ended, so the next pass starts it over. The
    walk across namespaces writes each namespace it swept, and the start at its end."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "document_s3_bucket", "")
    monkeypatch.setattr(blob_gc, "_MAX_BATCHES", 2)
    shas = [f"{i:064x}" for i in range(6)]
    positions = _Positions({(ORG, "big"): shas[0], (ORG, "done"): shas[4]})
    positions.install(monkeypatch)
    reads: list[tuple[str, str]] = []

    async def no_bytes(age: int) -> int:
        return 0

    async def namespaces(after: Any, limit: int, *_: Any) -> list[tuple[str, str]]:
        return [(ORG, "big"), (ORG, "done"), (ORG, "small")]

    async def held(org: str, names: list[str]) -> list[str]:
        return []

    async def owed(org: str, ns: str) -> set[str]:
        return set()

    async def unreferenced(org: str, ns: str, age: int, limit: int, *, after: str) -> Any:
        reads.append((ns, after))
        page = [s for s in shas if s > after][:1]  # one candidate a page, named
        return blobs.Unreferenced([], page[-1] if page and ns != "small" else "")

    monkeypatch.setattr(blob_gc, "_sweep_bytes", no_bytes)
    monkeypatch.setattr(blobs, "namespaces", namespaces)
    monkeypatch.setattr(blob_gc.legal_holds, "namespaces_with_active_holds", held)
    monkeypatch.setattr(blobs, "owed_originals", owed)
    monkeypatch.setattr(blobs, "unreferenced", unreferenced)

    asyncio.run(blob_gc.run_pass())

    assert len(positions.reads) == 1 and len(positions.reads[0]) == 3
    assert reads == [
        ("big", shas[0]),
        ("big", shas[1]),
        ("done", shas[4]),
        ("done", shas[5]),
        ("small", ""),
    ]
    # `big` stopped at the cap; `done` reached its end; `small` had nothing stored.
    assert positions.written == [
        (ORG, "big", shas[1]),
        (ORG, "big", shas[2]),
        (ORG, "done", shas[5]),
        (ORG, "done", ""),
    ]
    assert positions.walked == [[ORG, "big"], [ORG, "done"], [ORG, "small"], ["", ""]]


def test_under_postgres_a_pass_cut_at_its_deadline_goes_on_from_the_namespace_it_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk across namespaces starts after the namespace swept last; a pass cut while
    it sweeps one leaves the cursor at the one before, so the next pass sweeps on from
    there rather than from the first namespace, and starts over once it reached the end.
    A held namespace is passed over without a write."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    positions = _Positions({}, json.dumps([ORG, "a"]))
    positions.install(monkeypatch)
    names = [(ORG, n) for n in ("a", "b", "c", "held", "z")]
    asked: list[tuple[str, str]] = []
    swept: list[str] = []
    cut = {"c"}

    async def namespaces(after: tuple[str, str], limit: int, *_: Any) -> list[tuple[str, str]]:
        asked.append(after)
        return [p for p in names if p > after][:limit]

    async def held(org: str, names: list[str]) -> list[str]:
        return [n for n in names if n == "held"]

    async def sweep(org: str, ns: str, min_age: int, *, after: str) -> int:
        swept.append(ns)
        if ns in cut:
            raise asyncio.CancelledError  # the pass's deadline
        return 0

    monkeypatch.setattr(blobs, "namespaces", namespaces)
    monkeypatch.setattr(blob_gc.legal_holds, "namespaces_with_active_holds", held)
    monkeypatch.setattr(blob_gc, "sweep_namespace", sweep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(blob_gc._sweep_namespaces(60))
    assert asked == [(ORG, "a")] and swept == ["b", "c"]
    assert positions.walked == [[ORG, "b"]]

    cut.clear()
    assert asyncio.run(blob_gc._sweep_namespaces(60)) == (0, 0)
    assert asked[1:] == [(ORG, "b")] and swept[2:] == ["c", "z"]
    assert positions.walked[1:] == [[ORG, "c"], [ORG, "z"], ["", ""]]


@pytest.mark.parametrize(
    ("pg_on", "walked"),
    [(True, [[ORG, "a"], [ORG, "b"], [ORG, "c"], ["", ""]]), (False, [])],
    ids=["postgres", "clickhouse"],
)
def test_a_namespace_whose_sweep_fails_is_the_passs_failure_and_the_walk_goes_on(
    monkeypatch: pytest.MonkeyPatch, pg_on: bool, walked: list[list[str]]
) -> None:
    """A namespace whose sweep raises is noted, by name, as the pass's failure and the walk
    sweeps the namespaces after it. Under Postgres the walk's cursor moves past it, so the
    next pass does not start at it; under ClickHouse the walk reads and writes no cursor."""
    monkeypatch.setattr(pg, "enabled", lambda: pg_on)
    positions = _Positions({})
    positions.install(monkeypatch)
    names = [(ORG, n) for n in ("a", "b", "c")]
    swept: list[str] = []
    noted: list[str] = []

    async def namespaces(after: tuple[str, str], limit: int, *_: Any) -> list[tuple[str, str]]:
        return [p for p in names if p > after][:limit]

    async def held(org: str, names: list[str]) -> list[str]:
        return []

    async def sweep(org: str, ns: str, min_age: int, *, after: str) -> int:
        swept.append(ns)
        if ns == "b":
            raise RuntimeError("the documents read timed out")
        return 1

    monkeypatch.setattr(blobs, "namespaces", namespaces)
    monkeypatch.setattr(blob_gc.legal_holds, "namespaces_with_active_holds", held)
    monkeypatch.setattr(blob_gc, "sweep_namespace", sweep)
    monkeypatch.setattr(blob_gc.pass_context, "note_failure", lambda e, what: noted.append(what))

    assert asyncio.run(blob_gc._sweep_namespaces(60)) == (2, 2)
    assert swept == ["a", "b", "c"] and noted == [f"document_blob_gc: {ORG}/b"]
    assert positions.walked == walked and bool(positions.reads) == pg_on


def _bytes_ch(keys: list[tuple[str, str, str]], n: int) -> RecordingCH:
    last = max(keys) if keys else None
    return (
        RecordingCH()
        .on("count() AS n", [{"n": n, "last": last}])
        .on(
            "GROUP BY org, namespace, sha256",
            [{"org": o, "namespace": s, "sha": h} for o, s, h in keys],
        )
    )


def test_the_bytes_page_frees_only_keys_no_catalog_row_holds_by_its_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of the old keys, one whose catalog row holds its bytes here stays; one whose row
    names an object, one with no row and none Postgres cannot store but the last are
    unnamed. The next page starts after the page's last key read, while it was full."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    held, moved, gone, odd = [(ORG, NS, c * 64) for c in "abc"] + [(ORG, NS, "d\x00")]

    asked: list[list[tuple[str, str, str]]] = []

    async def located(keys: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], str]:
        asked.append(keys)
        return {held: "", moved: "s3://originals/k"}

    monkeypatch.setattr(pg_blobs, "located", located)
    ch = _bytes_ch([held, moved, gone, odd], 4)

    page = asyncio.run(blobs.unnamed_bytes(("", "", ""), 4, 60, ch=ch))

    assert page.unnamed == [moved, gone]
    assert asked == [[held, moved, gone, odd]]
    assert page.after == odd
    first = ch.calls[0]
    assert "location = ''" in first.sql and "SETTINGS max_threads = 1" in first.sql
    assert "FINAL" not in first.sql and "GROUP BY" not in first.sql
    assert ch.calls[1].params["age"] == 60 and ch.calls[1].params["z_sha256"] == "d\x00"

    short = asyncio.run(blobs.unnamed_bytes(("", "", ""), 5, 60, ch=_bytes_ch([gone], 1)))
    assert short.after is None
    empty = asyncio.run(blobs.unnamed_bytes(("", "", ""), 5, 60, ch=_bytes_ch([], 0)))
    assert empty == blobs.BytesPage([], None)


def test_freeing_bytes_rows_binds_keys_by_value_under_the_age_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(blobs, "chunks", lambda keys: [keys[:1], keys[1:]])
    ch = RecordingCH().on("AS cutoff_ms", [{"cutoff_ms": 9}])
    keys = [(ORG, NS, SHA), (ORG, NS, "b" * 64)]

    asyncio.run(blobs.free_bytes(keys, 60, ch=ch))

    deletes = ch.statements("DELETE FROM loom.document_blobs")
    assert [d.params["keys"] for d in deletes] == [keys[:1], keys[1:]]
    assert all("location = ''" in d.sql and d.params["cutoff_ms"] == 9 for d in deletes)
    asyncio.run(blobs.free_bytes([], 60, ch=ch))
    assert len(ch.statements("DELETE FROM")) == 2


class _Cursor:
    def __init__(self, value: str = "") -> None:
        self.value = value
        self.written: list[str] = []

    async def get_many(self, consumer: str, keys: list[Any]) -> list[Any]:
        assert consumer == sweep_cursors.BYTES_CURSOR and keys == [("", "", "", "")]
        return [type("Head", (), {"value": self.value})()] if self.value else []

    async def put(self, org: str, consumer: str, ns: str, scope: str, row: Any) -> None:
        assert (org, consumer, ns, scope) == ("", sweep_cursors.BYTES_CURSOR, "", "")
        self.value = row.value
        self.written.append(row.value)


def test_the_bytes_walk_spares_held_namespaces_and_keeps_its_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each page is freed but a held namespace's keys, the cursor (JSON, so a NUL a key
    holds is stored) is written after each page, and it goes back to the start at the end
    of the table."""
    cursor = _Cursor(json.dumps(["acme", "a", "\x00"]))
    monkeypatch.setattr(blob_gc.pg_cursors, "get_many", cursor.get_many)
    monkeypatch.setattr(blob_gc.pg_cursors, "put", cursor.put)
    pages = [
        blobs.BytesPage([(ORG, "held", SHA), (ORG, NS, SHA)], ("acme", "team", "z\x00")),
        blobs.BytesPage([(ORG, NS, "b" * 64)], None),
    ]
    starts: list[tuple[str, str, str]] = []
    freed: list[list[tuple[str, str, str]]] = []

    async def unnamed_bytes(after: Any, limit: int, age: int) -> blobs.BytesPage:
        starts.append(after)
        return pages[len(starts) - 1]

    async def free_bytes(keys: list[Any], age: int) -> None:
        freed.append(keys)

    async def held(org: str, names: list[str]) -> list[str]:
        return [n for n in names if n == "held"]

    monkeypatch.setattr(blobs, "unnamed_bytes", unnamed_bytes)
    monkeypatch.setattr(blobs, "free_bytes", free_bytes)
    monkeypatch.setattr(blob_gc.legal_holds, "namespaces_with_active_holds", held)

    assert asyncio.run(blob_gc._sweep_bytes(60)) == 2
    assert starts == [("acme", "a", "\x00"), ("acme", "team", "z\x00")]
    assert freed == [[(ORG, NS, SHA)], [(ORG, NS, "b" * 64)]]
    assert [json.loads(v) for v in cursor.written] == [["acme", "team", "z\x00"], ["", "", ""]]


def test_a_failed_bytes_page_is_the_pass_s_failure_and_keeps_the_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cursor = _Cursor()
    monkeypatch.setattr(blob_gc.pg_cursors, "get_many", cursor.get_many)
    monkeypatch.setattr(blob_gc.pg_cursors, "put", cursor.put)
    noted: list[str] = []

    async def unnamed_bytes(*_: Any) -> blobs.BytesPage:
        raise ConnectionError("ClickHouse is away")

    monkeypatch.setattr(blobs, "unnamed_bytes", unnamed_bytes)
    monkeypatch.setattr(blob_gc.pass_context, "note_failure", lambda e, what: noted.append(what))

    assert asyncio.run(blob_gc._sweep_bytes(60)) == 0
    assert noted == ["document_blob_gc: bytes walk"] and cursor.written == []


def test_a_bytes_page_whose_holds_cannot_be_read_stops_the_walk_where_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing of the page is freed and the cursor stays, so the next pass reads the page
    again, rather than leaving its keys to the next full walk."""
    cursor = _Cursor(json.dumps(["acme", "a", SHA]))
    monkeypatch.setattr(blob_gc.pg_cursors, "get_many", cursor.get_many)
    monkeypatch.setattr(blob_gc.pg_cursors, "put", cursor.put)
    freed: list[Any] = []
    noted: list[str] = []

    async def unnamed_bytes(*_: Any) -> blobs.BytesPage:
        return blobs.BytesPage([(ORG, NS, SHA)], (ORG, NS, SHA))

    async def free_bytes(keys: list[Any], age: int) -> None:
        freed.append(keys)

    async def unreadable(org: str, names: list[str]) -> list[str]:
        raise blob_gc.HoldsUnreadable("TimeoutError")

    monkeypatch.setattr(blobs, "unnamed_bytes", unnamed_bytes)
    monkeypatch.setattr(blobs, "free_bytes", free_bytes)
    monkeypatch.setattr(blob_gc.legal_holds, "namespaces_with_active_holds", unreadable)
    monkeypatch.setattr(blob_gc.pass_context, "note_failure", lambda e, what: noted.append(what))

    assert asyncio.run(blob_gc._sweep_bytes(60)) == 0
    assert freed == [] and cursor.written == []
    assert noted == ["document_blob_gc: bytes walk"]


def _run_step(step: mode_steps.Step, after: Any = None) -> tuple[list[Any], Any]:
    """One page of `step`: the rows its insert wrote and the cursor it left."""
    written: list[Any] = []

    async def go() -> Any:
        page = await step.page(after)
        await page.insert(written)
        return page.last

    return written, asyncio.run(go())


def test_the_catalog_copy_resumes_from_its_json_cursor_and_skips_unstorable_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = datetime(2026, 1, 1)
    rows = [
        {"org": ORG, "namespace": NS, "sha": SHA, "size": 3, "location": "", "written_at": at},
        {"org": ORG, "namespace": NS, "sha": "b\x00", "size": 1, "location": "", "written_at": at},
    ]
    asked: list[tuple[str, str, str]] = []

    async def catalog_page(after: Any, limit: int, **_: Any) -> blobs.KeyPage:
        asked.append(after)
        return blobs.KeyPage(rows, (ORG, NS, "b\x00"))

    async def copy_catalog(conn: list[Any], kept: list[Any]) -> int:
        conn.extend(kept)
        return len(kept)

    monkeypatch.setattr(blobs, "catalog_page", catalog_page)
    monkeypatch.setattr(pg_blobs, "copy_catalog", copy_catalog)
    step = blobs_boot.catalog_step(object(), Unfinished())

    written, last = _run_step(step)
    assert asked == [("", "", "")]
    assert written == [(ORG, NS, SHA, 3, "", datetime(2026, 1, 1, tzinfo=UTC))]
    assert json.loads(last) == [ORG, NS, "b\x00"]
    _run_step(step, last)
    assert asked[-1] == (ORG, NS, "b\x00")


def test_the_uploaders_copy_ends_when_its_table_does(monkeypatch: pytest.MonkeyPatch) -> None:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    row = {
        "org": ORG,
        "user_id": "ana",
        "namespace": NS,
        "sha": SHA,
        "location": "",
        "created_at": at,
    }

    async def uploads_page(after: Any, limit: int, **_: Any) -> blobs.KeyPage:
        assert after == ("", "", "", "")
        return blobs.KeyPage([row], None)

    async def copy_uploaders(conn: list[Any], kept: list[Any]) -> int:
        conn.extend(kept)
        return len(kept)

    monkeypatch.setattr(blobs, "uploads_page", uploads_page)
    monkeypatch.setattr(pg_blobs, "copy_uploaders", copy_uploaders)

    written, last = _run_step(blobs_boot.uploaders_step(object(), Unfinished()))
    assert written == [(ORG, "ana", NS, SHA, "", at)] and last is None


def test_the_first_boot_runs_both_copies_in_order() -> None:
    steps = list(boot.MODE_STEPS)
    at = steps.index("heads_copied:document_catalog")
    assert steps[at : at + 2] == [
        "heads_copied:document_catalog",
        "heads_copied:document_uploaders",
    ]
    assert originals_restore.CATALOG_STEP in boot.MODE_STEPS


def _reconcile_world(
    monkeypatch: pytest.MonkeyPatch, *, step_open: bool, keys: list[str], named: set[Any]
) -> None:
    monkeypatch.setattr(settings, "document_s3_bucket", BUCKET)
    monkeypatch.setattr(settings, "document_s3_prefix", "documents")

    async def open_steps(names: list[str]) -> list[str]:
        return names if step_open else []

    async def list_page(bucket: str, prefix: str, **_: Any) -> objects.Page:
        listed = [objects.Listed(k, datetime(2026, 1, 1, tzinfo=UTC)) for k in keys]
        return objects.Page(listed, False, datetime(2026, 1, 1, tzinfo=UTC))

    async def named_in_clickhouse(scopes: list[Any], ch: Any) -> tuple[set[str], set[Any]]:
        return set(), named & set(scopes)

    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    monkeypatch.setattr(objects, "list_page", list_page)
    monkeypatch.setattr(blobs, "named_in_clickhouse", named_in_clickhouse)


def test_a_restore_to_before_the_catalog_copy_refuses_while_a_moved_original_is_unheld(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An object of an original no ClickHouse row holds refuses the reconcile; one whose
    original a row still holds (a re-upload's replaced object) does not, nor a key that is
    not an original's."""
    moved = f"documents/{ORG}/{NS}/{SHA}/w1"
    replaced = f"documents/{ORG}/{NS}/{'b' * 64}/w2"
    _reconcile_world(
        monkeypatch,
        step_open=True,
        keys=[moved, replaced, "elsewhere/x"],
        named={(ORG, NS, "b" * 64)},
    )

    assert asyncio.run(originals_restore.unnamed_in_bucket(object())) == 1
    steps: list[Any] = []
    assert not asyncio.run(cli_restore._originals(object(), apply=True, steps=steps))
    assert "refused: the bucket holds 1 object(s)" in capsys.readouterr().err


def test_a_restore_after_the_catalog_copy_relinks_rows_whose_bytes_were_freed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A catalog row holding its bytes in ClickHouse whose bytes row is gone is switched
    to an object under its prefix; one whose bytes are still held, or with no object, is
    left; a dry run counts."""
    _reconcile_world(monkeypatch, step_open=False, keys=[], named=set())
    freed, kept, lost = (
        pg_blobs.Entry(c * 64, 3, "", 1_700_000_000_000 + i) for i, c in enumerate("abc")
    )

    async def held_page(after: Any, limit: int) -> list[Any]:
        return [(ORG, NS, e) for e in (freed, kept, lost)] if after == ("", "", "") else []

    async def bytes_held(keys: list[Any], **_: Any) -> set[Any]:
        return {(ORG, NS, kept.sha)}

    async def keys_under(bucket: str, prefix: str) -> list[str]:
        return [f"{prefix}w1", f"{prefix}w2"] if freed.sha in prefix else []

    switched: list[Any] = []

    async def switch_to(key: Any, version_ms: int, location: str) -> bool:
        switched.append((key, version_ms, location))
        return True

    monkeypatch.setattr(pg_blobs, "held_page", held_page)
    monkeypatch.setattr(blobs, "bytes_held", bytes_held)
    monkeypatch.setattr(objects, "keys_under", keys_under)
    monkeypatch.setattr(pg_blobs, "switch_to", switch_to)

    steps: list[Any] = []
    assert asyncio.run(cli_restore._originals(object(), apply=False, steps=steps))
    assert switched == [] and "catalog rows to relink to their moved originals: 1" in (
        capsys.readouterr().out
    )
    assert asyncio.run(cli_restore._originals(object(), apply=True, steps=steps))
    prefix = objects.original_prefix(ORG, NS, freed.sha)
    assert switched == [((ORG, NS, freed.sha), freed.version_ms, f"s3://{BUCKET}/{prefix}w2")]
    assert "catalog rows relinked to their moved originals: 1" in capsys.readouterr().out

    async def restamped(key: Any, version_ms: int, location: str) -> bool:
        return False  # a write restamped the row since the read: not switched

    monkeypatch.setattr(pg_blobs, "switch_to", restamped)
    assert asyncio.run(cli_restore._originals(object(), apply=True, steps=steps))
    assert "catalog rows relinked to their moved originals: 0" in capsys.readouterr().out


def test_a_restore_with_no_bucket_has_no_originals_step(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "document_s3_bucket", "")
    steps: list[Any] = []
    assert asyncio.run(cli_restore._originals(object(), apply=True, steps=steps))
    assert steps == []


def test_the_erasure_deletes_the_catalog_in_a_postgres_step_after_the_tombstone() -> None:
    """Right after `documents.tombstone`, which reads the catalog to delete the objects and
    the ClickHouse rows; a Postgres restore replays it alone."""
    assert "pg_document_catalog.delete" in PG_ONLY_STEPS
    for steps in (USER_STEPS, NAMESPACE_STEPS):
        names = [name for name, _ in steps]
        at = names.index("documents.tombstone")
        assert names[at + 1] == "pg_document_catalog.delete"
    for table in ("loom.document_catalog", "loom.document_uploaders"):
        assert steps_pg.PG_CENSUS[f"pg:{table}"] == "pg_document_catalog.delete"
        assert table in steps_pg.PG_IN_USE_TABLES
        assert authority_copy.TABLE_CLASSES[table.removeprefix("loom.")] == "empty by design"
        assert table in {b.table for b in org_scope.PG_ORG_BATCHES}
    assert "pg:loom.document_catalog" in steps_pg.PG_NAMESPACE_ONLY
    assert "pg:loom.document_uploaders" not in steps_pg.PG_NAMESPACE_ONLY


def test_the_users_catalog_step_erases_originals_first_beside_a_hold_and_none_without(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a run beside a legal hold, under each form of its filter, the user's catalog
    step first erases whole the originals its own read finds the user's to erase, then
    deletes their catalog rows and the upload records, and answers the rows of both. As
    a Postgres restore's replay runs it, with no hold filter or under the filter by
    address, whether its erasure waits on a held document or on none, it erases no
    original: ClickHouse then holds what the user wrote after the erasure, and the step
    deletes the Postgres rows alone."""
    from server.erasure.app import saga_steps

    ran: list[str] = []

    async def erase(org: str, user_id: str) -> int:
        ran.append("erase the originals")
        return 2

    async def own(org: str, user_id: str) -> list[tuple[str, str]]:
        ran.append("read the own originals")
        return [("held", SHA)]

    async def delete(org: str, user_id: str, originals: list[tuple[str, str]]) -> int:
        ran.append("delete the catalog rows and upload records")
        assert originals == [("held", SHA)]
        return 3

    monkeypatch.setattr(saga_steps.memory_steps, "erase_blobs_by_user", erase)
    monkeypatch.setattr(saga_steps.memory_steps, "own_uploaded_originals", own)
    monkeypatch.setattr(saga_steps.pg_steps, "delete_pg_document_catalog_by_user", delete)
    step = dict(USER_STEPS)["pg_document_catalog.delete"]
    rows = ["read the own originals", "delete the catalog rows and upload records"]

    held = HeldScope(
        namespaces=("held",),
        docs=(("held", "doc://a", ""),),
        doc_keys=(1,),
        blobs=(("held", SHA),),
    )
    for replayed in (None, held.by_address({("held", "doc://a")}), held.by_address(set())):
        ran.clear()
        with mutations.doc_filter_scope(replayed):
            assert asyncio.run(step("o", "u")) == 3
        assert ran == rows

    page = include(ch_params.chunks, [], [], [], [("held", SHA)])
    for f in (HELD.exclusion(ch_params.chunks), HELD.outside(), page):
        ran.clear()
        with mutations.doc_filter_scope(f):
            assert asyncio.run(step("o", "u")) == 5
        assert ran == ["erase the originals", *rows]


def test_the_hold_filter_keeps_a_held_namespace_s_originals_but_the_erasable_ones() -> None:
    from server.erasure.domain.held_scope import DocFilter

    exclude = DocFilter(mode="exclude", namespaces=("held",), blobs=((("held", SHA),),))
    sql, args = steps_pg._pg_blob_filter(exclude, 3)
    assert sql == (
        " AND (NOT (namespace = ANY($5::text[])) OR (namespace, sha256) IN "
        "(SELECT * FROM unnest($3::text[], $4::text[])))"
    )
    assert args == [["held"], [SHA], ["held"]]
    outside = DocFilter(mode="outside", namespaces=("held",))
    assert steps_pg._pg_blob_filter(outside, 3) == (
        " AND NOT (namespace = ANY($3::text[]))",
        [["held"]],
    )
    assert steps_pg._pg_blob_filter(None, 3) == ("", [])


# The condition that leaves out the upload records of the originals a held document names.
NOT_HELD_ORIGINALS = (
    " AND NOT EXISTS (SELECT 1 FROM unnest($3::text[], $4::text[]) AS h(ns, sha)"
    " WHERE h.ns = namespace AND h.sha = sha256)"
)
# A scope with one held namespace whose held document names one original, and no erasable
# original: what a step reads once the user's other originals are erased.
HELD = HeldScope(namespaces=("held",), blobs=(("held", SHA),))


class _Session:
    """A dedicated Postgres session that records each statement: a count answers 0, a
    delete no row, and a read its scripted rows, matched by the start of its SQL."""

    def __init__(self, rows: dict[str, list[Any]] | None = None) -> None:
        self.rows = rows or {}
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    async def fetch(self, sql: str, *args: Any, **_: Any) -> list[Any]:
        self.sent.append((sql, args))
        for start, rows in self.rows.items():
            if sql.startswith(start):
                return rows
        raise AssertionError(f"unscripted read: {sql}")

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.sent.append((sql, args))
        return 0

    async def execute(self, sql: str, *args: Any, **_: Any) -> str:
        self.sent.append((sql, args))
        return "DELETE 0"

    def on(self, table: str, verb: str) -> list[tuple[str, tuple[Any, ...]]]:
        return [(sql, args) for sql, args in self.sent if sql.startswith(f"{verb} {table} ")]


def _route(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    """Every dedicated session is `session`, and ClickHouse holds every report."""

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Session]:
        yield session

    async def held_reports(org: str, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        return set(pairs)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg, "_held_reports", held_reports)


def test_a_users_upload_records_go_beside_a_hold_but_those_of_the_held_originals() -> None:
    """Under `exclude` a user's upload records are filtered by the originals the held
    documents name, with no namespace list. Under `outside` the records of the held
    namespaces stay, each for the page of originals that erases its original; a filter
    that keeps to what it names takes the records of its originals, a page of originals
    with no document among them, and no filter takes every record."""
    exclude = HELD.exclusion(ch_params.chunks)
    assert exclude is not None and exclude.blobs == ()
    assert steps_pg._pg_upload_filter(exclude, 3) == (NOT_HELD_ORIGINALS, [["held"], [SHA]])
    # A replay's filter by address is of that form, and keeps the same records.
    assert steps_pg._pg_upload_filter(HELD.by_address(set()), 3) == (
        NOT_HELD_ORIGINALS,
        [["held"], [SHA]],
    )
    assert steps_pg._pg_upload_filter(HELD.outside(), 3) == (
        " AND NOT (namespace = ANY($3::text[]))",
        [["held"]],
    )
    page = include(ch_params.chunks, [("held", "doc://a")], [1], [2], [("held", SHA)])
    originals = include(ch_params.chunks, [], [], [], [("held", SHA)])
    for taken in (page, originals):
        assert steps_pg._pg_upload_filter(taken, 3) == steps_pg._pg_blob_filter(taken, 3)
        assert steps_pg._pg_upload_filter(taken, 3)[1] == [["held"], [SHA]]
    assert steps_pg._pg_upload_filter(None, 3) == ("", [])


@pytest.mark.parametrize(
    ("scope", "held"),
    [
        (HELD, [["held"], [SHA]]),
        # A held namespace none of whose held documents names an original.
        (HeldScope(namespaces=("held",)), [[], []]),
    ],
    ids=["a held original", "no held original"],
)
def test_the_users_catalog_step_keeps_no_upload_record_by_namespace(
    monkeypatch: pytest.MonkeyPatch, scope: HeldScope, held: list[list[str]]
) -> None:
    """Beside a hold whose lists fit one filter the user's step sends one paged delete of
    their upload records, which leaves out the originals the held documents name and names
    no namespace: a record of an original the erasure erased goes in a held namespace too.
    With no held original it binds two empty lists, so every record of the user's goes."""
    session = _Session()
    _route(monkeypatch, session)
    f = scope.exclusion(ch_params.chunks)
    assert f is not None and f.mode == "exclude"

    with mutations.doc_filter_scope(f):
        assert asyncio.run(steps_pg.delete_pg_document_catalog_by_user("o", "u", [])) == 0

    [(sql, args)] = session.on("loom.document_uploaders", "DELETE FROM")
    assert "namespace = ANY(" not in sql
    assert sql == (
        "DELETE FROM loom.document_uploaders WHERE ctid = ANY(ARRAY(SELECT ctid FROM "
        f"loom.document_uploaders WHERE org = $1 AND user_id = $2{NOT_HELD_ORIGINALS} LIMIT $5))"
    )
    assert args == ("o", "u", *held, settings.pg_erasure_page_rows)


def test_past_one_filter_the_users_catalog_step_leaves_the_held_namespaces_records_to_the_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past one filter the run outside the held namespaces deletes the user's upload
    records of the other namespaces alone, and binds no list of originals. A page of the
    user's erasable originals then deletes the records of its own, so a record is stored
    while its page finds the original by it."""
    delete = (
        "DELETE FROM loom.document_uploaders WHERE ctid = ANY(ARRAY(SELECT ctid FROM "
        "loom.document_uploaders WHERE org = $1 AND user_id = $2{kept} LIMIT ${limit}))"
    )
    page = include(ch_params.chunks, [], [], [], [("held", SHA)])
    assert page is not None
    sent = []
    for f in (HELD.outside(), page):
        session = _Session()
        _route(monkeypatch, session)
        with mutations.doc_filter_scope(f):
            assert asyncio.run(steps_pg.delete_pg_document_catalog_by_user("o", "u", [])) == 0
        sent += session.on("loom.document_uploaders", "DELETE FROM")
    rows = settings.pg_erasure_page_rows
    assert sent == [
        (
            delete.format(kept=" AND NOT (namespace = ANY($3::text[]))", limit=4),
            ("o", "u", ["held"], rows),
        ),
        (
            delete.format(
                kept=" AND (namespace, sha256) IN (SELECT * FROM unnest($3::text[], $4::text[]))",
                limit=5,
            ),
            ("o", "u", ["held"], [SHA], rows),
        ),
    ]


def test_a_user_census_counts_a_held_namespaces_upload_records_but_the_held_originals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user scope's count of upload records carries the step's condition and no
    namespace list, so it counts a record the step would delete in a held namespace too;
    a namespace scope's count leaves the held namespaces out but for the rows its own
    step deletes there, an upload record with no catalog row among them."""
    by_namespace = (
        " AND (NOT (namespace = ANY($3::text[])) OR (namespace, sha256) IN "
        f"(SELECT * FROM unnest($4::text[], $5::text[])) OR {NO_CATALOG_ROW})"
    )
    count = "SELECT count(*) FROM loom.document_uploaders WHERE org = $1 AND "

    def counted(scope_type: str, scope: Any, **held: Any) -> list[tuple[str, tuple[Any, ...]]]:
        session = _Session(
            {
                steps_pg._REPORT_DRAFTS: [],
                steps_pg._PERSON_PAGE: [],
                # A namespace's thread heads are counted under its thread lock.
                "SELECT DISTINCT hashtextextended": [{"k": 1}],
            }
        )
        _route(monkeypatch, session)
        asyncio.run(steps_pg.pg_residue("o", scope_type, scope, held_namespaces=["held"], **held))
        return session.on("loom.document_uploaders", "SELECT count(*) FROM")

    # With no held original named, every record of the user's counts.
    assert counted("user_id", "u") == [
        (count + "user_id = $2" + NOT_HELD_ORIGINALS, ("o", "u", [], []))
    ]
    assert counted("user_id", "u", held_originals=[("held", SHA)]) == [
        (count + "user_id = $2" + NOT_HELD_ORIGINALS, ("o", "u", ["held"], [SHA]))
    ]
    assert counted("namespace", ["held", "open"], held_originals=[("held", SHA)]) == [
        (
            count + "namespace = ANY($2::text[])" + by_namespace,
            ("o", ["held", "open"], ["held"], [], []),
        )
    ]


def test_the_steps_session_plans_the_condition_with_its_list_and_a_census_is_sent_no_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step's session plans each execution with its bound values: the setting is its
    first statement, before the first page of the delete. A plan made without the values
    takes the list of held originals for ten rows. A census sends the count once, on a
    session of its own, where the default plans it with its values: its session is sent
    no setting in either scope, so its other statements keep the plans they are written
    for."""
    planned = "SET plan_cache_mode = force_custom_plan"

    def census(scope_type: str, scope: Any) -> list[str]:
        session = _Session(
            {
                steps_pg._REPORT_DRAFTS: [],
                steps_pg._PERSON_PAGE: [],
                "SELECT DISTINCT hashtextextended": [{"k": 1}],
            }
        )
        _route(monkeypatch, session)
        asyncio.run(
            steps_pg.pg_residue(
                "o", scope_type, scope, held_namespaces=["held"], held_originals=[("held", SHA)]
            )
        )
        return [sql for sql, _ in session.sent]

    step = _Session()
    _route(monkeypatch, step)
    with mutations.doc_filter_scope(HELD.exclusion(ch_params.chunks)):
        asyncio.run(steps_pg.delete_pg_document_catalog_by_user("o", "u", []))
    sent = [sql for sql, _ in step.sent]
    assert sent[0] == planned
    assert sent[1].startswith("DELETE FROM loom.document_uploaders ")
    assert NOT_HELD_ORIGINALS in sent[1]

    sent = census("user_id", "u")
    [count] = [sql for sql in sent if NOT_HELD_ORIGINALS in sql]
    assert count.startswith("SELECT count(*) FROM loom.document_uploaders ")
    assert planned not in sent
    assert planned not in census("namespace", ["held", "open"])


def test_a_user_s_postgres_upload_records_are_read_beside_loom_blob_uploads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the user's upload records are bound as a branch of their own: the
    loom.blob_uploads branch stays, so a ClickHouse restore's replay of the tombstone still
    finds an original only a restored record names."""
    from server.erasure.store import steps_memory

    monkeypatch.setattr(pg, "enabled", lambda: True)
    unbound, _ = steps_memory._users_own_originals()
    sql, params = steps_memory._users_own_originals([(NS, SHA)])
    assert "FROM loom.blob_uploads" in sql and params["uploads"] == [(NS, SHA)]
    assert sql == unbound.replace(
        " UNION ALL SELECT namespace, blob_path",
        steps_memory._BOUND_UPLOADS + " UNION ALL SELECT namespace, blob_path",
        1,
    )


def test_under_postgres_a_late_row_naming_a_deleted_object_goes_from_the_catalog_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a bucket, the rows naming an object the user step deleted go from the catalog
    after ClickHouse's; with none deleted, Postgres is sent nothing."""
    from server.erasure.store import steps_memory

    monkeypatch.setattr(pg, "enabled", lambda: True)
    calls: list[tuple[str, list[Any], list[str]]] = []

    async def naming(org: str, pairs: list[Any], gone: list[str]) -> int:
        calls.append((org, pairs, gone))
        return 1

    monkeypatch.setattr(steps_pg, "delete_catalog_rows_naming", naming)
    ch = RecordingCH().on("SELECT count() AS n FROM loom.document_blobs", [{"n": 0}])
    gone = [f"s3://{BUCKET}/k"]

    assert asyncio.run(steps_memory._delete_rows_naming(ORG, [(NS, SHA)], gone, ch)) == 1
    assert calls == [(ORG, [(NS, SHA)], gone)]
    assert asyncio.run(steps_memory._delete_rows_naming(ORG, [(NS, SHA)], [], ch)) == 0
    assert len(calls) == 1


def test_a_users_upload_records_are_read_for_the_namespaces_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `namespaces` a user's upload records are read for those alone, by the key
    prefix (org, user_id, namespace), the names Postgres cannot store left out; without,
    for every namespace."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [{"namespace": NS, "sha256": SHA}]

    monkeypatch.setattr(pg, "fetch", fetch)
    every = (
        "SELECT DISTINCT namespace, sha256 FROM loom.document_uploaders "
        "WHERE org = $1 AND user_id = $2"
    )
    assert asyncio.run(steps_pg.uploaded_by(ORG, "ana", namespaces=[NS, "no\x00name"])) == [
        (NS, SHA)
    ]
    assert asyncio.run(steps_pg.uploaded_by(ORG, "ana")) == [(NS, SHA)]
    assert sent == [
        (every + " AND namespace = ANY($3::text[])", (ORG, "ana", [NS])),
        (every, (ORG, "ana")),
    ]


# ---- A namespace's catalog step beside a legal hold ----

OTHER = "b" * 64
LOCATED, LISTED = "c" * 64, "d" * 64
PAGE_READ = (
    "SELECT sha256, location, starts_with(location, $5) AND "
    "cardinality(string_to_array(substr(location, length($5) + 1), '/')) = 4 AS under_root "
    "FROM loom.document_catalog WHERE org = $1 AND namespace = $2 AND sha256 > $3 "
    "ORDER BY sha256 LIMIT $4"
)
DELETE_AS_READ = (
    "DELETE FROM loom.document_catalog WHERE org = $1 AND namespace = $2 AND "
    "(sha256, location) IN (SELECT * FROM unnest($3::text[], $4::text[]))"
)
NO_CATALOG_ROW = (
    "NOT EXISTS (SELECT 1 FROM loom.document_catalog c WHERE c.org = "
    "loom.document_uploaders.org AND c.namespace = loom.document_uploaders.namespace "
    "AND c.sha256 = loom.document_uploaders.sha256)"
)


def _object(namespace: str, sha: str, write: str = "w1") -> str:
    """Where a write of the original is stored, in Loom's layout under the bucket."""
    return objects.Location(BUCKET, objects.original_prefix("o", namespace, sha) + write).uri()


class _Catalog:
    """Postgres as a namespace's walk meets it: each namespace's catalog rows (hash,
    location), read a page at a time in hash order and deleted as read, with every
    statement recorded."""

    def __init__(self, rows: dict[str, list[tuple[str, str]]]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        assert sql == PAGE_READ
        _, namespace, after, limit, root = args
        page = sorted(r for r in self.rows.get(namespace, []) if r[0] > after)[:limit]
        return [
            {
                "sha256": sha,
                "location": at,
                "under_root": at.startswith(root) and len(at[len(root) :].split("/")) == 4,
            }
            for sha, at in page
        ]

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        assert sql == DELETE_AS_READ
        _, namespace, shas, locations = args
        doomed = set(zip(shas, locations, strict=True))
        kept = [r for r in self.rows[namespace] if r not in doomed]
        deleted, self.rows[namespace] = len(self.rows[namespace]) - len(kept), kept
        return f"DELETE {deleted}"

    def deletes(self) -> list[tuple[Any, ...]]:
        return [args for sql, args in self.sent if sql == DELETE_AS_READ]

    def read(self) -> list[str]:
        """The namespace of each page read."""
        return [args[1] for sql, args in self.sent if sql == PAGE_READ]


def _walk_world(
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[str, list[tuple[str, str]]],
    *,
    listed: dict[str, list[str]] | None = None,
    bucket: str = BUCKET,
) -> tuple[_Catalog, list[str]]:
    """The Postgres authority with `rows` as the catalog and a bucket whose listing of a
    prefix answers `listed`'s keys, or fails with no `listed`. Returns the catalog and
    the prefixes listed."""
    catalog, prefixes = _Catalog(rows), []

    async def keys_under(_bucket: str, prefix: str) -> list[str]:
        prefixes.append(prefix)
        if listed is None:
            raise objects.ObjectStoreError("refused", operation="list")
        return listed.get(prefix, [])

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", catalog.fetch)
    monkeypatch.setattr(pg, "execute", catalog.execute)
    monkeypatch.setattr(settings, "document_s3_bucket", bucket)
    monkeypatch.setattr(objects, "keys_under", keys_under)
    return catalog, prefixes


def _bytes_held(*shas: str) -> RecordingCH:
    """ClickHouse holding a bytes row of each of `shas`, and of no other original."""

    def no_row(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"sha": sha} for sha in params["shas"] if sha not in shas]

    return RecordingCH().on("FROM loom.document_blobs", no_row)


def test_a_namespaces_catalog_step_deletes_beside_a_hold_the_rows_whose_bytes_are_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a held namespace the walk deletes the catalog row of an original with no bytes
    row in ClickHouse, and of one whose object its prefix does not list. A row whose
    bytes row stands, and one whose object is listed, stay. Each delete is bound to the
    org, the namespace and the hashes, and guarded by the location the page read. A
    namespace of the scope with no hold is not read."""
    gone_object, kept_object = _object("held", LOCATED), _object("held", LISTED)
    rows = {
        "held": [(SHA, ""), (OTHER, ""), (LOCATED, gone_object), (LISTED, kept_object)],
        "open": [(SHA, "")],
    }
    listed = {
        objects.original_prefix("o", "held", LISTED): [objects.Location.parse(kept_object).key],
        # Another write of the same bytes: not the object the row names.
        objects.original_prefix("o", "held", LOCATED): [
            objects.Location.parse(_object("held", LOCATED, "w2")).key
        ],
    }
    catalog, prefixes = _walk_world(monkeypatch, rows, listed=listed)
    ch = _bytes_held(SHA)

    with mutations.doc_filter_scope(HELD.exclusion(ch_params.chunks)):
        deleted = asyncio.run(
            steps_memory.delete_catalog_rows_without_bytes("o", ["held", "open"], ch=ch)
        )

    assert deleted == 2
    assert catalog.deletes() == [("o", "held", [OTHER, LOCATED], ["", gone_object])]
    assert catalog.rows == {"held": [(SHA, ""), (LISTED, kept_object)], "open": [(SHA, "")]}
    assert catalog.read() == ["held"]
    assert sorted(prefixes) == sorted(listed)
    [read] = ch.calls
    assert read.sql == steps_memory._NO_BYTES_ROW
    assert read.params == {
        "org": "o",
        "ns": "held",
        "shas": [SHA, OTHER],
        "first": SHA,
        "last": OTHER,
    }


@pytest.mark.parametrize(
    ("mode", "walked"),
    [("exclude", ["held"]), ("by address", ["held"]), ("outside", ["held"]), ("include", [])],
)
def test_a_namespaces_walk_runs_once_per_held_namespace_and_not_in_a_page_of_originals(
    monkeypatch: pytest.MonkeyPatch, mode: str, walked: list[str]
) -> None:
    """The walk runs in the step's single run under one filter, in a replay's run under
    the filter by address, and past one filter in the run outside the held namespaces.
    A run that keeps to a page of originals walks nothing, and neither does a run with
    no hold."""
    filters = {
        "exclude": HELD.exclusion(ch_params.chunks),
        "by address": HELD.by_address(set()),
        "outside": HELD.outside(),
        "include": include(ch_params.chunks, [], [], [], [("held", SHA)]),
    }
    catalog, _ = _walk_world(monkeypatch, {"held": [(OTHER, "")], "open": [(OTHER, "")]})

    def run() -> int:
        return asyncio.run(
            steps_memory.delete_catalog_rows_without_bytes("o", ["held", "open"], ch=_bytes_held())
        )

    with mutations.doc_filter_scope(filters[mode]):
        assert run() == len(walked)
    assert catalog.read() == walked
    assert run() == 0  # with no hold
    assert catalog.read() == walked


@pytest.mark.parametrize("bucket", [BUCKET, ""], ids=["another bucket and prefix", "no bucket"])
def test_a_row_naming_an_object_the_walk_cannot_list_is_kept_and_not_counted(
    monkeypatch: pytest.MonkeyPatch, bucket: str
) -> None:
    """A catalog row naming an object in another bucket, under another prefix or deeper
    than Loom lays a key out, and any located row with no bucket configured: its prefix
    is not listed and the walk answers nothing, so the step keeps it and the census
    does not count it."""
    elsewhere = [
        (SHA, f"s3://former/{settings.document_s3_prefix}/o/held/{SHA}/w1"),
        (OTHER, f"s3://{BUCKET}/former/o/held/{OTHER}/w1"),
        (LOCATED, _object("held", LOCATED) + "/part"),
    ]
    if not bucket:
        elsewhere.append((LISTED, _object("held", LISTED)))
    catalog, prefixes = _walk_world(monkeypatch, {"held": elsewhere}, listed={}, bucket=bucket)

    async def walked() -> list[Any]:
        ch = RecordingCH()
        return [
            page async for page in steps_memory.catalog_rows_without_bytes("o", ["held"], ch=ch)
        ]

    assert asyncio.run(walked()) == []
    assert prefixes == [] and catalog.deletes() == []


def test_a_listing_that_fails_fails_the_step_and_deletes_nothing_of_its_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page holds a row with no bytes row and a row whose prefix cannot be listed:
    the step raises, and the first row stays for the run that reads the page again."""
    rows = {"held": [(OTHER, ""), (LOCATED, _object("held", LOCATED))]}
    catalog, prefixes = _walk_world(monkeypatch, rows, listed=None)

    with (
        mutations.doc_filter_scope(HELD.exclusion(ch_params.chunks)),
        pytest.raises(objects.ObjectStoreError),
    ):
        asyncio.run(steps_memory.delete_catalog_rows_without_bytes("o", "held", ch=_bytes_held()))

    assert prefixes == [objects.original_prefix("o", "held", LOCATED)]
    assert catalog.deletes() == []
    assert len(catalog.rows["held"]) == 2


def test_the_walk_reads_a_namespace_in_pages_and_deletes_each_page_before_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three rows with no bytes, a page of two rows: the walk reads past the last hash
    of each page, and the rows of the first page are deleted before the second is read."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 2)
    catalog, _ = _walk_world(monkeypatch, {"held": [(SHA, ""), (OTHER, ""), (LOCATED, "")]})

    with mutations.doc_filter_scope(HELD.outside()):
        assert (
            asyncio.run(
                steps_memory.delete_catalog_rows_without_bytes("o", "held", ch=_bytes_held())
            )
            == 3
        )

    root = objects.Location(BUCKET, objects.root_prefix()).uri()
    assert catalog.sent == [
        (PAGE_READ, ("o", "held", "", 2, root)),
        (DELETE_AS_READ, ("o", "held", [SHA, OTHER], ["", ""])),
        (PAGE_READ, ("o", "held", OTHER, 2, root)),
        (DELETE_AS_READ, ("o", "held", [LOCATED], [""])),
    ]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_read_of_missing_bytes_answers_a_hash_with_no_bytes_row_in_its_namespace() -> None:
    """Run on the table: of a page's hashes it answers the one no row holds, the one
    whose only row names an object, and the one only another namespace or org holds
    the bytes of; not the one with a bytes row."""
    insert = (
        "INSERT INTO loom.document_blobs (org, namespace, sha256, data, size, location) VALUES "
        f"('o', 'held', '{SHA}', 'x', 1, ''), "
        f"('o', 'held', '{LOCATED}', '', 1, 's3://b/k'), "
        f"('o', 'open', '{LISTED}', 'x', 1, ''), "
        f"('p', 'held', '{LISTED}', 'x', 1, '')"
    )
    shas = [SHA, OTHER, LOCATED, LISTED]
    rows = clickhouse_local.run(
        [clickhouse_local.ddl("document_blobs"), insert],
        steps_memory._NO_BYTES_ROW,
        {"org": "o", "ns": "held", "shas": shas, "first": shas[0], "last": shas[-1]},
    )
    assert sorted(r["sha"] for r in rows) == [OTHER, LOCATED, LISTED]


@pytest.mark.parametrize(
    ("mode", "held"),
    [("exclude", ["held"]), ("by address", ["held"]), ("outside", ["held"]), ("include", None)],
)
def test_a_namespaces_catalog_step_deletes_a_held_namespaces_upload_records_with_no_catalog_row(
    monkeypatch: pytest.MonkeyPatch, mode: str, held: list[str] | None
) -> None:
    """Beside a hold the step sends, after its two paged deletes under the hold filter,
    one paged delete of the upload records whose original has no catalog row, bound to
    the org and the held namespaces of the scope alone. A run that keeps to a page of
    originals sends the two deletes it always sent, and so does a run with no hold."""
    filters = {
        "exclude": HELD.exclusion(ch_params.chunks),
        "by address": HELD.by_address(set()),
        "outside": HELD.outside(),
        "include": include(ch_params.chunks, [], [], [], [("held", SHA)]),
    }
    monkeypatch.setattr(pg_cursors, "delete_namespaces", _no_op)
    monkeypatch.setattr(steps_pg, "_mark_step", _no_op)
    rows = settings.pg_erasure_page_rows
    paged = "DELETE FROM {t} WHERE ctid = ANY(ARRAY(SELECT ctid FROM {t} WHERE {where} LIMIT ${n}))"
    scope = "org = $1 AND namespace = ANY($2::text[])"

    def sent(f: Any) -> list[tuple[str, tuple[Any, ...]]]:
        session = _Session()
        _route(monkeypatch, session)
        with mutations.doc_filter_scope(f):
            asyncio.run(steps_pg.delete_pg_document_catalog_by_namespace("o", ["held", "open"]))
        return session.sent

    kept, kept_args = steps_pg._pg_blob_filter(filters[mode], 3)
    always = [
        (paged.format(t=table, where=scope + kept, n=3 + len(kept_args)), ("o", ["held", "open"]))
        for table in ("loom.document_catalog", "loom.document_uploaders")
    ]
    beside = [(sql, args[:2]) for sql, args in sent(filters[mode])]
    orphans = paged.format(t="loom.document_uploaders", where=f"{scope} AND {NO_CATALOG_ROW}", n=3)
    assert beside == always + ([(orphans, ("o", held))] if held else [])
    if held:
        assert sent(filters[mode])[-1][1] == ("o", held, rows)
    unheld = paged.format(t="{t}", where=scope, n=3)
    assert sent(None) == [
        (unheld.format(t=table), ("o", ["held", "open"], rows))
        for table in ("loom.document_catalog", "loom.document_uploaders")
    ]


async def _no_op(*_: Any, **__: Any) -> None:
    return None


def test_a_namespace_census_counts_in_a_held_namespace_the_rows_its_step_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace scope's count of each table of originals takes the rows outside the
    held namespaces and, inside them, the rows of the originals whose bytes are gone;
    the count of upload records also takes those whose original has no catalog row.
    With no original gone it binds two empty lists."""
    session = _Session({"SELECT DISTINCT hashtextextended": [{"k": 1}]})
    _route(monkeypatch, session)
    gone = " OR (namespace, sha256) IN (SELECT * FROM unnest($4::text[], $5::text[]))"
    scope = " WHERE org = $1 AND namespace = ANY($2::text[]) AND (NOT (namespace = ANY($3::text[]))"

    def counted(**held: Any) -> list[tuple[str, tuple[Any, ...]]]:
        session.sent.clear()
        asyncio.run(
            steps_pg.pg_residue(
                "o", "namespace", ["held", "open"], held_namespaces=["held"], **held
            )
        )
        return [
            found
            for table in ("loom.document_catalog", "loom.document_uploaders")
            for found in session.on(table, "SELECT count(*) FROM")
        ]

    statements = [
        "SELECT count(*) FROM loom.document_catalog" + scope + gone + ")",
        "SELECT count(*) FROM loom.document_uploaders" + scope + gone + f" OR {NO_CATALOG_ROW})",
    ]
    args = ("o", ["held", "open"], ["held"])
    assert counted(gone_originals=[("held", OTHER)]) == [
        (sql, (*args, ["held"], [OTHER])) for sql in statements
    ]
    assert counted() == [(sql, (*args, [], [])) for sql in statements]


def test_the_census_hands_a_namespace_scope_the_originals_its_steps_walk_finds_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The census reads the gone originals of a namespace scope's held namespaces by the
    walk the step deletes by, and runs no walk for a user's scope or with no held
    namespace."""
    from server.erasure.store import census

    walked: list[tuple[str, list[str]]] = []

    async def walk(org: str, namespaces: list[str], *, ch: Any) -> AsyncIterator[Any]:
        walked.append((org, list(namespaces)))
        yield "held", [(OTHER, ""), (LOCATED, _object("held", LOCATED))]

    monkeypatch.setattr(census, "catalog_rows_without_bytes", walk)

    def gone(scope_type: str, held: list[str]) -> list[tuple[str, str]]:
        return asyncio.run(census._gone_originals("o", scope_type, held, ch=None))

    assert gone("namespace", ["held"]) == [("held", OTHER), ("held", LOCATED)]
    assert gone("user_id", ["held"]) == [] and gone("namespace", []) == []
    assert walked == [("o", ["held"])]


def test_a_namespaces_catalog_step_walks_the_held_namespaces_before_its_postgres_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step first deletes the catalog rows whose bytes are gone, then runs the
    Postgres deletes, which take the upload records those rows leave with no catalog
    row and mark the step; it answers the rows of both."""
    from server.erasure.app import saga_steps

    ran: list[str] = []

    async def walk(org: str, namespace: Any) -> int:
        ran.append("delete the catalog rows whose bytes are gone")
        return 2

    async def delete(org: str, namespace: Any) -> int:
        ran.append("delete the Postgres rows and mark the step")
        return 3

    monkeypatch.setattr(saga_steps.memory_steps, "delete_catalog_rows_without_bytes", walk)
    monkeypatch.setattr(saga_steps.pg_steps, "delete_pg_document_catalog_by_namespace", delete)

    assert asyncio.run(dict(NAMESPACE_STEPS)["pg_document_catalog.delete"]("o", ["held"])) == 5
    assert ran == [
        "delete the catalog rows whose bytes are gone",
        "delete the Postgres rows and mark the step",
    ]
