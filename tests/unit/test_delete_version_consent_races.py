"""A deletion refuses only the exact fact its tombstone actually removes, and one whose
governance record could not be written answers that refusal. A withdrawal
(`withdraw_version`) refuses nothing, on its first tombstone and on one its recovery
writes again; a check that holds no choice recovers as a refusing delete. A tombstone
names the choice that wrote it, and a check never stands on the other choice's."""

import json
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.memory.api.models_crud import MemoryDeleteVersionInput, MemoryDeleteVersionOutput
from server.memory.app import handlers
from server.memory.store import pg_memory, rows
from server.memory.store.delete_checks import checked_state_sha256
from server.transport.arg_check import closest_field

_AFTER_CHECKED = handlers._after_checked


def _head(value="first", version=10):
    return rows.MemoryRow(
        org="org",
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


def _check(**choice):
    """A check as an older build recorded it, with no choice; `choice` adds one."""
    return dict(
        org="org",
        namespace="ns",
        agent="agent",
        user_id="-",
        session_id="-",
        memory_key="key",
        checked=10,
        tombstone=20,
        checked_state_sha256=checked_state_sha256(_head()),
        **choice,
    )


def _delete(**fields: Any) -> MemoryDeleteVersionInput:
    """The delete of the head at version 10, with `fields` beside its key."""
    return MemoryDeleteVersionInput(
        org="org", namespace="ns", agent="agent", memory_key="key", version=10, **fields
    )


@pytest.fixture
def store(monkeypatch):
    import server.memory.store as store

    monkeypatch.setattr(store, "record_delete_check", AsyncMock())
    monkeypatch.setattr(store, "fetch_version_rows", AsyncMock(return_value=[_head()]))
    monkeypatch.setattr(store, "get_by_key", AsyncMock(return_value=_head()))
    monkeypatch.setattr(handlers, "_after_checked", AsyncMock(return_value=([], [])))
    return store


@pytest.mark.asyncio
@pytest.mark.parametrize("same_version", [False, True])
async def test_a_known_pre_send_race_returns_changed_without_refusing_the_old_value(
    store, monkeypatch, same_version
):
    current = _head("second", 10 if same_version else 11)
    if same_version:
        store.fetch_version_rows.return_value = [current]
    store.get_by_key.side_effect = [_head(), current]
    monkeypatch.setattr(
        handlers,
        "_write_tombstone_row",
        AsyncMock(side_effect=pg_memory.AdmissionContendedError("head changed")),
    )
    out = await handlers._delete_version_locked(
        MemoryDeleteVersionInput(
            **{
                k: v
                for k, v in _check().items()
                if k not in {"checked", "tombstone", "checked_state_sha256"}
            },
            version=10,
        ),
        rows.Identity(org="org", namespace="ns", agent="agent"),
    )
    assert not out.tombstoned and out.reason == "version_changed"
    assert handlers._write_tombstone_row.await_count == 1
    assert store.record_delete_check.call_args.kwargs == {"done": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_twice", [False, True])
async def test_a_refused_copy_back_runs_the_check_once_more_without_the_history_rerun(
    store, monkeypatch, refused_twice
):
    """The tombstone committed, so the second run is the check itself, which does not wait
    for that tombstone, not `rerun_delete_check`, which does. A second refusal is the 503."""
    refused = pg_memory.AdmissionContendedError("head changed")
    changed = MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
    finish = AsyncMock(side_effect=[refused, refused if refused_twice else changed])
    rerun = AsyncMock()
    monkeypatch.setattr(handlers, "_write_tombstone_row", AsyncMock())
    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    fields = {"checked", "tombstone", "checked_state_sha256"}
    delete = MemoryDeleteVersionInput(
        **{k: v for k, v in _check().items() if k not in fields}, version=10
    )
    identity = rows.Identity(org="org", namespace="ns", agent="agent")
    if refused_twice:
        with pytest.raises(handlers._DeleteDeferred):
            await handlers._delete_version_locked(delete, identity)
    else:
        assert await handlers._delete_version_locked(delete, identity) == changed
    assert finish.await_count == 2
    rerun.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_rechecks_a_second_known_pre_send_race(store, monkeypatch):
    store.get_by_key.side_effect = [_head(), _head("second", 11)]
    monkeypatch.setattr(
        handlers,
        "_write_tombstone_row",
        AsyncMock(side_effect=pg_memory.AdmissionContendedError("head changed")),
    )
    out = await handlers.rerun_delete_check(_check())
    assert out is not None and not out.tombstoned and out.reason == "version_changed"
    assert handlers._write_tombstone_row.await_count == 1
    assert store.record_delete_check.call_args.kwargs == {"done": True}


@pytest.mark.asyncio
async def test_durable_recovery_cannot_substitute_a_same_version_historical_row(store, monkeypatch):
    store.fetch_version_rows.return_value = [_head("second")]
    write = AsyncMock()
    monkeypatch.setattr(handlers, "_write_tombstone_row", write)
    out = await handlers.rerun_delete_check(_check())
    assert out is not None and out.reason == "version_changed"
    write.assert_not_awaited()
    assert store.record_delete_check.call_args.kwargs == {"done": True}


@pytest.mark.asyncio
async def test_committed_tombstone_supplies_the_content_for_owed_retirement(store, monkeypatch):
    tombstone = _head().model_copy(
        update={
            "version": 20,
            "tombstoned_at": datetime(2026, 1, 2),
            "source_trace": "memory.delete_version:10",
        }
    )
    store.fetch_version_rows.return_value = [_head("second"), tombstone]
    finish = AsyncMock(return_value=None)
    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    await handlers.rerun_delete_check(_check())
    removed = finish.call_args.args[0]
    assert removed.value == "first" and removed.version == 10


@pytest.mark.asyncio
async def test_a_retrys_tombstone_supplies_content_when_checked_history_collides(
    store, monkeypatch
):
    tombstone = _head().model_copy(
        update={
            "version": 30,
            "tombstoned_at": datetime(2026, 1, 2),
            "source_trace": "memory.delete_version:10",
        }
    )
    store.fetch_version_rows.return_value = [_head("second")]
    handlers._after_checked.return_value = ([30], [])
    monkeypatch.setattr(handlers, "_version_row", AsyncMock(return_value=tombstone))
    finish = AsyncMock(return_value=None)
    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    await handlers.rerun_delete_check(_check())
    removed = finish.call_args.args[0]
    assert removed.value == "first" and removed.version == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("other_versions", [([30], []), ([], [11])])
async def test_an_unknown_checked_state_can_reconcile_without_recreating_a_tombstone(
    store, monkeypatch, other_versions
):
    handlers._after_checked.return_value = other_versions
    monkeypatch.setattr(
        handlers,
        "_version_row",
        AsyncMock(
            return_value=_head().model_copy(
                update={
                    "version": 30,
                    "tombstoned_at": datetime(2026, 1, 2),
                    "source_trace": "memory.delete_version:10",
                }
            )
        ),
    )
    finish = AsyncMock(return_value=None)
    write = AsyncMock()
    monkeypatch.setattr(handlers, "finish_delete_check", finish)
    monkeypatch.setattr(handlers, "_write_tombstone_row", write)
    check = _check()
    check.pop("checked_state_sha256")
    await handlers.rerun_delete_check(check)
    finish.assert_awaited_once()
    write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_recovery_leaves_a_check_owed_after_bounded_contention_or_an_uncertain_send(
    store, monkeypatch, uncertain
):
    error = RuntimeError("uncertain send") if uncertain else pg_memory.AdmissionContendedError()
    write = AsyncMock(side_effect=error)
    monkeypatch.setattr(handlers, "_write_tombstone_row", write)
    with pytest.raises(type(error)):
        await handlers.rerun_delete_check(_check())
    assert write.await_count == (1 if uncertain else 4)
    store.record_delete_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_without_a_checked_state_cannot_refuse_a_historical_value(
    store, monkeypatch
):
    write = AsyncMock()
    monkeypatch.setattr(handlers, "_write_tombstone_row", write)
    check = _check()
    check.pop("checked_state_sha256")
    out = await handlers.rerun_delete_check(check)
    assert out is not None and out.reason == "version_changed"
    assert store.record_delete_check.call_args.kwargs == {"done": True}
    write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True])
async def test_a_foreign_row_at_the_intended_tombstone_version_is_preserved(
    store, monkeypatch, deleted
):
    foreign = _head("second", 20)
    if deleted:
        foreign = foreign.model_copy(
            update={
                "tombstoned_at": datetime(2026, 1, 2),
                "source_trace": "memory.delete_version:9",
            }
        )
    history = {10: _head(), 20: foreign}

    async def fetch(org, namespace, pairs, **kwargs):
        return [history[version] for key, version in pairs if version in history]

    store.fetch_version_rows.side_effect = fetch
    monkeypatch.setattr(handlers, "_after_checked", _AFTER_CHECKED)
    monkeypatch.setattr(
        store,
        "versions_above",
        AsyncMock(
            return_value={
                ("agent", "-", "-", "key"): [(20, deleted, 9 if deleted else 0, "", False)],
            }
        ),
    )
    lift, retire = AsyncMock(), AsyncMock()
    monkeypatch.setattr(handlers, "_write_above", lift)
    monkeypatch.setattr(handlers, "_retire_derived", retire)
    out = await handlers.rerun_delete_check(_check())
    assert out is not None and not out.tombstoned
    assert out.found is (not deleted)
    assert out.reason == ("" if deleted else "version_changed")
    lift.assert_awaited_once()
    assert lift.call_args.args[0].value == "second"
    retire.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_governance_record_answers_its_reason_and_defers_nothing(
    store, monkeypatch
):
    """Fails when a delete whose governance record could not be written answers the
    deferred 503, or writes a `deferred` audit row: nothing was recorded or written, so the
    answer is the record's own refusal."""
    from contextlib import asynccontextmanager

    from server.core.errors import GovernanceOutboxUnavailable
    from server.core.store import governance_outbox
    from server.observability import audit
    from server.settings import settings

    @asynccontextmanager
    async def held(*key):
        yield

    async def refused(rows, **kwargs):
        raise OSError("outbox down")

    tombstone, emitted = AsyncMock(), AsyncMock()
    monkeypatch.setattr(handlers.key_write_lock.key_write_locks, "hold", held)
    monkeypatch.setattr(settings, "governance_journal_store", "bucket")
    monkeypatch.setattr(governance_outbox, "insert_ch", refused)
    monkeypatch.setattr(handlers, "_write_tombstone_row", tombstone)
    monkeypatch.setattr(audit, "emit", emitted)
    fields = {"checked", "tombstone", "checked_state_sha256"}
    delete = MemoryDeleteVersionInput(
        **{k: v for k, v in _check().items() if k not in fields}, version=10
    )
    with pytest.raises(GovernanceOutboxUnavailable) as raised:
        await handlers.handle_memory_delete_version(delete)
    assert raised.value.extra["reason"] == "governance_outbox_unavailable"
    store.record_delete_check.assert_not_awaited()
    tombstone.assert_not_awaited()
    emitted.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [True, False])
async def test_the_recovery_after_a_refused_tombstone_runs_inside_its_removal(
    store, monkeypatch, recovered
):
    """Fails when the recovery after a refused tombstone runs outside the removal: under the
    Postgres authority its record would be written on its own after the recovered tombstone,
    or lost to a failed write, and its ClickHouse writes would not be quorum writes. A
    tombstone the recovery writes commits the record; one that finds the key moved on
    writes none."""
    from server.core import ch, governance_journal
    from server.core.store import governance_outbox
    from server.settings import settings

    written: list[str] = []

    async def insert_pg(rows, *, conn):
        written.extend(f"{r['kind']}{' in tx' if conn is not None else ''}" for r in rows)

    async def rerun(check, *, owes_job=False):
        assert owes_job and ch.quorum_writes_var.get() is True
        assert "loom.memory" in governance_journal.scope_tables()
        if not recovered:
            return MemoryDeleteVersionOutput(tombstoned=False, reason="version_changed")
        await governance_journal.commit_pending(object())  # the recovered tombstone's commit
        return MemoryDeleteVersionOutput(tombstoned=True, version=21)

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    monkeypatch.setattr(
        handlers,
        "_write_tombstone_row",
        AsyncMock(side_effect=pg_memory.AdmissionContendedError("head changed")),
    )
    monkeypatch.setattr(handlers, "rerun_delete_check", rerun)
    fields = {"checked", "tombstone", "checked_state_sha256"}
    delete = MemoryDeleteVersionInput(
        **{k: v for k, v in _check().items() if k not in fields}, version=10
    )
    out = await handlers._delete_version_locked(
        delete, rows.Identity(org="org", namespace="ns", agent="agent")
    )
    assert out.tombstoned is recovered
    assert written == (["memory.delete_version in tx"] if recovered else [])


def _without_recheck_columns(row: rows.MemoryRow) -> rows.MemoryRow:
    """`row` as a build without the recheck columns models it."""
    from pydantic import create_model

    fields = {
        name: (field.annotation, field)
        for name, field in rows.MemoryRow.model_fields.items()
        if not name.startswith("recheck_")
    }
    earlier = create_model("EarlierBuildRow", **fields)  # type: ignore[call-overload]
    return earlier(**row.model_dump(include=set(fields)))


def test_a_row_with_no_recheck_time_hashes_its_checked_state_as_a_build_without_the_columns():
    """Fails when the recheck columns enter the checked state of a row that sets none: a
    delete check one build records, a build on the other side of the upgrade recovers."""
    assert checked_state_sha256(_head()) == checked_state_sha256(_without_recheck_columns(_head()))


def _recovering(monkeypatch) -> AsyncMock:
    """The tombstone write of a recovery, which then finds the tombstone it wrote."""
    write = AsyncMock()
    tombstone = _head().model_copy(
        update={"tombstoned_at": datetime(2026, 1, 2), "source_trace": "memory.delete_version:10"}
    )
    monkeypatch.setattr(handlers, "_write_tombstone_row", write)
    monkeypatch.setattr(handlers, "_version_row", AsyncMock(return_value=tombstone))
    monkeypatch.setattr(handlers, "finish_delete_check", AsyncMock(return_value=None))
    return write


@pytest.mark.asyncio
async def test_recovery_writes_the_tombstone_a_build_without_the_recheck_columns_checked_for(
    store, monkeypatch
):
    write = _recovering(monkeypatch)
    earlier = checked_state_sha256(_without_recheck_columns(_head()))
    await handlers.rerun_delete_check({**_check(), "checked_state_sha256": earlier})
    write.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("now", ["same", "moved", "cleared"])
async def test_a_recheck_time_is_part_of_the_checked_state(store, monkeypatch, now):
    """A schedule changed at the same version is a state the check did not see: recovery
    writes no tombstone over it."""
    due = {"recheck_at": datetime(2026, 2, 1), "recheck_after_seconds": 86_400}
    checked = _head().model_copy(update=due)
    current = {
        "same": checked,
        "moved": checked.model_copy(update={"recheck_at": datetime(2026, 2, 2)}),
        "cleared": _head(),
    }[now]
    store.fetch_version_rows.return_value = [current]
    store.get_by_key.return_value = current
    write = _recovering(monkeypatch)
    out = await handlers.rerun_delete_check(
        {**_check(), "checked_state_sha256": checked_state_sha256(checked)}
    )
    if now == "same":
        write.assert_awaited_once()
    else:
        assert out is not None and out.reason == "version_changed"
        write.assert_not_awaited()


# ------------------------------------------------------------------ a withdrawal


async def _recovered_tombstone(store, monkeypatch, check) -> dict[str, Any]:
    """What the insert of the tombstone a recovery of `check` writes again is sent with:
    the recorded tombstone is missing from the key's history and the head is unchanged."""
    insert = AsyncMock(return_value=0)
    replacement = _head().model_copy(
        update={
            "version": 30,
            "tombstoned_at": datetime(2026, 1, 2),
            "source_trace": handlers._own_trace(check),
        }
    )
    monkeypatch.setattr(store, "insert_versions_over_heads", insert)
    monkeypatch.setattr(handlers, "_version_row", AsyncMock(return_value=replacement))
    monkeypatch.setattr(handlers, "finish_delete_check", AsyncMock(return_value=None))
    await handlers.rerun_delete_check(check)
    insert.assert_awaited_once()
    return dict(insert.call_args.kwargs)


@pytest.mark.asyncio
async def test_recovery_of_a_withdrawal_writes_no_refusal(store, monkeypatch):
    """Fails when the tombstone a withdrawal's recovery writes again records a refusal of
    the removed text, or is sent without the head compare: a withdrawal takes no forget
    fence, which is what brings the compare to a refusing delete."""
    sent = await _recovered_tombstone(store, monkeypatch, _check(refuse_value=0))
    assert (sent["refuse_values"], sent["exact"]) == (False, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choice", [{}, {"refuse_value": None}, {"refuse_value": 1}, {"refuse_value": True}]
)
async def test_a_check_without_the_choice_recovers_as_a_refusing_delete(store, monkeypatch, choice):
    """Fails when a check that holds no choice, a row or a job an older build wrote, or a
    null one, recovers without the refusal: a missing value fails toward the stronger
    promise."""
    sent = await _recovered_tombstone(store, monkeypatch, _check(**choice))
    assert (sent["refuse_values"], sent["exact"]) == (True, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", [False, True])
async def test_the_removal_record_names_a_withdrawal_and_a_deletes_is_unchanged(
    store, monkeypatch, withdraw
):
    """Fails when a withdrawal's governance record does not say so, or when a delete's
    body gains a key: a reader of the journal tells from the record whether the removal
    refused the text."""
    from server.core.store import governance_outbox
    from server.settings import settings

    recorded: list[dict[str, Any]] = []

    async def insert_ch(rows, **kwargs):
        recorded.extend(rows)

    monkeypatch.setattr(settings, "governance_journal_store", "bucket")
    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    monkeypatch.setattr(handlers, "_write_tombstone_row", AsyncMock())
    stands = MemoryDeleteVersionOutput(tombstoned=True, version=20)
    monkeypatch.setattr(handlers, "finish_delete_check", AsyncMock(return_value=stands))
    out = await handlers._delete_version_locked(
        _delete(withdraw_version=withdraw), rows.Identity(org="org", namespace="ns", agent="agent")
    )
    assert out == stands
    (record,) = recorded
    body = {"ids": [_head().memory_id], "version": 10}
    assert record["kind"] == "memory.delete_version"
    assert json.loads(record["body"]) == ({**body, "withdrawn": True} if withdraw else body)


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", [False, True])
async def test_the_first_tombstone_carries_the_calls_choice_and_the_head_compare(
    store, monkeypatch, withdraw
):
    """Fails when the delete's own tombstone refuses for a withdrawal or not for a delete,
    when either is sent without the head compare, or when the check it records, which a
    recovery reads, holds another choice than the call's."""
    write = AsyncMock()
    monkeypatch.setattr(handlers, "_write_tombstone_row", write)
    monkeypatch.setattr(handlers, "finish_delete_check", AsyncMock(return_value=None))
    await handlers._delete_version_locked(
        _delete(withdraw_version=withdraw), rows.Identity(org="org", namespace="ns", agent="agent")
    )
    sent = write.call_args.kwargs
    assert (sent["refuse_value"], sent["exact"]) == (not withdraw, True)
    recorded = store.record_delete_check.call_args.args[0]
    assert recorded["refuse_value"] is (not withdraw)


def test_a_build_without_the_field_reads_it_as_a_misspelling_of_version() -> None:
    """A build without the field refuses an unknown argument of a writing op that is a
    close match of a field it declares, and serves any other, naming it in
    `ignored_args`. Served, a withdrawal would be a refusing delete, so the field's name
    must be one that build refuses: fails when the name is no match of `version`."""
    known = sorted(f for f in MemoryDeleteVersionInput.model_fields if f != "withdraw_version")

    assert "withdraw_version" in MemoryDeleteVersionInput.model_fields
    assert closest_field("withdraw_version", known) == "version"
    # A name without the word is served by that build: it has no guess for it.
    assert closest_field("withdraw", known) is None


# ------------------------------------------------- the other choice's tombstone


def _tombstone(version: int, *, withdrawn: bool) -> rows.MemoryRow:
    """A tombstone memory.delete_version wrote over version 10 of the head, by a delete
    or by a withdrawal."""
    return _head().model_copy(
        update={
            "version": version,
            "tombstoned_at": datetime(2026, 1, 2),
            "source_trace": handlers.delete_version_trace(10, withdrawn=withdrawn),
        }
    )


def _history(store, monkeypatch, *tombstones: rows.MemoryRow) -> None:
    """The key's history as the store reads it: the head at version 10 and `tombstones`
    above it, through the real split of the versions after the checked one."""
    history = {10: _head(), **{t.version: t for t in tombstones}}

    async def fetch(org, namespace, pairs, **kwargs):
        return [history[version] for _key, version in pairs if version in history]

    above = [
        (t.version, True, 10, "", t.source_trace.startswith("memory.withdraw_version:"))
        for t in sorted(tombstones, key=lambda t: -t.version)
    ]
    store.fetch_version_rows.side_effect = fetch
    monkeypatch.setattr(
        store, "versions_above", AsyncMock(return_value={("agent", "-", "-", "key"): above})
    )
    monkeypatch.setattr(handlers, "_after_checked", _AFTER_CHECKED)


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("withdraw", [False, True], ids=["a_delete", "a_withdrawal"])
async def test_a_tombstone_refused_over_the_other_choices_answers_not_found(
    store, monkeypatch, withdraw, authority
):
    """The other choice's removal of the version committed first, so this call's tombstone
    is refused by the head compare (under Postgres by the commit's head recheck, which
    orders another replica's removal). Fails when the call then stands on that tombstone:
    a delete would answer `tombstoned` with no refusal recorded and, under Postgres, keep
    a removal record that names no withdrawal, and a withdrawal would answer for a version
    whose text is refused. Fails too when it writes a tombstone of its own, copies the
    other's under its own marker, retires what the version derived or leaves its check
    open. Under the ClickHouse authority the record is written before the tombstone and
    stays: the journal holds one record of the call, which names its own choice."""
    from server.core import pg
    from server.core.store import governance_outbox
    from server.memory.store import pg_delete_checks
    from server.settings import settings

    records: list[str] = []
    kept: list[dict[str, Any]] = []
    closes: list[tuple[Any, ...]] = []

    async def insert_pg(rows, *, conn):
        records.extend(r["kind"] for r in rows)

    async def insert_ch(rows, **kwargs):
        kept.extend(rows)

    async def fetchval(sql, *args):
        closes.append((sql, *args))
        return 0

    if authority == "postgres":
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
        monkeypatch.setattr(handlers, "_history_in_clickhouse", AsyncMock())
        monkeypatch.setattr(pg, "fetchval", fetchval)
        monkeypatch.setattr(pg, "insert_bound_s", lambda: 0.0)
    else:
        monkeypatch.setattr(settings, "governance_journal_store", "bucket")
        monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    _history(store, monkeypatch, _tombstone(15, withdrawn=not withdraw))
    refused = AsyncMock(side_effect=pg_memory.AdmissionContendedError("head changed"))
    copy, retire = AsyncMock(), AsyncMock()
    monkeypatch.setattr(store, "insert_versions_over_heads", refused)
    monkeypatch.setattr(handlers, "_write_above", copy)
    monkeypatch.setattr(handlers, "_retire_derived", retire)
    out = await handlers._delete_version_locked(
        _delete(withdraw_version=withdraw), rows.Identity(org="org", namespace="ns", agent="agent")
    )
    assert (out.tombstoned, out.found, out.reason) == (False, False, "")
    # The one insert is the refused tombstone, sent with this call's own choice.
    assert refused.await_count == 1
    assert refused.call_args.kwargs["refuse_values"] is (not withdraw)
    copy.assert_not_awaited()
    retire.assert_not_awaited()
    if authority == "postgres":
        # Nothing was removed by this call: the record its commit would carry is dropped.
        assert records == []
        # The close is sent once, under the name of this call's own check: the job of
        # the removal that won, ready and not yet run, is not one it deletes.
        ((sql, org, _bound, name),) = closes
        assert sql == pg_delete_checks._CLOSE and org == "org"
        assert name == pg_delete_checks.dedup_key(_check(refuse_value=not withdraw))
        assert name != pg_delete_checks.job(_check(refuse_value=withdraw)).dedup_key
    else:
        assert store.record_delete_check.call_args.kwargs == {"done": True}
        # The record went to the outbox before the tombstone was sent, and nothing takes
        # it back: one record of the call, whose body holds `withdrawn` for a withdrawal
        # and no such key for a delete.
        (record,) = kept
        body = {"ids": [_head().memory_id], "version": 10}
        assert record["kind"] == "memory.delete_version"
        assert json.loads(record["body"]) == ({**body, "withdrawn": True} if withdraw else body)


@pytest.mark.asyncio
@pytest.mark.parametrize("finisher", ["worker", "retry"])
@pytest.mark.parametrize("withdraw", [False, True], ids=["a_delete", "a_withdrawal"])
@pytest.mark.parametrize("own", [False, True], ids=["no_own_tombstone", "an_own_tombstone"])
async def test_an_owed_check_stands_only_on_its_own_choices_tombstone(
    store, monkeypatch, finisher, withdraw, own
):
    """The recorded tombstone is missing and the other choice's is in the key's history,
    alone or under a tombstone a retry of this same removal wrote. Fails when the worker
    or a retry takes the other choice's tombstone for its check's (the check then stands
    with the wrong promise about the text), and when it does not stand on its own."""
    tombstones = [_tombstone(25, withdrawn=not withdraw)]
    if own:
        tombstones.append(_tombstone(30, withdrawn=withdraw))
    _history(store, monkeypatch, *tombstones)
    write, retire = AsyncMock(), AsyncMock(return_value=(0, 0))
    monkeypatch.setattr(handlers, "_write_tombstone_row", write)
    monkeypatch.setattr(handlers, "_write_above", AsyncMock())
    monkeypatch.setattr(handlers, "_retire_derived", retire)
    monkeypatch.setattr(handlers.webhooks, "announce", AsyncMock(return_value=False))
    check = _check(refuse_value=0 if withdraw else 1)
    if finisher == "worker":
        out = await handlers.rerun_delete_check(check)
    else:
        store.get_by_key.return_value = None
        find = AsyncMock(return_value={**check, "done": 0})
        monkeypatch.setattr(store, "find_delete_check", find)
        out = await handlers._delete_version_locked(
            _delete(withdraw_version=withdraw),
            rows.Identity(org="org", namespace="ns", agent="agent"),
        )
        # The retry looks up the check of its own choice.
        assert find.await_args.kwargs == {"checked": 10, "refuse_value": not withdraw}
    write.assert_not_awaited()
    handlers._write_above.assert_not_awaited()
    assert store.record_delete_check.call_args.kwargs == {"done": True}
    if own:
        assert out is not None and (out.tombstoned, out.version) == (True, 30)
        assert retire.call_args.kwargs["version"] == 30
    else:
        assert out is not None and (out.tombstoned, out.found, out.reason) == (False, False, "")
        retire.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("withdrawn", "expected"),
    [
        # A delete's check: its own tombstones 20 (the recorded one) and 30; the
        # withdrawal's 25 is set aside beside them, and 12 is a later write.
        (False, ([30], [12])),
        # A withdrawal's check: only 25 is its own, so the delete's are set aside.
        (True, ([25], [12])),
        # Either choice's removal of the version: what its chunks' read asks.
        (None, ([30, 25], [12])),
    ],
)
async def test_the_split_counts_only_the_checks_own_choice(store, monkeypatch, withdrawn, expected):
    """Fails when a check counts the other choice's tombstone of its version as its own,
    or counts it as another remover's beside a tombstone of its own."""
    above = [(30, True, 10, "", False), (25, True, 10, "", True), (20, True, 10, "", False)]
    above.append((12, False, 0, "sha", False))
    monkeypatch.setattr(
        store, "versions_above", AsyncMock(return_value={("agent", "-", "-", "key"): above})
    )
    split = await _AFTER_CHECKED(_head(), checked=10, tombstone=20, withdrawn=withdrawn)
    assert split == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawn", [False, True])
async def test_the_other_choices_tombstone_alone_is_another_removers(store, monkeypatch, withdrawn):
    """Fails when a check with no tombstone of its own in the key's history sets the other
    choice's aside: nothing would then be left above the checked version, and the check
    would write its own tombstone over a key the other removal already took."""
    above = [(25, True, 10, "", not withdrawn)]
    monkeypatch.setattr(
        store, "versions_above", AsyncMock(return_value={("agent", "-", "-", "key"): above})
    )
    split = await _AFTER_CHECKED(_head(), checked=10, tombstone=20, withdrawn=withdrawn)
    assert split == ([], [25])


@pytest.mark.asyncio
async def test_a_chunk_read_counts_either_choices_tombstone_as_the_removal(store, monkeypatch):
    """The other choice's tombstone of the version sits above a write this delete's check
    has not put back yet. Fails when the read of the chunks search still serves asks the
    split for one choice: the write under that tombstone would then read as the key's
    newest value, and its chunks would come back for a key whose head is a tombstone."""
    above = [(25, True, 10, "", True), (20, True, 10, "", False), (12, False, 0, "sha", False)]
    monkeypatch.setattr(
        store, "versions_above", AsyncMock(return_value={("agent", "-", "-", "key"): above})
    )
    monkeypatch.setattr(handlers, "_after_checked", _AFTER_CHECKED)
    newer = AsyncMock(return_value=_head().model_copy(update={"version": 12}))
    monkeypatch.setattr(handlers, "_version_row", newer)
    assert await handlers._own_newer_chunks(_head(), tombstone=20) == frozenset()
    newer.assert_not_awaited()
