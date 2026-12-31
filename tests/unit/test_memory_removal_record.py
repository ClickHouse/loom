"""A memory removal's governance record under the ClickHouse authority with a journal
store: the write fence writes it once the head compare and the refusal checks passed,
right before the tombstone, and memory.delete_version's owed check right after it, so a
tombstone the fence refuses over a head that moved leaves no record and an owed check
always has its record before it (`handlers._write_tombstone_row`, the `before_write` of
`write_fence.checked_write`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import governance_journal, pg
from server.core.ch import OrgRowsRefused
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    GovernanceOutboxUnavailable,
    OrgMovingError,
)
from server.core.store import governance_outbox
from server.memory.api.models_crud import MemoryDeleteVersionInput, MemoryDeleteVersionOutput
from server.memory.app import handlers
from server.memory.domain.protection import MemoryProtectedError
from server.memory.store import delete_checks, refusals, review_gate, suite_gate, write_fence
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import Identity, IdentityKey, MemoryRow, identity_key
from server.memory.store.suite_gate import SuiteAnswer
from server.settings import settings
from tests.unit.ch_fake import RecordingCH


class _Wrote(Exception):
    """Raised by the tombstone's insert once it is logged: what follows is not under test."""


def _head(value: str = "first", version: int = 10, agent: str = "agent", n: int = 1) -> MemoryRow:
    return MemoryRow(
        org="acme",
        namespace="ns",
        agent=agent,
        user_id="-",
        session_id="-",
        memory_key="key",
        memory_type="semantic",
        value=value,
        confidence=1.0,
        version=version,
        created_at=datetime(2026, 1, 1),
        memory_id=f"00000000-0000-0000-0000-{n:012d}",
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
    bodies: list[dict[str, Any]] = field(default_factory=list)
    # Raised by the fence's rules, after its reads and before its head compare: the next
    # of `per_fence` by each fence while any is left (None admits), then `refusal`.
    refusal: BaseException | None = None
    per_fence: list[BaseException | None] = field(default_factory=list)
    # Raised by the outbox's insert: every one, or each after the first `outbox_takes`.
    outbox_down: bool = False
    outbox_takes: int | None = None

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
        if s.outbox_down or (s.outbox_takes is not None and len(s.records()) >= s.outbox_takes):
            raise OSError("outbox down")
        s.sent.extend(("record", row["kind"]) for row in rows)
        s.bodies.extend(json.loads(row["body"]) for row in rows)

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

    def admit(*_: Any, **__: Any) -> None:
        refusal = s.per_fence.pop(0) if s.per_fence else s.refusal
        if refusal is not None:
            raise refusal

    monkeypatch.setattr(write_fence, "admit", admit)
    monkeypatch.setattr(refusals, "check_clickhouse", nothing)
    monkeypatch.setattr(refusals, "record_clickhouse", refusal)
    monkeypatch.setattr(handlers.protection_gate, "refuse_early", nothing)
    monkeypatch.setattr(handlers.protection_gate, "left_to", all_of)
    monkeypatch.setattr(handlers, "hear_new_rows", nothing)
    # memory.delete_version reads the head it deletes, and its reconciliation the history
    # and the head under the name the version is stored in (`handlers._strong_head`).
    monkeypatch.setattr(memory_repo, "get_by_key", head)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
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


def _protected() -> MemoryProtectedError:
    """A protection placed since the removal's own check (423)."""
    return MemoryProtectedError("key", "pin", "delete", memory_id=_head().memory_id, version=10)


def _pending_proposal() -> AuthInsufficientError:
    """The review check's refusal over a pending proposal that replaced the head since the
    removal read it (403)."""
    return AuthInsufficientError(
        "An independent human administrator must approve this proposal before it can be served."
    )


# What the fence refuses besides a moved head, before the removal's record: a protection
# placed since the removal's own check, a pending proposal that replaced the head, and a
# cancel before its first send.
FENCE_REFUSALS: dict[str, Callable[[], BaseException]] = {
    "a protection placed since": _protected,
    "a pending proposal since": _pending_proposal,
    "a cancel": asyncio.CancelledError,
}


@pytest.mark.parametrize("refusal", list(FENCE_REFUSALS))
@pytest.mark.parametrize("path", list(PATHS))
async def test_any_refusal_before_the_first_send_leaves_no_record(
    store: _Store, path: str, refusal: str
) -> None:
    """Fails when a memory removal whose first tombstone the fence refused for another
    reason than a moved head keeps a governance record: nothing of the tombstone was sent,
    and the way out would write the record of a removal that did not happen."""
    store.refusal = FENCE_REFUSALS[refusal]()
    with contextlib.suppress(
        MemoryProtectedError, AuthInsufficientError, asyncio.CancelledError, *STOPPED
    ):
        await PATHS[path]()
    assert store.sent == []


async def test_a_protected_first_tombstone_answers_its_refusal(store: _Store) -> None:
    """Fails when memory.delete_version, whose first tombstone the fence refused over a
    protection placed since the call's own check, answers the deferred 503 that says a
    retry or the worker finishes the delete: nothing was sent and nothing is owed, so the
    refusal is the answer, as for memory.delete."""
    store.refusal = _protected()
    with pytest.raises(MemoryProtectedError):
        await _delete_version()
    assert store.sent == []


async def test_a_pending_proposal_since_the_read_is_reconciled_as_a_moved_head(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.delete_version, whose first tombstone the review check refused over
    a pending proposal that replaced the head since its read, answers that 403: the head
    moved, so the delete reconciles the key and answers how it moved on, with no record."""
    store.per_fence = [_pending_proposal()]
    _moved_on(monkeypatch, MOVED.version)
    out = await _delete_version()
    assert out == MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
    assert store.records() == [] and "tombstone" not in store.kinds()


# What the fence's checks refuse the tombstone a reconciliation writes over.
RECONCILIATION_REFUSALS: dict[str, Callable[[], BaseException]] = {
    "a protection placed since": _protected,
    "a pending proposal since": _pending_proposal,
}


@pytest.mark.parametrize("refusal", list(RECONCILIATION_REFUSALS))
async def test_a_refusal_of_the_reconciliations_tombstone_answers_itself(
    store: _Store, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Fails when memory.delete_version, whose tombstone was refused over a moved head and
    whose reconciliation's tombstone the fence then refused in its checks, answers the
    deferred 503 or keeps a record: the checks refuse before the send, so no tombstone of
    the call went and no check is owed, and the refusal is the answer."""
    store.heads = [MOVED, _head()]
    store.per_fence = [None, RECONCILIATION_REFUSALS[refusal]()]
    _moved_on(monkeypatch)
    with pytest.raises((MemoryProtectedError, AuthInsufficientError)) as raised:
        await _delete_version()
    assert type(raised.value) is type(RECONCILIATION_REFUSALS[refusal]())
    assert store.sent == []


def _reconciled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tombstone memory.delete_version's reconciliation writes, read back as its own."""

    async def own(existing: Any, version: int) -> MemoryRow:
        return existing.model_copy(
            update={
                "version": version,
                "tombstoned_at": datetime(2026, 1, 2),
                "source_trace": handlers.delete_version_trace(10),
            }
        )

    monkeypatch.setattr(handlers, "_version_row", own)


async def test_a_refusal_after_the_reconciliations_tombstone_answers_the_503(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.delete_version, whose reconciliation wrote its tombstone and then
    met a refusal (a protection over the check's copy-back), answers that refusal: the
    tombstone stands under its record and its owed check, so the answer is the deferred
    503, and a retry or the worker finishes the delete."""
    store.heads = [MOVED, _head()]
    store.goes_on = True
    _moved_on(monkeypatch)
    _reconciled(monkeypatch)

    async def refused(*_: Any, **__: Any) -> Any:
        raise _protected()

    monkeypatch.setattr(handlers, "finish_delete_check", refused)
    with pytest.raises(handlers._DeleteDeferred):
        await _delete_version()
    assert store.kinds() == ["record", "check", "refusal", "tombstone"]
    assert [c["done"] for c in store.checks] == [0]


# What stops memory.delete_version's reconciliation before it sends a tombstone, and what
# the call then raises.
RECONCILIATION_STOPS: dict[str, tuple[Callable[[], BaseException], type[BaseException]]] = {
    "a failure": (lambda: RuntimeError("the key's history is unread"), handlers._DeleteDeferred),
    "a cancel": (asyncio.CancelledError, asyncio.CancelledError),
}


@pytest.mark.parametrize("stop", list(RECONCILIATION_STOPS))
async def test_a_reconciliation_stopped_before_its_tombstone_writes_no_record(
    store: _Store, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """Fails when memory.delete_version, whose tombstone was refused over a moved head and
    whose reconciliation then failed or was cancelled before it wrote any tombstone, has
    its record written on the way out: a tombstone the reconciliation sends records first,
    so the way out has nothing to record."""
    store.heads = [MOVED]
    error, raised = RECONCILIATION_STOPS[stop]

    async def unread(*_: Any, **__: Any) -> list[MemoryRow]:
        raise error()

    monkeypatch.setattr(memory_repo, "fetch_version_rows", unread)
    with pytest.raises(raised):
        await _delete_version()
    assert store.sent == []


async def test_a_refused_record_of_the_reconciliations_tombstone_answers_its_reason(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the record of the tombstone memory.delete_version's reconciliation writes
    is refused and the call answers the deferred 503: nothing was recorded, written or
    owed, so the answer is the record's own refusal, as for the first tombstone."""
    store.heads = [MOVED, _head()]  # the first fence refuses, the next admits
    store.outbox_down = True
    _moved_on(monkeypatch)
    with pytest.raises(GovernanceOutboxUnavailable):
        await _delete_version()
    assert store.sent == []


async def test_a_postgres_reconciliation_whose_commit_refuses_its_record_writes_none(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.delete_version under the Postgres authority, whose tombstone was
    refused over a moved head and whose reconciliation's tombstone commit then could not
    write the record, has the record written on its own on the way out: both commits rolled
    back, so nothing was removed."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert pg.enabled()
    written: list[str] = []
    commits = iter([AdmissionContendedError("the memory changed while it was read"), None])

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        written.extend("in the commit" if conn is not None else "on its own" for _ in rows)
        if len(written) > 1:
            raise OSError("outbox down")

    async def commit(*_: Any, **__: Any) -> int:
        refused = next(commits)
        await governance_journal.commit_pending(object())
        if refused is not None:
            raise refused
        return 1

    async def published(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", commit)
    # The reconciliation's wait for ClickHouse to hold the key's commits.
    monkeypatch.setattr(handlers, "_history_in_clickhouse", published)
    _moved_on(monkeypatch)
    with pytest.raises(GovernanceOutboxUnavailable):
        await _delete_version()
    assert written == ["in the commit", "in the commit"]


async def test_a_postgres_record_refused_after_the_reconciliations_tombstone_answers_the_503(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.delete_version under the Postgres authority, whose reconciliation's
    tombstone committed with its record, answers governance_outbox_unavailable because a
    later commit of the reconciliation (the check's copy-back) could not write the record
    again: that answer says nothing changed, and the tombstone stands."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert pg.enabled()
    written: list[str] = []
    commits = iter([AdmissionContendedError("the memory changed while it was read"), None, None])

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        written.extend("in the commit" if conn is not None else "on its own" for _ in rows)
        if len(written) > 2:
            raise OSError("outbox down")

    async def commit(*_: Any, **__: Any) -> int:
        refused = next(commits)
        await governance_journal.commit_pending(object())
        if refused is not None:
            raise refused
        return 1

    async def published(*_: Any, **__: Any) -> None:
        return None

    async def copy_back(*_: Any, **__: Any) -> Any:
        await memory_repo.insert_versions_over_heads([], [])

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", commit)
    monkeypatch.setattr(handlers, "_history_in_clickhouse", published)
    monkeypatch.setattr(handlers, "finish_delete_check", copy_back)
    _moved_on(monkeypatch)
    _reconciled(monkeypatch)
    with pytest.raises(handlers._DeleteDeferred):
        await _delete_version()
    assert written == ["in the commit"] * 3


def _moving(table: str) -> OrgRowsRefused:
    """An org move's refusal of the call's rows in `table` (its `loom_out_*` constraint)."""
    return OrgRowsRefused(table, {"acme": "moving"})


def _move_refuses(monkeypatch: pytest.MonkeyPatch, table: str) -> None:
    """The move refuses every insert into `table` that the store fixture logs."""
    if table == governance_outbox.TABLE:

        async def outbox(*_: Any, **__: Any) -> None:
            raise _moving(table)

        monkeypatch.setattr(governance_outbox, "insert_ch", outbox)
        return
    client = handlers.get_client()
    insert = client.insert

    async def refused(into: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        if into == table:
            raise _moving(into)
        await insert(into, rows, *a, **kw)

    monkeypatch.setattr(client, "insert", refused)


# Where an org move refuses memory.delete_version before any tombstone of the call was sent
# and while no check is owed, and what the call sent by then.
MOVE_BEFORE_SEND: dict[str, tuple[str, bool, list[tuple[str, Any]]]] = {
    "the record": (governance_outbox.TABLE, False, []),
    "the check": (delete_checks.TABLE, False, [("record", "memory.delete_version")]),
    "the reconciliation's record": (governance_outbox.TABLE, True, []),
    "the reconciliation's check": (
        delete_checks.TABLE,
        True,
        [("record", "memory.delete_version")],
    ),
}


@pytest.mark.parametrize("where", list(MOVE_BEFORE_SEND))
async def test_a_move_refusal_before_the_tombstone_answers_org_moving(
    store: _Store, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when memory.delete_version, whose tombstone's record or check row an org move
    refused inside the write fence, answers the deferred 503 that says a retry or the worker
    finishes the delete: no tombstone was sent and no check is owed, so the move's refusal
    (`ORG_MOVING`, with its `retry_after_s`) is the answer, as for memory.delete. The same
    holds for the tombstone a reconciliation writes after a moved head."""
    table, reconciles, sent = MOVE_BEFORE_SEND[where]
    if reconciles:
        store.heads = [MOVED, _head()]  # the first fence refuses, the next admits
        _moved_on(monkeypatch)
    _move_refuses(monkeypatch, table)
    with pytest.raises(OrgMovingError) as raised:
        await _delete_version()
    assert raised.value.extra["retry_after_s"] == 5
    assert store.sent == sent


@pytest.mark.parametrize(
    "reconciles", [False, True], ids=["the first tombstone", "the reconciliation's tombstone"]
)
async def test_a_postgres_commit_a_move_refuses_answers_org_moving(
    store: _Store, monkeypatch: pytest.MonkeyPatch, reconciles: bool
) -> None:
    """Fails when memory.delete_version under the Postgres authority, whose tombstone commit
    an org move's fence refused, answers the deferred 503 or writes its record on its own
    on the way out: the refused commit rolled back the tombstone, the record and the check's
    job together, so nothing is owed and the move's refusal is the answer. The same holds
    for the commit of the tombstone a reconciliation writes after a moved head."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert pg.enabled()
    written: list[str] = []
    moved = [AdmissionContendedError("the memory changed while it was read")] if reconciles else []
    commits = iter([*moved, OrgMovingError("acme", "sealed")])

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        written.extend("in the commit" if conn is not None else "on its own" for _ in rows)

    async def commit(*_: Any, **__: Any) -> int:
        await governance_journal.commit_pending(object())
        raise next(commits)

    async def published(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", commit)
    monkeypatch.setattr(handlers, "_history_in_clickhouse", published)
    _moved_on(monkeypatch)
    with pytest.raises(OrgMovingError):
        await _delete_version()
    assert written == ["in the commit"] * (2 if reconciles else 1)


async def test_a_move_refusal_of_the_tombstone_answers_the_503(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.delete_version, whose tombstone an org move refused after its
    record and its check row went, answers the move's refusal: the check is owed, and a
    retry or the worker finishes the delete, so the answer is the deferred 503."""
    _move_refuses(monkeypatch, "loom.memory")
    with pytest.raises(handlers._DeleteDeferred):
        await _delete_version()
    assert store.sent == [("record", "memory.delete_version"), ("check", 0), ("refusal", None)]


def _unannounced_followers(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a tombstoned version and its key retire after it: not under test here."""

    async def nothing(*_: Any, **__: Any) -> Any:
        return None

    async def counted(*_: Any, **__: Any) -> tuple[int, int]:
        return 0, 0

    async def every_row(*_: Any, **__: Any) -> Callable[[Any], bool]:
        return lambda _row: True

    monkeypatch.setattr(handlers, "_retire_followers", nothing)
    monkeypatch.setattr(handlers, "_retire_summaries", counted)
    monkeypatch.setattr(handlers, "_admits", every_row)
    monkeypatch.setattr(handlers.webhooks, "announce", nothing)


# Two versions of the key under other identities and ids, as a delete removes together.
FIRST, SECOND = _head(agent="a1", n=1), _head(agent="a2", n=2)


async def _unserved_pair() -> Any:
    return await handlers._delete_unserved([FIRST, SECOND], _identity())


async def _served_with_other_name() -> Any:
    return await handlers._tombstone_key(
        FIRST, [SECOND], handlers._ALONE, only_its_chunks=False, kept=False, unserved_gone=False
    )


TOGETHER: dict[str, Callable[[], Awaitable[Any]]] = {
    "memory.delete of versions not served": _unserved_pair,
    "memory.delete with a version under the other name": _served_with_other_name,
}


@pytest.mark.parametrize("second_moved", [False, True], ids=["both_go", "the_second_moved"])
@pytest.mark.parametrize("path", list(TOGETHER))
async def test_a_removal_of_several_versions_records_only_those_it_removes(
    store: _Store, monkeypatch: pytest.MonkeyPatch, path: str, second_moved: bool
) -> None:
    """Fails when a delete that removes several versions names in its record one whose
    tombstone the fence refused, or sends a version's tombstone before a record that names
    its id: the version that stayed would be removed by a restore that replays the record,
    and one removed with no record naming it would come back."""
    store.goes_on = True
    store.heads = [FIRST, SECOND.model_copy(update={"version": 12}) if second_moved else SECOND]
    _unannounced_followers(monkeypatch)
    await TOGETHER[path]()
    sent = [what for what in store.kinds() if what != "refusal"]
    if second_moved:
        assert sent == ["record", "tombstone"]
        assert [b["ids"] for b in store.bodies] == [[FIRST.memory_id]]
    else:
        assert sent == ["record", "tombstone", "record", "tombstone"]
        assert [b["ids"] for b in store.bodies] == [[FIRST.memory_id], [SECOND.memory_id]]


@pytest.mark.parametrize("refused", ["a refused record", "a protection placed since"])
async def test_a_refusal_after_the_served_version_went_does_not_say_nothing_changed(
    store: _Store, monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    """Fails when memory.delete, whose served version went, answers the refusal of the
    version under the other name, its record or its tombstone (a protection placed since the
    delete's check): governance_outbox_unavailable and a 4xx say nothing changed, and the
    served version is gone, so the answer is a plain 503."""
    store.goes_on = True
    store.heads = [FIRST, SECOND]
    if refused == "a refused record":
        store.outbox_takes = 1
    else:
        store.per_fence = [None, _protected()]
    _unannounced_followers(monkeypatch)
    with pytest.raises(BackendUnavailableError) as raised:
        await _served_with_other_name()
    assert type(raised.value) is BackendUnavailableError
    assert [what for what in store.kinds() if what != "refusal"] == ["record", "tombstone"]
    assert [b["ids"] for b in store.bodies] == [[FIRST.memory_id]]


async def test_versions_gone_before_a_refused_record_are_judged_and_counted(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete of versions its caller is not served, whose first version went
    before the record of the second was refused, answers that none went or leaves the
    summaries that cite the key unjudged: the version that went is gone all the same."""
    store.goes_on = True
    store.heads = [FIRST, SECOND]
    store.outbox_takes = 1
    _unannounced_followers(monkeypatch)
    judged: list[str] = []

    async def judge(row: Any) -> None:
        judged.append(row.memory_id)

    monkeypatch.setattr(handlers, "_judge_unserved_summaries", judge)
    assert await _unserved_pair() is True
    assert judged == [FIRST.memory_id]
    assert store.kinds() == ["record", "tombstone"]


async def test_a_cancelled_delete_of_unserved_versions_stays_cancelled(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the delete of versions its caller is not served, cancelled after one
    version went, judges the summaries in the cancelled task and lets an error of that
    judging replace the cancel: the delete would answer that a version went and go on to
    tombstone the caller's kept row in a task being cancelled."""
    store.goes_on = True
    store.heads = [FIRST, SECOND]
    _unannounced_followers(monkeypatch)
    sent_second = asyncio.Event()
    insert = handlers.get_client().insert

    async def stalled(table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        await insert(table, rows, *a, **kw)
        if table == "loom.memory" and rows[0]["memory_id"] == SECOND.memory_id:
            sent_second.set()
            await asyncio.Event().wait()

    async def judge(_row: Any) -> None:
        raise RuntimeError("the summaries are unread")

    monkeypatch.setattr(handlers.get_client(), "insert", stalled)
    monkeypatch.setattr(handlers, "_judge_unserved_summaries", judge)
    task = asyncio.ensure_future(_unserved_pair())
    await sent_second.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _cancel_of_what_it_awaited() -> None:
    """A cancel raised into the delete from what it awaited (a future its owner cancelled,
    an executor shut down), while its own task is not being cancelled."""
    raise asyncio.CancelledError


async def _error_once_a_cancel_was_caught() -> None:
    """An error raised in place of a cancel the code it awaited caught: the task's cancel
    request stays counted, and no cancel is in flight."""
    task = asyncio.current_task()
    assert task is not None
    task.cancel()
    try:
        await asyncio.sleep(0)
    except asyncio.CancelledError:
        raise OSError("the insert gave up") from None


# What stops the second version's tombstone, whether the call stays cancelled, and the
# versions whose summaries are judged.
SECOND_STOPS: dict[str, tuple[Callable[[], Awaitable[None]], bool, list[str]]] = {
    "a cancel of what it awaited": (_cancel_of_what_it_awaited, True, []),
    "an error once a cancel was caught": (
        _error_once_a_cancel_was_caught,
        False,
        [FIRST.memory_id],
    ),
}


@pytest.mark.parametrize("stop", list(SECOND_STOPS))
async def test_the_judging_follows_what_stopped_the_delete_of_unserved_versions(
    store: _Store, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """Fails when the delete of versions its caller is not served, stopped after one version
    went, decides whether to judge the summaries by its task's cancel count instead of by
    what stopped it: a cancel in flight is replaced by an error of the judging, so the
    delete answers that a version went and goes on, or an error after a caught cancel
    leaves the summaries of the version that went unjudged."""
    store.goes_on = True
    store.heads = [FIRST, SECOND]
    _unannounced_followers(monkeypatch)
    raises, cancelled, expected = SECOND_STOPS[stop]
    insert = handlers.get_client().insert
    judged: list[str] = []

    async def stopped(table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        if table == "loom.memory" and rows[0]["memory_id"] == SECOND.memory_id:
            await raises()
        await insert(table, rows, *a, **kw)

    async def judge(row: Any) -> None:
        judged.append(row.memory_id)
        raise RuntimeError("the summaries are unread")

    monkeypatch.setattr(handlers.get_client(), "insert", stopped)
    monkeypatch.setattr(handlers, "_judge_unserved_summaries", judge)
    task = asyncio.current_task()
    assert task is not None
    try:
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await _unserved_pair()
        else:
            assert await _unserved_pair() is True
    finally:
        while task.cancelling():
            task.uncancel()
    assert judged == expected


async def test_a_partial_removals_held_line_and_stay_line_are_logged_from_no_request(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, inside a request, the delete of versions its caller is not served whose
    first version's retire logs a warning and whose second version's record is refused
    drops that warning or the refused record's, logs any line with the request's id, logs
    them out of order, or counts the first version among those that stay: the held lines
    are logged once the private work ends, then the stay line, all from no request."""
    from server.core import request_work
    from server.core.logging_config import request_id_var
    from tests.unit.test_hidden_removals_private import _Lines

    store.goes_on = True
    store.heads = [FIRST, SECOND]
    store.outbox_takes = 1
    _unannounced_followers(monkeypatch)
    # The outbox warns once a minute per kind: another case's refusal must not drop this one.
    monkeypatch.setattr(governance_journal, "_WARNED", {})

    async def retire(row: Any, **_: Any) -> None:
        handlers.log.warning("memory_embeddings tombstone write failed (non-fatal): %s", "E")

    async def judged(_row: Any) -> None:
        return None

    monkeypatch.setattr(handlers, "_retire_followers", retire)
    monkeypatch.setattr(handlers, "_judge_unserved_summaries", judged)
    lines = _Lines()
    logging.getLogger().addHandler(lines)
    token = request_id_var.set("req-1")
    try:
        with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
            assert await _unserved_pair() is True
    finally:
        request_id_var.reset(token)
        logging.getLogger().removeHandler(lines)
    assert lines.lines == [
        ("memory_embeddings tombstone write failed (non-fatal): E", None),
        ("governance outbox write refused for memory.delete: OSError", None),
        (
            "memory.delete: 1 row(s) the request is not served stay: "
            "GovernanceOutboxUnavailable status 503",
            None,
        ),
    ]


def _logged(caplog: pytest.LogCaptureFixture, says: str) -> list[str]:
    """The error summaries of the warnings whose text holds `says`."""
    return [r.getMessage().rsplit(": ", 1)[1] for r in caplog.records if says in r.getMessage()]


@pytest.mark.parametrize("refused", [False, True], ids=["the judging alone", "a record too"])
async def test_a_failed_judging_is_logged_as_unjudged_and_a_held_error_goes_on(
    store: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, refused: bool
) -> None:
    """Fails when the delete of versions its caller is not served logs a failed judging of
    the versions that went as rows that stay, loses either error, or counts as staying a
    version that went. The judging's failure is logged as summaries left unjudged, since
    every version went alone; after the second version's record was refused, the refused
    record goes on as the delete's failure too, since that says why a version stays: the
    second alone, the first having gone."""
    store.goes_on = True
    store.heads = [FIRST, SECOND]
    if refused:
        store.outbox_takes = 1
    _unannounced_followers(monkeypatch)

    async def judge(_row: Any) -> None:
        raise RuntimeError("the summaries are unread")

    monkeypatch.setattr(handlers, "_judge_unserved_summaries", judge)
    with caplog.at_level(logging.WARNING, logger=handlers.log.name):
        assert await _unserved_pair() is True
    went_on = ["GovernanceOutboxUnavailable status 503"] if refused else []
    assert _logged(caplog, "not served stay") == went_on
    assert _logged(caplog, "unjudged") == ["RuntimeError"]
    stay = [r.getMessage() for r in caplog.records if "not served stay" in r.getMessage()]
    line = "memory.delete: 1 row(s) the request is not served stay: " + "".join(went_on)
    assert stay == ([line] if refused else [])
