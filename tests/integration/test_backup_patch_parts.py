"""`loom backup run` over lightweight-update patch parts, on a database pair of the test's
own (`_backup_database.own_database`).

A retention restamp's lightweight UPDATE leaves a patch part, which BACKUP does not copy.
The run folds and probes each group's tables first, so a restore holds the stamps the live
table answered at the backup's point; a row deleted before it stays deleted and a row
written after it is absent. While a run is open the restamp writes no patch part, and a
patch part written during the BACKUP anyway (the restamp bypassed, as a build that does
not know the pause writes one) takes the backup once more under a `-r1` path.

Skips without LOOM_CH_HOST, without the `backups` disk, and where the restamp of
`loom.documents` is a mutation (lightweight updates off): it then writes no patch part."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.cli import backup
from server.core import backup_points, patch_parts, replicas
from server.core.backup_groups import parse_path
from server.core.datetimes import naive_utc_now
from server.erasure.domain.retention_restamp import Entry, Statement
from server.erasure.store.retention_restamp import lightweight_update, restamp_sql
from server.erasure.workers import retention_restamp
from server.storage import retention_state
from tests.integration._backup_database import OwnDatabase, own_database  # noqa: F401 — a fixture

pytestmark = [pytest.mark.recovery, pytest.mark.oldest_clickhouse]

TABLE = "loom.documents"
ORG = "acme"


async def _lightweight(ch: Any) -> None:
    lightweight = await retention_state.lightweight_tables(ch)
    if retention_state.rewrite_path(TABLE, lightweight):
        pytest.skip("a restamp of loom.documents is a mutation here: it writes no patch part")


def _statement(days: int) -> Statement:
    """The restamp worker's statement for namespace `eng` of the org, at `days`."""
    return Statement((Entry(ORG, "eng", naive_utc_now(), days),))


async def _restamp(ch: Any, days: int) -> None:
    """The restamp's lightweight UPDATE, sent past the worker and so past its pause."""
    set_clause, where, params = restamp_sql(_statement(days), retention=True, warm=False)
    await lightweight_update(TABLE, set_clause, where, params, ch=ch)


async def _write(ch: Any, uris: list[str], days: int = 30) -> None:
    await ch.execute(
        f"INSERT INTO {TABLE} (org, namespace, source_uri, content, version, retention_days)"
        " SELECT {org:String}, 'eng', arrayJoin({uris:Array(String)}), 'a document', 1,"
        " {days:UInt16}",
        params={"org": ORG, "uris": uris, "days": days},
        settings={"async_insert": 0},
    )


async def _stamps(ch: Any) -> list[tuple[str, int]]:
    rows = await ch.query_all(
        f"SELECT source_uri, retention_days FROM {TABLE} FINAL WHERE org = {{org:String}}"
        " ORDER BY source_uri",
        params={"org": ORG},
    )
    return [(str(r["source_uri"]), int(r["retention_days"])) for r in rows]


async def _differing(ch: Any) -> int:
    patched = await patch_parts.patched_partitions([TABLE], ch=ch)
    return await patch_parts.probe(TABLE, patched.get(TABLE, []), ch=ch)


@pytest.mark.asyncio
async def test_a_restore_holds_the_restamped_stamps_and_no_deleted_or_later_row(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
) -> None:
    ch = own_database.ch
    await _lightweight(ch)
    await _write(ch, [f"doc://{i}" for i in range(5)])
    await ch.execute(
        f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND source_uri = 'doc://4'",
        params={"org": ORG},
        settings={"lightweight_deletes_sync": 2},
    )
    # No merge applies the patch before the run's fold: the probe tells it apart.
    await ch.execute(f"SYSTEM STOP MERGES {TABLE}")
    try:
        await _restamp(ch, 90)
        unfolded = await patch_parts.unfolded(cluster=await replicas.cluster(ch), ch=ch)
        assert TABLE in {u.table for u in unfolded}
        assert await _differing(ch) > 0
    finally:
        await ch.execute(f"SYSTEM START MERGES {TABLE}")
    assert await _stamps(ch) == [(f"doc://{i}", 90) for i in range(4)]

    paths = await asyncio.to_thread(
        own_database.backup_run, "governance", "memory", "content", full=True
    )
    await _write(ch, ["doc://later"])
    await asyncio.to_thread(own_database.lose)
    await asyncio.to_thread(own_database.restore, paths)
    assert await _stamps(ch) == [(f"doc://{i}", 90) for i in range(4)]


@pytest.mark.asyncio
async def test_a_restamp_while_a_run_is_open_writes_no_patch_part(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = own_database.ch
    await _lightweight(ch)
    await _write(ch, ["doc://0", "doc://1"])
    passes: list[dict[str, int]] = []
    other_backups = backup._other_backups

    async def a_restamp_pass_then(cluster: str, c: Any) -> bool:
        # Between the fold and the BACKUP: the run's `running` row is recorded.
        now = naive_utc_now()
        statements = [_statement(120)]
        retention = frozenset({retention_state.RETENTION})
        passes.append(
            await retention_restamp._run_lightweight(c, TABLE, statements, retention, now)
        )
        return await other_backups(cluster, c)

    monkeypatch.setattr(backup, "_other_backups", a_restamp_pass_then)
    out = await backup.run_group("content", full=True, quiet=True, ch=ch)
    assert passes == [{"restamped": 0, "paused_for_backup": 1}]
    assert (out.status, parse_path(out.path).retake) == ("completed", False)
    assert await _stamps(ch) == [("doc://0", 30), ("doc://1", 30)]
    # The run recorded its end, so the next pass restamps.
    assert not await backup_points.backup_running(ch)
    outcome = await retention_restamp._run_lightweight(
        ch, TABLE, [_statement(120)], frozenset({retention_state.RETENTION}), naive_utc_now()
    )
    assert outcome == {"restamped": 1}


@pytest.mark.asyncio
async def test_a_patch_part_written_during_the_backup_takes_it_once_more(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = own_database.ch
    await _lightweight(ch)
    await _write(ch, ["doc://0", "doc://1"])
    poll = backup._poll
    forced: list[datetime] = []

    async def a_patch_part_during_the_first(*args: Any, **kwargs: Any) -> tuple[str, str, int]:
        if not forced:
            forced.append(naive_utc_now())
            await _restamp(ch, 60)
            # The part log counts whole seconds and reads 5 s before a point: the retake's
            # point comes after that, so only the first attempt sees the part.
            await asyncio.sleep(6)
        return await poll(*args, **kwargs)

    monkeypatch.setattr(backup, "_poll", a_patch_part_during_the_first)
    out = await backup.run_group("content", full=True, quiet=True, ch=ch)
    assert (out.status, out.code) == ("completed", 0)
    assert out.path.endswith("-r1") and parse_path(out.path).retake
    (attempt,) = await backup_points.attempts("content", "failed", ch=ch)
    assert out.point is not None and attempt.point < out.point
    assert attempt.detail["error"].startswith("patch part patch-")
    assert attempt.detail["error"].endswith(
        f"on {TABLE} written during the backup; taking it again"
    )
    (done,) = await backup_points.attempts("content", "completed", ch=ch)
    assert done.detail["retaken"] is True and done.detail["path"] == out.path
    assert await _stamps(ch) == [("doc://0", 60), ("doc://1", 60)]
