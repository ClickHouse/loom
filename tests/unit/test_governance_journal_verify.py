"""Verification of the governance journal (`governance_journal_store.verify`,
`verify_range`, `anchor_seq`) over the bucket store's in-memory stand-in and the Postgres
store's: an untouched chain verifies, and each fault names its first record and reason;
a bucket object written over or removed fails whatever its header says; the key history
follows a rotation, and a control record that does not state its keys fails rather than
raises; a bucket object of 64 notes chains into the next."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import governance_journal as journal_cli
from server.core import audit_keys
from server.core import governance_journal_store as journal_store
from server.core.governance_journal_store import (
    KeyHistory,
    Pending,
    PostgresStore,
    StoredRecord,
    parse_note,
    verify,
    verify_range,
)
from tests.fixtures.governance import (
    AuditKeyRing,
    Clock,
    JournalPg,
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    outbox_row,
    rotation_pending,
)

T0 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)


@pytest.fixture
def ring(monkeypatch: pytest.MonkeyPatch) -> AuditKeyRing:
    return journal_env(monkeypatch)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(T0).install(monkeypatch)


def _rows(n: int, *, start: datetime = T0) -> list[Pending]:
    return [Pending.from_row(outbox_row(start + timedelta(seconds=i))) for i in range(n)]


def _chain(ring: AuditKeyRing, n: int = 5) -> MemoryJournalStore:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    asyncio.run(st.append(_rows(n)))
    return st


def _read(st: journal_store.JournalStore) -> list[StoredRecord]:
    async def go() -> list[StoredRecord]:
        return [r async for r in st.read()]

    return asyncio.run(go())


def _history(st: journal_store.JournalStore) -> KeyHistory:
    return asyncio.run(st.key_history())


def test_an_untouched_chain_verifies(ring: AuditKeyRing) -> None:
    st = _chain(ring)
    result = asyncio.run(verify_range(st))
    assert (result.ok, result.first, result.last, result.reason) == (True, 1, 6, "")


def test_an_altered_body_fails_its_signature(ring: AuditKeyRing) -> None:
    st = _chain(ring)
    records = _read(st)
    key = f"seq/{2:020d}"
    st.tamper(key, st.objects[key].replace(b'"namespace":"team"', b'"namespace":"tean"', 1))
    result = asyncio.run(verify_range(st))
    assert (result.broken_seq, result.broken_record, result.reason) == (
        2,
        records[1].record_id,
        "signature",
    )


def _notes(st: MemoryJournalStore, n: int) -> list[str]:
    """The notes of bucket object `n`."""
    return journal_store.split_notes(st.objects[f"seq/{n:020d}"].decode().partition("\n\n")[2])


@pytest.mark.parametrize(
    "write", ["fewer_notes", "lower_first_seq", "no_first_seq", "delete_marker"]
)
def test_a_head_object_written_over_fails_whatever_its_header_says(
    ring: AuditKeyRing, write: str
) -> None:
    """Fails when verification takes the head object's word for where the chain ends: a
    version written over it with fewer notes, a lower first seq or no first seq, or a
    delete marker over it, would cut records off a journal that still verifies."""
    st = _chain(ring)
    key = f"seq/{2:020d}"  # records 2 to 6
    notes = _notes(st, 2)
    if write == "delete_marker":
        st.delete(key)
    else:
        st.rewrite(
            key,
            {
                "fewer_notes": journal_store.object_bytes(2, T0, notes[:1]),
                "lower_first_seq": journal_store.object_bytes(1, T0, notes),
                "no_first_seq": journal_store.object_bytes(2, T0, notes).replace(
                    b"first-seq 2\n", b""
                ),
            }[write],
        )
    result = asyncio.run(verify_range(st.twin(read_only=True)))
    assert (result.ok, result.broken_seq, result.broken_record, result.reason) == (
        False,
        2,
        "",
        "overwritten",
    )


@pytest.mark.parametrize("case", ["lower_first_seq", "no_first_seq", "removed_outright"])
def test_an_object_listed_once_that_does_not_follow_fails(ring: AuditKeyRing, case: str) -> None:
    """Fails when verification stops at the seq the head object's header implies, or at
    the head the probe found: an object written once after the chain whose header goes
    back or names no first seq, or an object removed outright below the head, would cut
    the records after it off a journal that still verifies."""
    st = _chain(ring)
    records = _read(st)
    if case == "removed_outright":  # every version deleted, as once its retention ended
        asyncio.run(st.append(_rows(2, start=T0 + timedelta(minutes=1))))
        st.purge(f"seq/{2:020d}")
        expected: tuple[int, str, str] = (2, "", "gap")
    elif case == "lower_first_seq":
        st.rewrite(f"seq/{3:020d}", journal_store.object_bytes(2, T0, _notes(st, 2)[:1]))
        expected = (2, records[1].record_id, "gap")
    else:  # a note chained and signed as record 7, in an object that places it nowhere
        forged = asyncio.run(_forged(ring, records[-1], "ak-1"))
        data = journal_store.object_bytes(7, T0, [forged.note.decode()])
        st.rewrite(f"seq/{3:020d}", data.replace(b"first-seq 7\n", b""))
        expected = (7, forged.record_id, "malformed")
        with pytest.raises(journal_store.JournalUnavailable, match="names no first record"):
            asyncio.run(st.twin().append(_rows(1)))
    result = asyncio.run(verify_range(st.twin(read_only=True)))
    assert (result.ok, result.broken_seq, result.broken_record, result.reason) == (
        False,
        *expected,
    )


@pytest.mark.parametrize(
    "case", ["genesis_without_current_kid", "genesis_keys_not_a_list", "rotation_body_not_a_map"]
)
def test_a_control_record_that_does_not_state_its_keys_fails_rather_than_raises(
    ring: AuditKeyRing, case: str
) -> None:
    """Fails when the key history reads a control record's keys by subscript before any
    signature is checked: a tampered genesis or rotation whose note still parses would
    raise out of `loom reconcile` rather than name the record."""
    st = _chain(ring, 2)
    if case == "rotation_body_not_a_map":
        rotation = journal_store.control("rotation", journal_store.rotation_id("ak-2"), T0, {})
        bad = replace(rotation, record={**rotation.record, "body": "not a map"})
        asyncio.run(st.append([bad], kids=["ak-1"]))
        expected: tuple[int, str, str] = (4, bad.record_id, "unknown_key")
    else:
        old, new = {
            "genesis_without_current_kid": (b'"current_kid"', b'"current_kix"'),
            "genesis_keys_not_a_list": (b'"keys":[', b'"keys":7,"was":['),
        }[case]
        key = f"seq/{1:020d}"
        st.tamper(key, st.objects[key].replace(old, new, 1))
        expected = (1, "", "no_genesis")
    result = asyncio.run(verify_range(st.twin(read_only=True)))
    assert (result.ok, result.broken_seq, result.broken_record, result.reason) == (
        False,
        *expected,
    )


def test_reconcile_names_a_control_record_that_does_not_state_its_keys(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when such a record raises out of `loom reconcile` with a traceback: it exits
    4, naming the record, and applies nothing."""
    from server.cli import restore as cli_restore

    st = _chain(ring, 2)
    key = f"seq/{1:020d}"
    st.tamper(key, st.objects[key].replace(b'"current_kid"', b'"current_kix"', 1))
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **k: st.twin(read_only=True))
    assert asyncio.run(cli_restore.verify_journal(T0 + timedelta(days=1))) == 4
    assert "governance journal record 1 (): no_genesis" in capsys.readouterr().err


def test_a_deleted_record_is_a_gap_and_swapped_records_break_the_hash(
    ring: AuditKeyRing,
) -> None:
    records = _read(_chain(ring))
    history = journal_store.history_of(records[:1])
    gap = verify([*records[:2], *records[3:]], history, prev=None)
    assert (gap.broken_seq, gap.broken_record, gap.reason) == (4, records[3].record_id, "gap")
    swapped = [
        *records[:2],
        replace(records[3], seq=3, prev_hash=b""),
        replace(records[2], seq=4, prev_hash=b""),
    ]
    broken = verify(swapped, history, prev=None)
    assert (broken.broken_seq, broken.broken_record, broken.reason) == (
        3,
        records[3].record_id,
        "prev_hash",
    )


async def _forged(ring: AuditKeyRing, after: StoredRecord, kid: str) -> StoredRecord:
    notes = await journal_store._build_notes(
        _rows(1),
        seq=after.seq + 1,
        prev=hashlib.sha256(after.note).digest(),
        appended_at=after.appended_at,
        kids=[kid],
        history=KeyHistory(),
        data_key=bytes(32),
    )
    return journal_store._stored(notes[0][1], seq=after.seq + 1)


def test_a_record_under_a_key_the_history_lacks_is_an_unknown_key(ring: AuditKeyRing) -> None:
    st = _chain(ring)
    records = _read(st)
    ring.add("ak-forged", activate=False)
    forged = asyncio.run(_forged(ring, records[-1], "ak-forged"))
    result = verify([*records, forged], _history(st), prev=None)
    assert (result.broken_seq, result.broken_record, result.reason) == (
        7,
        forged.record_id,
        "unknown_key",
    )


def test_a_record_under_a_compromised_key_past_its_trusted_seq_fails(ring: AuditKeyRing) -> None:
    st = _chain(ring)
    records = _read(st)
    history = _history(st)
    marked = KeyHistory(
        tuple(replace(e, compromised_after=3) for e in history.entries), history.records
    )
    result = verify(records, marked, prev=None)
    assert (result.broken_seq, result.broken_record, result.reason) == (
        4,
        records[3].record_id,
        "compromised_key",
    )


def test_a_postgres_row_whose_id_column_differs_from_its_note_fails(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = JournalPg()
    db.install(monkeypatch)
    st = PostgresStore()
    asyncio.run(st.append([genesis_pending(ring, store="postgres")]))
    asyncio.run(st.append(_rows(3)))
    assert asyncio.run(verify_range(st)).ok
    db.rows[3]["record_id"] = uuid.uuid4()
    result = asyncio.run(verify_range(st))
    assert (result.broken_seq, result.broken_record, result.reason) == (
        3,
        str(db.rows[3]["record_id"]),
        "record_id_mismatch",
    )


def test_appended_at_never_decreases_while_committed_at_may(
    ring: AuditKeyRing, clock: Clock
) -> None:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    asyncio.run(st.append(_rows(2, start=T0)))
    asyncio.run(st.append(_rows(2, start=T0 - timedelta(days=3))))  # committed earlier
    assert asyncio.run(verify_range(st)).ok

    records = _read(st)
    notes = asyncio.run(
        journal_store._build_notes(
            _rows(1),
            seq=6,
            prev=hashlib.sha256(records[-1].note).digest(),
            appended_at=records[-1].appended_at - timedelta(seconds=1),
            kids=None,
            history=_history(st),
            data_key=bytes(32),
        )
    )
    late = journal_store._stored(notes[0][1], seq=6)
    result = verify([*records, late], _history(st), prev=None)
    assert (result.broken_seq, result.reason) == (6, "appended_at_decreased")


def test_a_chain_that_does_not_start_with_a_genesis_fails(ring: AuditKeyRing) -> None:
    st = _chain(ring)
    history = _history(st)
    notes = asyncio.run(
        journal_store._build_notes(
            _rows(1),
            seq=1,
            prev=bytes(32),
            appended_at=T0,
            kids=["ak-1"],
            history=history,
            data_key=bytes(32),
        )
    )
    first = journal_store._stored(notes[0][1], seq=1)
    result = verify([first], history, prev=None)
    assert (result.broken_seq, result.reason) == (1, "no_genesis")


def test_a_range_checks_the_whole_key_history_and_its_records_only(
    ring: AuditKeyRing, clock: Clock
) -> None:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    for i in range(6):
        clock.at = T0 + timedelta(hours=2 * i)
        asyncio.run(st.append(_rows(1, start=clock.at)))
    # Record 1 was appended at T0, records 2..7 2 h apart from T0.
    assert asyncio.run(journal_store.anchor_seq(st, T0)) == 1
    assert asyncio.run(journal_store.anchor_seq(st, T0 + timedelta(hours=5))) == 4
    assert asyncio.run(journal_store.anchor_seq(st, T0 + timedelta(days=9))) == 7

    key = f"seq/{3:020d}"  # record 3
    st.tamper(key, st.objects[key].replace(b'"namespace":"team"', b'"namespace":"tean"', 1))
    assert asyncio.run(verify_range(st, first=5)).ok
    broken = asyncio.run(verify_range(st, first=2))
    assert (broken.broken_seq, broken.reason, broken.first, broken.last) == (3, "signature", 2, 7)
    # The bucket's versions are checked from the object holding the record before the range.
    st.rewrite(key, st.objects[key])
    assert asyncio.run(verify_range(st, first=5)).ok
    broken = asyncio.run(verify_range(st, first=4))
    assert (broken.broken_seq, broken.reason) == (3, "overwritten")


@pytest.mark.parametrize("kind", ["bucket", "postgres"])
def test_the_key_history_and_coverage_follow_the_control_records(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    if kind == "postgres":
        JournalPg().install(monkeypatch)
        st: journal_store.JournalStore = PostgresStore()
    else:
        st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring, store=kind)]))
    asyncio.run(st.append(_rows(2)))
    coverage = journal_store.control(
        "coverage", journal_store.coverage_id(322), T0, {"since": 322, "fields": [], "paths": []}
    )
    asyncio.run(st.append([coverage]))
    assert _history(st).current_kid() == "ak-1"

    ring.add("ak-2", activate=False)
    asyncio.run(st.append([rotation_pending(ring, "ak-1", "ak-2")], kids=["ak-1", "ak-2"]))
    asyncio.run(st.append(_rows(1, start=T0 + timedelta(minutes=5))))

    history = _history(st)
    assert [(e.kid, e.from_seq) for e in history.entries] == [("ak-1", 1), ("ak-2", 5)]
    assert history.current_kid() == "ak-2"
    assert [r.kind for r in history.records] == ["genesis", "rotation"]
    assert [r.seq for r in asyncio.run(st.coverage())] == [4]
    last = _read(st)[-1]
    signers = parse_note(last.note.decode()).signers
    assert signers == (audit_keys.key_hash(ring.keys["ak-2"].public_key),)
    assert asyncio.run(verify_range(st)).ok


def test_a_full_bucket_object_chains_into_the_next_and_a_swap_inside_breaks_it(
    ring: AuditKeyRing,
) -> None:
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    asyncio.run(st.append(_rows(journal_store.NOTES_PER_OBJECT + 1)))
    second = st.objects[f"seq/{2:020d}"].decode()
    latest = journal_store.format_time(T0 + timedelta(seconds=63))
    assert second.startswith(f"first-seq 2\ncommitted-max {latest}\n\n")
    assert len(journal_store.split_notes(second.partition("\n\n")[2])) == 64
    assert st.objects[f"seq/{3:020d}"].startswith(b"first-seq 66\n")
    assert asyncio.run(verify_range(st)).ok

    header, _, rest = second.partition("\n\n")
    notes = journal_store.split_notes(rest)
    notes[10], notes[11] = notes[11], notes[10]
    st.tamper(f"seq/{2:020d}", journal_store.object_bytes(2, T0, notes))
    result = asyncio.run(verify_range(st))
    assert (result.broken_seq, result.reason) == (12, "prev_hash")


def test_a_writer_keeps_a_bounded_number_of_objects(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an append keeps each object it wrote: a drainer that never re-reads its
    key history would hold every record it ever appended."""
    monkeypatch.setattr(journal_store, "_FIRST_CACHE", 8)
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    for i in range(journal_store._OBJECT_CACHE * 3):
        asyncio.run(st.append(_rows(1, start=T0 + timedelta(seconds=i))))
    assert len(st._objects) <= journal_store._OBJECT_CACHE
    assert len(st._first) <= 8
    # A read bisects over objects whose first record it no longer keeps.
    assert [r.seq for r in _read(st)] == list(range(1, journal_store._OBJECT_CACHE * 3 + 2))
    assert asyncio.run(verify_range(st, first=5)).ok


@pytest.mark.parametrize("pg_store", [False, True], ids=["bucket", "postgres"])
def test_the_head_carries_the_latest_committed_at_not_the_last_records(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, pg_store: bool
) -> None:
    """Fails when the head's committed_at is the head record's own: a straggler appended
    last would take a new lease holder's watermark back past rows already journalled."""
    st: journal_store.JournalStore
    if pg_store:
        JournalPg().install(monkeypatch)
        st = PostgresStore()
    else:
        st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    asyncio.run(st.append(_rows(3)))
    done = asyncio.run(st.append(_rows(1, start=T0 - timedelta(days=2))))
    assert done.head is not None and done.head.committed_at == T0 + timedelta(seconds=2)
    fresh = st.twin(read_only=True) if isinstance(st, MemoryJournalStore) else st
    head = asyncio.run(fresh.head())
    assert head is not None and head.seq == 5
    assert head.committed_at == T0 + timedelta(seconds=2)


@pytest.mark.parametrize("pg_store", [False, True], ids=["bucket", "postgres"])
def test_an_append_of_held_records_appends_and_counts_none(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, pg_store: bool
) -> None:
    st: journal_store.JournalStore
    if pg_store:
        JournalPg().install(monkeypatch)
        st = PostgresStore()
    else:
        st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    rows = _rows(2)
    first = asyncio.run(st.append(rows))
    assert [p.record_id for p in first.items] == [p.record_id for p in rows]
    again = asyncio.run(st.append(rows))
    assert again.items == () and again.head == first.head


def test_a_writer_waiting_on_the_head_lock_signs_under_a_rotation_committed_before_it(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a Postgres append picks its key before it holds the head row: a writer
    that lost the lease mid-pass would sign under the old key after the new holder's
    rotation, and the chain would never verify again."""
    JournalPg().install(monkeypatch)
    holder, stale = PostgresStore(), PostgresStore()
    asyncio.run(holder.append([genesis_pending(ring, store="postgres")]))
    ring.add("ak-2", activate=False)
    signing, release = asyncio.Event(), asyncio.Event()
    sign = ring.sign_note

    async def held_sign(body: str, *, kids: list[str] | None = None) -> str:
        if kids == ["ak-1", "ak-2"]:  # the rotation, signed inside the holder's transaction
            signing.set()
            await release.wait()
        return await sign(body, kids=kids)

    monkeypatch.setattr(audit_keys, "sign_note", held_sign)

    async def race() -> None:
        rotation = asyncio.create_task(
            holder.append([rotation_pending(ring, "ak-1", "ak-2")], kids=["ak-1", "ak-2"])
        )
        await signing.wait()
        late = asyncio.create_task(stale.append(_rows(1)))
        for _ in range(20):  # the stale writer reaches the head lock and waits on it
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(rotation, late)

    asyncio.run(race())
    last = _read(stale)[-1]
    assert parse_note(last.note.decode()).signers == (
        audit_keys.key_hash(ring.keys["ak-2"].public_key),
    )
    assert asyncio.run(verify_range(stale)).ok


def test_export_writes_the_records_it_verified_and_not_one_appended_since(
    ring: AuditKeyRing, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the export reads the journal again up to its head as it is then: a record
    appended after the check would be written out unverified."""
    st = _chain(ring, 3)
    checked = verify_range

    async def then_appended(store: journal_store.JournalStore, **kw: Any) -> Any:
        result = await checked(store, **kw)
        await st.append(_rows(1, start=T0 + timedelta(minutes=1)))
        return result

    monkeypatch.setattr(journal_store, "open_store", lambda *a, **k: st)
    monkeypatch.setattr(journal_store, "verify_range", then_appended)
    assert asyncio.run(journal_cli.export(tmp_path)) == 0
    assert [p.name for p in sorted((tmp_path / "seq").iterdir())] == [
        f"{n:020d}" for n in range(1, 5)
    ]
    assert asyncio.run(st.head()).seq == 5  # type: ignore[union-attr]
    assert (tmp_path / "keys" / "ak-1.vkey").read_text() == ring.vkey("ak-1") + "\n"


def test_a_journal_table_without_the_grants_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    class Refused(Exception):
        sqlstate = "42501"

    failure = journal_store._pg_failure(Refused())
    assert failure is not None and "insufficient privilege" in failure.message
    assert journal_store._pg_failure(ValueError()) is None
