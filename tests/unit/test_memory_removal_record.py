"""A memory removal's governance record under the ClickHouse authority with a journal
store: the write fence writes it once the head compare and the refusal checks passed,
right before the tombstone, and memory.delete_version's owed check right after it, so a
tombstone the fence refuses over a head that moved leaves no record and an owed check
always has its record before it (`handlers._write_tombstone_row`, the `before_write` of
`write_fence.checked_write`)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import governance_journal, pg
from server.core.store import governance_outbox
from server.memory.api.models_crud import MemoryDeleteVersionInput, MemoryDeleteVersionOutput
from server.memory.app import handlers
from server.memory.store import delete_checks, refusals, review_gate, suite_gate, write_fence
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import Identity, IdentityKey, MemoryRow, identity_key
from server.memory.store.suite_gate import SuiteAnswer
from server.settings import settings
from tests.unit.ch_fake import RecordingCH


class _Wrote(Exception):
    """Raised by the tombstone's insert once it is logged: what follows is not under test."""


def _head(value: str = "first", version: int = 10) -> MemoryRow:
    return MemoryRow(
        org="acme",
        namespace="ns",
        agent="agent",
        user_id="-",
        session_id="-",
        memory_key="key",
        memory_type="semantic",
        value=value,
        confidence=1.0,
        version=version,
        created_at=datetime(2026, 1, 1),
        memory_id="00000000-0000-0000-0000-000000000001",
        pinned=False,
        expires_at=None,
    )


# A write that landed after the removal read the key.
MOVED = _head("second", 11)


@dataclass
class _Store:
    """What the removal sent, in order: `("record", kind)`, `("check", done)`,
    `("refusal", None)`, `("tombstone", version)` and `("copy", version)`. Each fence the
    removal enters reads the next of `heads` as the key's head, and every one after the
    last reads that one. The tombstone's insert raises `_Wrote` once logged, unless
    `goes_on`."""

    sent: list[tuple[str, Any]] = field(default_factory=list)
    heads: list[MemoryRow] = field(default_factory=lambda: [_head()])
    goes_on: bool = False
    checks: list[dict[str, Any]] = field(default_factory=list)

    def records(self) -> list[str]:
        return [kind for what, kind in self.sent if what == "record"]

    def kinds(self) -> list[str]:
        return [what for what, _ in self.sent]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    """The ClickHouse authority with a journal store in the document bucket, and the write
    fence's leases, rules and reads faked around its own head compare."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    s = _Store()
    client = RecordingCH(strict=False).install(monkeypatch, "server.memory.app.handlers")

    async def outbox(rows: list[dict[str, Any]], **_: Any) -> None:
        s.sent.extend(("record", row["kind"]) for row in rows)

    async def insert(table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        for row in rows:
            if table == delete_checks.TABLE:
                s.sent.append(("check", row["done"]))
                s.checks.append(dict(row))
            elif table == "loom.memory":
                gone = row["tombstoned_at"] is not None
                s.sent.append(("tombstone" if gone else "copy", row["version"]))
                if gone and not s.goes_on:
                    raise _Wrote

    async def heads(keys: list[IdentityKey], **_: Any) -> dict[IdentityKey, MemoryRow]:
        head = s.heads.pop(0) if len(s.heads) > 1 else s.heads[0]
        return {k: head for k in keys if k == identity_key(head)}

    @asynccontextmanager
    async def fenced(_names: list[str], **_: Any) -> AsyncIterator[Any]:
        yield lambda _uncertain: None

    async def rules_for(*_: Any, **__: Any) -> review_gate.CommitRules:
        return review_gate.CommitRules({}, frozenset())

    async def no_suite(*_: Any) -> SuiteAnswer:
        return SuiteAnswer()

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def refusal(*_: Any, **__: Any) -> None:
        s.sent.append(("refusal", None))

    async def all_of(rows: list[Any], *_: Any) -> list[Any]:
        return list(rows)

    async def head(*_: Any, **__: Any) -> MemoryRow:
        return _head()

    async def history(*_: Any, **__: Any) -> list[MemoryRow]:
        return [_head()]

    monkeypatch.setattr(governance_outbox, "insert_ch", outbox)
    monkeypatch.setattr(client, "insert", insert)
    monkeypatch.setattr(write_fence, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(write_fence.lease_writes, "fenced_many", fenced)
    monkeypatch.setattr(write_fence, "_lease_client", lambda ch: ch)
    monkeypatch.setattr(write_fence.review_gate, "rules_for", rules_for)
    monkeypatch.setattr(suite_gate, "read", no_suite)
    monkeypatch.setattr(write_fence, "admit", lambda *_, **__: None)
    monkeypatch.setattr(refusals, "check_clickhouse", nothing)
    monkeypatch.setattr(refusals, "record_clickhouse", refusal)
    monkeypatch.setattr(handlers.protection_gate, "refuse_early", nothing)
    monkeypatch.setattr(handlers.protection_gate, "left_to", all_of)
    monkeypatch.setattr(handlers, "hear_new_rows", nothing)
    # memory.delete_version reads the head it deletes, and its reconciliation the history.
    monkeypatch.setattr(memory_repo, "get_by_key", head)
    monkeypatch.setattr(memory_repo, "fetch_version_rows", history)
    return s


def _moved_on(monkeypatch: pytest.MonkeyPatch, *versions: int) -> None:
    """What memory.delete_version's reconciliation finds above the version it removes."""

    async def above(*_: Any, **__: Any) -> tuple[list[int], list[int]]:
        return [], list(versions)

    async def version_row(_existing: Any, version: int) -> MemoryRow:
        assert version == MOVED.version
        return MOVED

    monkeypatch.setattr(handlers, "_after_checked", above)
    monkeypatch.setattr(handlers, "_version_row", version_row)


def _identity() -> Identity:
    return Identity(org="acme", namespace="ns", agent="agent")


def _delete_version_input() -> MemoryDeleteVersionInput:
    return MemoryDeleteVersionInput(
        org="acme", namespace="ns", agent="agent", memory_key="key", version=10
    )


async def _delete() -> Any:
    """memory.delete's removal of the key's served version (`_tombstone_key`)."""
    return await handlers._tombstone_key(
        _head(), [], handlers._ALONE, only_its_chunks=False, kept=False, unserved_gone=False
    )


async def _delete_unserved() -> Any:
    """memory.delete's removal of the versions its caller is not served."""
    return await handlers._delete_unserved([_head()], _identity())


async def _delete_unread() -> Any:
    """The removal of a version that reads for nobody (`items_gone`)."""
    return await handlers.delete_unread_row(_head())


async def _delete_version() -> Any:
    return await handlers._delete_version_locked(_delete_version_input(), _identity())


PATHS: dict[str, Callable[[], Awaitable[Any]]] = {
    "memory.delete": _delete,
    "memory.delete of versions not served": _delete_unserved,
    "memory.delete of a row that reads for nobody": _delete_unread,
    "memory.delete_version": _delete_version,
}
# What a path raises once its tombstone's insert stopped it (memory.delete_version answers
# the deferred 503).
STOPPED = (_Wrote, handlers._DeleteDeferred)


@pytest.mark.parametrize("path", list(PATHS))
async def test_a_tombstone_the_fence_refuses_leaves_no_record(
    store: _Store, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when a memory removal whose tombstone the write fence refused, over a head
    that moved since the removal read it, leaves a governance record, or a check owed by a
    removal that did not happen: the version stays, and a record would list its removal
    for a restore to make again."""
    store.heads = [MOVED]
    _moved_on(monkeypatch, MOVED.version)
    with contextlib.suppress(AdmissionContendedError):
        await PATHS[path]()
    assert "tombstone" not in store.kinds() and ("check", 0) not in store.sent
    assert store.records() == []


@pytest.mark.parametrize("path", list(PATHS))
async def test_the_record_lands_right_before_the_first_write(
    store: _Store, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when an allowed memory removal writes anything of its tombstone before its
    record, or writes the record twice: a restore to a point after the record takes the
    version out again only when the record is in first. memory.delete_version's owed
    check goes between them, so a retry or the worker that finishes it finds its record."""
    with contextlib.suppress(*STOPPED):
        await PATHS[path]()
    kind = path.split(" ", 1)[0]
    expected = {
        "memory.delete": ["record", "refusal", "tombstone"],
        "memory.delete_version": ["record", "check", "refusal", "tombstone"],
    }.get(path, ["record", "tombstone"])
    assert store.kinds() == expected
    assert store.records() == [kind]
    owed = [0] if kind == "memory.delete_version" else []
    assert [done for what, done in store.sent if what == "check"] == owed


async def test_a_tombstone_its_reconciliation_writes_records_first_and_owes_its_check(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the tombstone memory.delete_version's reconciliation writes after a
    refused one goes without its record before it, or without its owed check: the
    reconciliation removes the version, and a check left unrecorded is never finished."""
    store.heads = [MOVED, _head()]  # the first fence refuses, the next admits
    _moved_on(monkeypatch)
    with pytest.raises(handlers._DeleteDeferred):
        await _delete_version()
    assert store.kinds() == ["record", "check", "refusal", "tombstone"]
    assert store.records() == ["memory.delete_version"]
    (check,) = store.checks
    assert (check["done"], check["checked"]) == (0, 10)


async def test_a_retry_finishes_the_owed_check_under_the_first_calls_record(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retry of a memory.delete_version that answered 503 after its tombstone
    no longer finishes the delete, or writes a record of its own: the first call's record,
    written before its check, already covers what the retry retires."""
    with pytest.raises(handlers._DeleteDeferred):
        await _delete_version()  # the tombstone's insert went, then the call failed
    assert store.kinds() == ["record", "check", "refusal", "tombstone"]
    (owed,) = store.checks
    tombstone = _head().model_copy(
        update={
            "version": owed["tombstone"],
            "tombstoned_at": datetime(2026, 1, 2),
            "source_trace": handlers.delete_version_trace(10),
        }
    )

    async def gone(*_: Any, **__: Any) -> None:
        return None

    async def open_check(*_: Any, **__: Any) -> dict[str, Any]:
        return owed

    async def history(*_: Any, **__: Any) -> list[MemoryRow]:
        return [_head(), tombstone]

    async def retired(*_: Any, **__: Any) -> tuple[int, int]:
        return 0, 0

    async def every_row(*_: Any, **__: Any) -> Callable[[Any], bool]:
        return lambda _row: True

    _moved_on(monkeypatch)
    monkeypatch.setattr(memory_repo, "get_by_key", gone)
    monkeypatch.setattr(memory_repo, "find_delete_check", open_check)
    monkeypatch.setattr(memory_repo, "fetch_version_rows", history)
    monkeypatch.setattr(handlers, "_retire_derived", retired)
    monkeypatch.setattr(handlers, "_admits", every_row)
    monkeypatch.setattr(handlers.webhooks, "announce", gone)
    store.sent.clear()
    out = await _delete_version()
    assert out == MemoryDeleteVersionOutput(tombstoned=True, version=owed["tombstone"])
    assert store.sent == [("check", 1)]


async def test_a_postgres_delete_whose_commit_is_refused_writes_no_record_on_the_way_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.delete's tombstone commit, refused under the Postgres authority
    over a head that moved, has its record written on its own on the way out: the refused
    commit rolled back the record it carried, and the version stays."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "document_object_store", "clickhouse")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    assert pg.enabled()
    written: list[str] = []

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        written.extend("in the commit" if conn is not None else "on its own" for _ in rows)

    async def refused(*_: Any, **__: Any) -> int:
        await governance_journal.commit_pending(object())
        raise AdmissionContendedError("the memory changed while it was read")

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", refused)
    with pytest.raises(AdmissionContendedError):
        await _delete()
    assert written == ["in the commit"]
