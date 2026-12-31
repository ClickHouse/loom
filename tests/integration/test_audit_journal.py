"""`loom compliance verify-chain --journal` on real stores (`server/cli/compliance_chain.py`):
checkpoint rows in ClickHouse matched against the governance journal's `audit.checkpoint`
records, run in this process.

Each case reads and writes tables of its own (`CREATE TABLE ... AS` the checkpoint table,
the outbox and the audit log), named in every statement this process sends, so no other
case's chain, outbox or verifier progress moves it, and the shared chain's positions do
not move. A record reaches the journal as the drainer appends it: the checkpoint leg's
change written to the outbox, read back by its id and appended to a bucket store whose
objects are held in memory (`tests/fixtures/governance`), signed and sealed as on a bucket.
"""

from __future__ import annotations

import contextlib
import json
import random
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import compliance_chain as cli
from server.core import ch as ch_module
from server.core import governance_journal
from server.core import governance_journal_store as journal_store
from server.core.store import governance_outbox
from server.insights.domain import audit_checkpoints as svc
from server.insights.domain import audit_verify as verify
from server.insights.store import audit as audit_repo
from server.insights.workers.audit_verifier import checkpoint_change
from server.settings import settings
from tests.fixtures.governance import (
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    restore_row,
)

pytestmark = pytest.mark.asyncio

COVERED = "2000-01-01T00:00:00.000000Z"
TABLES = ("audit_checkpoints", "governance_outbox", "audit_log")


class _Own:
    """The real client, with each shared table this case uses named as its own."""

    def __init__(self, real: Any, aliases: dict[str, str]) -> None:
        self.real, self.aliases = real, aliases

    def sql(self, value: str) -> str:
        for source, target in self.aliases.items():
            value = value.replace(source, target)
        return value

    async def query_one(self, sql: str, params: Any = None, **kwargs: Any) -> Any:
        return await self.real.query_one(self.sql(sql), params, **kwargs)

    async def query_all(self, sql: str, params: Any = None, **kwargs: Any) -> Any:
        return await self.real.query_all(self.sql(sql), params, **kwargs)

    async def execute(self, sql: str, params: Any = None, **kwargs: Any) -> Any:
        return await self.real.execute(self.sql(sql), params, **kwargs)

    async def insert(self, table: str, rows: Any, **kwargs: Any) -> Any:
        return await self.real.insert(self.sql(table), rows, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


@pytest.fixture
async def own(monkeypatch: pytest.MonkeyPatch, ch_target_required: None) -> AsyncIterator[_Own]:
    """This process under the ClickHouse authority with a bucket journal store, on tables
    of its own."""
    real = ch_module.get_client()
    await real.connect()
    tag = uuid.uuid4().hex[:12]
    aliases = {f"loom.{t}": f"loom.audit_journal_{tag}_{t}" for t in TABLES}
    stack = contextlib.AsyncExitStack()
    stack.push_async_callback(real.disconnect)
    async with stack:
        for source, target in aliases.items():
            await real.execute(f"CREATE TABLE {target} AS {source}")
            stack.push_async_callback(real.execute, f"DROP TABLE IF EXISTS {target}")
        client = _Own(real, aliases)
        monkeypatch.setattr(ch_module, "_ch", client)
        monkeypatch.setattr(settings, "storage_authority", "clickhouse")
        monkeypatch.setattr(settings, "governance_journal_store", "bucket")
        yield client


def _chain(n: int) -> list[svc.Checkpoint]:
    """`n` hourly windows in an hour of their own long ago, linked, each signed in name."""
    first = datetime(2003, 1, 1) + timedelta(hours=random.randrange(24 * 3000))
    out: list[svc.Checkpoint] = []
    for i in range(n):
        start = first + timedelta(hours=i)
        prev = out[-1].checkpoint_hash if out else ""
        sealed = svc.seal(start, start + timedelta(hours=1), i + 1, f"{i:064x}", prev)
        out.append(replace(sealed, note=f"note {i}\n", key_id="ak-1", receipts_digest="r" * 64))
    return out


def _row(cp: svc.Checkpoint) -> dict[str, Any]:
    return {
        "window_start": cp.window_start,
        "window_end": cp.window_end,
        "row_count": cp.row_count,
        "rows_digest": cp.rows_digest,
        "prev_checkpoint_hash": cp.prev_checkpoint_hash,
        "checkpoint_hash": cp.checkpoint_hash,
        "receipt_count": cp.receipt_count,
        "receipts_digest": cp.receipts_digest,
        "note": cp.note,
        "key_id": cp.key_id,
    }


async def _sealed(own: _Own, *cps: svc.Checkpoint) -> None:
    await own.insert("loom.audit_checkpoints", [_row(cp) for cp in cps])


async def _handed(*cps: svc.Checkpoint) -> list[str]:
    """Each checkpoint's record written to the outbox, as the checkpoint leg writes it."""
    return await governance_journal.record([checkpoint_change(cp) for cp in cps])


async def _appended(st: MemoryJournalStore, ids: list[str]) -> None:
    """The outbox rows of `ids` appended to the journal, as the drainer appends them."""
    rows = await governance_outbox.rows_by_id(
        datetime(2000, 1, 1, tzinfo=UTC), datetime.now(UTC) + timedelta(days=1), ids, in_pg=False
    )
    assert sorted(str(r["record_id"]) for r in rows) == sorted(ids)
    await st.append([journal_store.Pending.from_row(r) for r in rows])


async def _progress(monkeypatch: pytest.MonkeyPatch, through: datetime) -> None:
    """The verifier's progress row: every window to `through` handed to the outbox."""
    subject = json.dumps(
        verify.encode(
            verify.Progress(
                through=0, journalled_through=int(through.replace(tzinfo=UTC).timestamp())
            )
        )
    )

    async def latest(event: str, **_: Any) -> str:
        return subject

    monkeypatch.setattr(audit_repo, "latest_progress", latest)


async def _states(
    own: _Own, st: MemoryJournalStore, start: datetime, end: datetime
) -> list[tuple[Any, ...]]:
    read_at = await governance_outbox.store_now(in_pg=False, ch=own)
    cps = await audit_repo.checkpoints_between(start, end, ch=own)
    windows = [cli.WindowReport(cp.window_start, cp.window_end, "verified") for cp in cps]
    read = await cli.read_journal(st, start, end, cps, own, read_at=read_at)
    checked = cli.match(read, windows)
    assert checked.journal and not checked.journal_fault
    return [(w.start, w.state, w.journal) for w in checked.windows]


async def test_each_window_is_matched_against_the_journals_latest_record(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows read back from ClickHouse are the bodies the outbox stored and the journal
    sealed: matched; a row the journal holds another record of is a mismatch; a record
    whose row is gone is missing in ClickHouse; a row whose record waits in the outbox is
    pending; a row handed and held by neither is missing in the journal."""
    st = MemoryJournalStore()
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: st)
    await st.append([genesis_pending(journal_env(monkeypatch), coverage_start=COVERED)])
    a, b, c, d, e = _chain(5)
    await _sealed(own, a, b, d, e)
    await _appended(st, await _handed(a, replace(b, note="another note\n"), c))
    await _handed(d)  # waits in the outbox
    await _progress(monkeypatch, e.window_start)
    assert await _states(own, st, a.window_start, e.window_end) == [
        (a.window_start, "verified", "matched"),
        (b.window_start, "verified", "journal_mismatch"),
        (c.window_start, None, "ch_missing"),
        (d.window_start, "verified", "pending"),
        (e.window_start, "verified", "journal_missing"),
    ]


async def test_a_window_sealed_again_after_a_restore_reads_restored(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore took a window's row back and the verifier sealed it again with other
    contents: a second record. After the restore's record it is restored; with none
    between the two records, the journal was rewritten."""
    st = MemoryJournalStore()
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: st)
    ring = journal_env(monkeypatch)
    await st.append([genesis_pending(ring, coverage_start=COVERED)])
    a, b = _chain(2)
    again_a, again_b = (replace(cp, note="sealed again\n") for cp in (a, b))
    await _sealed(own, again_a, again_b)
    await _appended(st, await _handed(a, b))
    await _appended(st, await _handed(again_b))  # no restore between b's records
    await st.append([journal_store.Pending.from_row(restore_row(ring, a.window_start))])
    await _appended(st, await _handed(again_a))
    await _progress(monkeypatch, b.window_start)
    assert await _states(own, st, a.window_start, b.window_end) == [
        (a.window_start, "verified", "restored"),
        (b.window_start, "verified", "journal_rewrite"),
    ]


async def test_the_first_walk_of_a_newly_configured_store_matches_every_window(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store configured on a deployment that has sealed windows: the checkpoint leg's
    first walk hands every checkpoint, unsigned ones too, and once the drainer appended
    them each window matches."""
    from server.insights.workers import audit_verifier

    st = MemoryJournalStore()
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: st)
    await st.append([genesis_pending(journal_env(monkeypatch), coverage_start=COVERED)])
    cps = _chain(3)
    cps[1] = replace(cps[1], note="", key_id="")  # sealed before the key was set up
    await _sealed(own, *cps)
    progress = verify.Progress(through=0)
    assert await audit_verifier.journal_checkpoints(progress) == 3
    assert progress.journalled_through == int(cps[-1].window_start.replace(tzinfo=UTC).timestamp())
    await _appended(st, [checkpoint_change(cp).record_id for cp in cps])
    await _progress(monkeypatch, cps[-1].window_start)
    assert [s[2] for s in await _states(own, st, cps[0].window_start, cps[-1].window_end)] == [
        "matched"
    ] * 3


async def test_windows_sealed_while_the_store_is_down_wait_in_the_outbox_then_match(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the journal store down the checkpoint leg still hands its records, which only
    the outbox must take; the match refuses a store it cannot read. Once the store answers
    the windows are pending until the drainer appends their records, then matched."""
    from server.insights.workers import audit_verifier

    st = MemoryJournalStore()
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: st)
    await st.append([genesis_pending(journal_env(monkeypatch), coverage_start=COVERED)])
    cps = _chain(2)
    await _sealed(own, *cps)
    st.down = True
    assert await audit_verifier.journal_checkpoints(verify.Progress(through=0)) == 2
    start, end = cps[0].window_start, cps[-1].window_end
    with pytest.raises(cli.JournalUnreadable):
        await cli.read_keys(st)
    with pytest.raises(cli.JournalUnreadable):
        await cli.read_journal(st, start, end, cps, own, read_at=datetime.now(UTC))
    st.down = False
    await _progress(monkeypatch, cps[-1].window_start)
    assert [s[2] for s in await _states(own, st, start, end)] == ["pending"] * 2
    await _appended(st, [checkpoint_change(cp).record_id for cp in cps])
    assert [s[2] for s in await _states(own, st, start, end)] == ["matched"] * 2
