"""Knowledge writes against an org's documents limit and the chunk cap: a write that adds
a live source past the limit, or a source past `knowledge_ingest_max_chunks`, is refused
before anything is embedded or stored; a new version of a live source adds none, and a
delete makes room once its tombstone is in."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import org_quota, pg
from server.core.errors import QuotaExceededError, ValidationError
from server.knowledge.app import ingest_run, restore
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import access_list
from server.knowledge.domain.document_gate import NO_NEW_TEXT
from server.knowledge.store import documents as documents_repo
from server.settings import settings
from tests.unit.document_admission import admitting
from tests.unit.test_bulk_add_replace import _entry, _load, _Store
from tests.unit.test_knowledge_source_sync import DOCS, _file, _source

# The real funnel: `_Store` replaces it with its own.
real_insert_many = documents_repo.insert_many


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    org_quota.reset()
    store = _Store(monkeypatch)  # the ClickHouse authority

    async def publish(rows: list[Any], *, retire_older: Any = frozenset(), ch: Any = None) -> None:
        await store.insert_many(
            rows, admission=NO_NEW_TEXT, over={}, sources_added=0, retire_older=retire_older
        )

    # The real insert, its statement into the in-memory store.
    monkeypatch.setattr(documents_repo, "insert_many", real_insert_many)
    monkeypatch.setattr(documents_repo, "publish", publish)
    monkeypatch.setattr(settings, "org_default_max_documents", 2)
    yield store
    org_quota.reset()


def test_a_load_past_the_limit_is_refused_before_it_is_embedded(store: _Store) -> None:
    _load(_entry("doc-a"), replace=False)
    embedded = len(store.embedder.texts)
    with pytest.raises(QuotaExceededError) as e:
        _load(_entry("doc-b"), _entry("doc-c"), replace=False)
    assert e.value.extra == {
        "unit": "documents",
        "limit": 2,
        "usage": 1,
        "adding": 2,
        "measured_at": None,
    }
    assert len(store.embedder.texts) == embedded and store.document_inserts == 1
    # A new version of a live source and one new source fit.
    _load(_entry("doc-a", content="second text"), _entry("doc-b"), replace=False)
    assert org_quota.usage("o", org_quota.DOCUMENTS) == 2


def test_one_entry_past_the_chunk_cap_refuses_the_load_before_any_is_embedded(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_chunk_size", 100)
    monkeypatch.setattr(settings, "knowledge_chunk_stride", 100)
    monkeypatch.setattr(settings, "knowledge_ingest_max_chunks", 2)
    with pytest.raises(ValidationError) as e:
        _load(_entry("doc-a"), _entry("doc-b", content="word " * 200), replace=False)
    assert e.value.extra["reason"] == "too_large" and e.value.extra["limit"] == 2
    assert e.value.message.startswith("entries[1] (doc-b) makes ")
    assert store.embedder.texts == [] and store.document_inserts == 0


class _CH:
    def __init__(self) -> None:
        self.inserted: list[dict[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserted.extend(rows)


def _row(uri: str, *, deleted: bool = False) -> documents_repo.DocumentInsertRow:
    row = {
        "org": "o",
        "namespace": "n",
        "source_uri": uri,
        "version": 2,
        "superseded_at": datetime(2026, 1, 1) if deleted else None,
        "content_sha256": f"sha-{uri}",
    }
    return row  # type: ignore[return-value]


@pytest.fixture
def funnel(monkeypatch: pytest.MonkeyPatch) -> _CH:
    """The real documents insert under the ClickHouse authority, on a stub client."""
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "org_default_max_documents", 1)
    yield _CH()
    org_quota.reset()


async def _insert(funnel: Any, row: Any, **kw: Any) -> None:
    """The real insert of one row the suites hold nothing against."""
    await documents_repo.insert_many([row], admission=admitting(row), ch=funnel, **kw)


@pytest.mark.asyncio
async def test_the_insert_refuses_a_new_source_past_the_limit_before_its_statement(
    funnel: _CH,
) -> None:
    await _insert(funnel, _row("a"), over={}, sources_added=1)
    with pytest.raises(QuotaExceededError):
        await _insert(funnel, _row("b"), over={}, sources_added=1)
    assert [r["source_uri"] for r in funnel.inserted] == ["a"]
    # A new version of a live source adds none.
    await _insert(funnel, _row("a"), over={"a": 1}, sources_added=0)


@pytest.mark.asyncio
async def test_a_delete_makes_room_and_a_tombstone_over_a_deleted_row_does_not(
    funnel: _CH,
) -> None:
    await _insert(funnel, _row("a"), over={}, sources_added=1)
    # A deleted row written again deleted (a restore taking back a row that never
    # landed): no live source goes.
    await _insert(funnel, _row("b", deleted=True), over={}, sources_added=0)
    assert org_quota.usage("o", org_quota.DOCUMENTS) == 1
    await _insert(funnel, _row("a", deleted=True), over={}, sources_added=-1)
    assert org_quota.usage("o", org_quota.DOCUMENTS) == 0
    await _insert(funnel, _row("c"), over={}, sources_added=1)


def _doc(*, deleted: bool, version: int = 3) -> documents_repo.DocumentRow:
    return documents_repo.DocumentRow(
        org="o",
        namespace="n",
        source_uri="a",
        doc_id="d",
        content="x",
        version=version,
        superseded_at=datetime(2026, 1, 1) if deleted else None,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
        revision=1,
    )


@pytest.mark.parametrize("landed", [False, True])
@pytest.mark.asyncio
async def test_a_restore_taken_back_counts_a_delete_only_for_a_row_that_landed(
    funnel: _CH, monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    # Another live source, and the restored row's take when it landed.
    org_quota.record("o", org_quota.DOCUMENTS, 2 if landed else 1)
    newest = _doc(deleted=not landed, version=4 if landed else 3)

    async def get_one(*args: Any, **kw: Any) -> documents_repo.DocumentRow:
        return newest

    async def relist(*args: Any) -> None:
        pass

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(documents_repo, "_default_client", lambda: funnel)
    monkeypatch.setattr(restore, "_relist", relist)
    await restore._undo(_doc(deleted=True), [], 4, datetime(2026, 1, 2), erased=False)
    assert funnel.inserted[-1]["superseded_at"] is not None
    assert org_quota.usage("o", org_quota.DOCUMENTS) == 1


class _PurgeUndo:
    """A restore's undo under an erasure, of the row it restored at version 4 over the
    tombstone at 3: the head read answers `before` until the row's delete, `after` once
    it is in, and a read that answers an exception raises it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, before: Any, after: Any) -> None:
        self.before, self.after = before, after
        self.calls: list[str] = []
        self.deleted: list[int] = []
        self.relisted: list[int] = []
        self.on_delete: Any = None
        monkeypatch.setattr(documents_repo, "get_one", self.get_one)
        monkeypatch.setattr(documents_repo, "drop_committed", self.drop_committed)
        monkeypatch.setattr(restore.restore_repo, "delete_row", self.delete_row)
        monkeypatch.setattr(restore.chunks_repo, "mark_doc_superseded", self.relist)

    async def get_one(self, *args: Any, **kw: Any) -> Any:
        self.calls.append("read")
        head = self.after if self.deleted else self.before
        if isinstance(head, BaseException):
            raise head
        return head

    async def drop_committed(self, org: str, ns: str, uri: str, version: int) -> None:
        self.calls.append("drop")

    async def delete_row(self, org: str, ns: str, uri: str, version: int) -> None:
        self.calls.append("delete")
        self.deleted.append(version)
        if self.on_delete is not None:
            self.on_delete()

    async def relist(self, *args: Any, only_version: int, when: Any) -> None:
        self.calls.append("relist")
        self.relisted.append(only_version)

    async def run(self) -> None:
        await restore._undo(_doc(deleted=True), [1, 2], 4, datetime(2026, 1, 2), erased=True)


@pytest.mark.parametrize("landed", [False, True])
@pytest.mark.asyncio
async def test_a_restore_purged_counts_its_source_off_only_for_a_row_that_landed(
    funnel: _CH, monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    # Fails when the read before the delete goes (not landed) or the count after it does.
    org_quota.record("o", org_quota.DOCUMENTS, 2 if landed else 1)
    before = _doc(deleted=False, version=4) if landed else _doc(deleted=True, version=3)
    undo = _PurgeUndo(monkeypatch, before, None)
    await undo.run()
    assert undo.deleted == [4] and undo.relisted == [1, 2]
    assert org_quota.usage("o", org_quota.DOCUMENTS) == 1


@pytest.mark.parametrize(
    ("after", "usage"),
    [
        # A text write landed over the restored row: it took 0, so the restore's take
        # counts its live source.
        (_doc(deleted=False, version=5), 2),
        # A delete tombstoned the restored row and counted itself off.
        (_doc(deleted=True, version=5), 1),
    ],
)
@pytest.mark.asyncio
async def test_a_restore_purged_counts_nothing_off_when_another_write_landed_over_it(
    funnel: _CH, monkeypatch: pytest.MonkeyPatch, after: documents_repo.DocumentRow, usage: int
) -> None:
    org_quota.record("o", org_quota.DOCUMENTS, 2)
    undo = _PurgeUndo(monkeypatch, _doc(deleted=False, version=4), after)
    if after.superseded_at is not None:
        undo.on_delete = lambda: org_quota.record("o", org_quota.DOCUMENTS, -1)
    await undo.run()
    assert org_quota.usage("o", org_quota.DOCUMENTS) == usage


@pytest.mark.parametrize("fails", ["before", "after"])
@pytest.mark.asyncio
async def test_a_restore_purged_runs_to_its_end_when_a_head_read_fails(
    funnel: _CH, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The reads only correct the tally: one that fails leaves the source counted, the
    early-refusal side, and the undo still deletes the row and retires the chunks."""
    org_quota.record("o", org_quota.DOCUMENTS, 2)
    timeout = TimeoutError("read timed out")
    if fails == "before":
        undo = _PurgeUndo(monkeypatch, timeout, None)
    else:
        undo = _PurgeUndo(monkeypatch, _doc(deleted=False, version=4), timeout)
    await undo.run()
    reads_after = ["read"] if fails == "after" else []
    assert undo.calls == ["read", "drop", "delete", "relist", "relist", *reads_after]
    assert undo.deleted == [4] and undo.relisted == [1, 2]
    assert org_quota.usage("o", org_quota.DOCUMENTS) == 2


@pytest.mark.asyncio
async def test_an_ingest_of_a_new_source_at_the_limit_ends_before_it_extracts(
    funnel: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []

    async def get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        reads.append(uri)
        return _doc(deleted=False) if uri == "a" else None

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    job = {"org": "o", "namespace": "n", "source_uri": "b"}
    await ingest_run._refuse_past_quota(job)  # room: nothing read
    assert reads == []
    org_quota.record("o", org_quota.DOCUMENTS, 1)
    with pytest.raises(ingest_run.JobFailed) as e:
        await ingest_run._refuse_past_quota(job)
    assert e.value.code == "quota_exceeded"
    await ingest_run._refuse_past_quota({**job, "source_uri": "a"})  # a new version fits


@pytest.mark.asyncio
async def test_an_ingest_whose_insert_meets_the_limit_fails_without_a_retry(
    funnel: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents_repo, "_default_client", lambda: funnel)
    org_quota.record("o", org_quota.DOCUMENTS, 1)  # another write took the last room
    with pytest.raises(ingest_run.JobFailed) as e:
        row = _row("b")
        await ingest_run._insert_document(row, None, admitting(row))
    assert e.value.code == "quota_exceeded" and funnel.inserted == []


def test_a_sync_holds_a_new_file_back_while_the_org_has_no_room(
    funnel: _CH,
) -> None:
    src = _source()
    org_quota.record(src.org, org_quota.DOCUMENTS, 1)
    turn = sync.TurnResult(room=5)
    fetched: list[str] = []

    async def fetch_and_write() -> str:
        fetched.append("x")
        return "written"

    f = _file("f1", DOCS, "r1")
    uri = str(f["webViewLink"])
    assert asyncio.run(sync.sync_item(src, f, uri, None, SimpleNamespace(), turn, fetch_and_write))
    assert (turn.quota_held, fetched) == (1, [])
    assert turn.state_error.startswith("quota_exceeded: 1 new files")


def test_under_postgres_a_sync_reads_a_hinted_orgs_room_once_a_turn(
    funnel: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source()
    reads: list[str] = []

    async def _read(org: str, unit: str) -> int | None:
        reads.append(org)
        return 1

    monkeypatch.setattr(org_quota, "measure_mode", lambda: False)
    monkeypatch.setattr(org_quota, "counted_usage", _read)
    fetched: list[str] = []

    async def fetch_and_write() -> str:
        fetched.append("x")
        return "written"

    # No hint: nothing read and nothing held back; the commit checks.
    assert not asyncio.run(sync._org_full(src.org, sync.TurnResult(room=5))) and reads == []
    org_quota.hold(src.org, org_quota.DOCUMENTS)  # a commit of this process was refused
    turn = sync.TurnResult(room=5)
    for i in range(3):
        f = _file(f"f{i}", DOCS, "r1")
        uri = str(f["webViewLink"])
        assert asyncio.run(
            sync.sync_item(src, f, uri, None, SimpleNamespace(), turn, fetch_and_write)
        )
    assert turn.quota_held == 3 and reads == [src.org] and fetched == []


def test_a_write_the_org_limit_refuses_after_the_fetch_is_held_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(*args: Any) -> Any:
        return sync._Fetched("text", "markdown")

    async def write(*args: Any, **kw: Any) -> Any:
        raise QuotaExceededError("documents", 1, 1, 1, None)

    async def current(*args: Any) -> None:
        pass

    monkeypatch.setattr(sync, "_fetch", fetch)
    monkeypatch.setattr(sync, "write_document", write)
    monkeypatch.setattr(sync, "require_current", current)
    turn = sync.TurnResult(kind_state={sync._PICTURES_CHECKED: {}})
    outcome = asyncio.run(
        sync._fetch_and_write(
            _source(),
            "token",  # type: ignore[arg-type]
            _file("f1", DOCS, "r1"),
            "uri",
            turn,
            stored_content_sha256="",
            permissions=access_list.UNREAD,
        )
    )
    assert (outcome, turn.quota_held, turn.waits) == ("skipped", 1, {})
    assert turn.org_room == 0  # the rest of the turn holds new files back unread
