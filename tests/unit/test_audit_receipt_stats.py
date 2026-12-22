"""A recount of many receipt-sealed windows reads each window as its seal read it, in one
statement per run of contiguous windows, and a window too large for one grouped statement
reads the same one hash bucket at a time. On clickhouse-local."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.insights.domain import audit_chain as chain
from server.insights.domain import audit_checkpoints as svc
from server.insights.store import audit_markers
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed"
)

T0 = datetime(2026, 12, 1, 10, 0, 0)


class _Counted(KeptCH):
    def __init__(self, path: Path) -> None:
        super().__init__(
            path, ddl("read_receipts"), ddl("read_receipts_private"), ddl("audit_removal_markers")
        )
        self.reads = 0

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        self.reads += 1
        return await super().query_all(sql, params, **kw)


def _at(hour: int, minute: int = 0) -> datetime:
    return T0 + timedelta(hours=hour, minutes=minute)


def _receipt(at: datetime, key: str) -> dict[str, Any]:
    return {"ts": at, "org": "acme", "namespace": "team", "kind": "memory", "item_key": key}


async def _fill(ch: KeptCH) -> None:
    """Uneven windows: three receipts in the first, none in the second, a receipt and an
    erased marker in the third, and a receipt and a marker on the fourth's opening second."""
    await ch.insert(
        "loom.read_receipts",
        [_receipt(_at(0, 5), "a"), _receipt(_at(0, 50), "b"), _receipt(_at(2, 10), "c")],
    )
    await ch.insert(
        "loom.read_receipts_private", [_receipt(_at(0, 20), "d"), _receipt(_at(3), "e")]
    )
    await ch.insert(
        "loom.audit_removal_markers",
        [
            {
                "stream": "receipts",
                "reason": "erased",
                "record_ts": _at(2, 30),
                "record_hash": "a" * 64,
            },
            {
                "stream": "receipts",
                "reason": "erased",
                "record_ts": _at(3),
                "record_hash": "b" * 64,
            },
            # an expired marker and another stream's are no records
            {"stream": "receipts", "reason": "expired", "record_ts": _at(2, 40)},
            {
                "stream": "audit",
                "reason": "erased",
                "record_ts": _at(2, 45),
                "record_hash": "c" * 64,
            },
        ],
    )


async def _sealed(ch: KeptCH, hours: list[int]) -> list[svc.Checkpoint]:
    out = []
    for h in hours:
        cp = svc.seal(_at(h), _at(h + 1), 0, "", "")
        obs = await audit_markers.receipt_seal(cp.window_start, cp.window_end, ch=ch)
        out.append(replace(cp, receipt_count=obs.count, receipts_digest=obs.digest))
    return out


@pytest.mark.asyncio
async def test_one_statement_recounts_contiguous_windows_as_each_was_sealed(
    tmp_path: Path,
) -> None:
    ch = _Counted(tmp_path)
    await _fill(ch)
    cps = await _sealed(ch, [0, 1, 2, 3])
    assert [cp.receipt_count for cp in cps] == [3, 0, 2, 2]
    assert cps[1].receipts_digest == chain.receipts_digest({})
    ch.reads = 0
    many = await audit_markers.receipt_stats_many(cps, ch=ch)
    assert ch.reads == 1
    for cp in cps:
        assert (many[cp.window_start].count, many[cp.window_start].digest) == (
            cp.receipt_count,
            cp.receipts_digest,
        )
    assert [many[cp.window_start].erased_seen for cp in cps] == [0, 0, 1, 1]


@pytest.mark.asyncio
async def test_windows_apart_take_a_statement_each(tmp_path: Path) -> None:
    ch = _Counted(tmp_path)
    await _fill(ch)
    cps = await _sealed(ch, [0, 2])
    ch.reads = 0
    many = await audit_markers.receipt_stats_many(cps, ch=ch)
    assert ch.reads == 2
    assert [many[cp.window_start].digest for cp in cps] == [cp.receipts_digest for cp in cps]


@pytest.mark.asyncio
async def test_a_window_past_the_bound_reads_the_same_by_hash_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _Counted(tmp_path)
    await _fill(ch)
    (whole,) = await _sealed(ch, [0])
    monkeypatch.setattr(chain, "RECEIPT_ONE_PASS_MAX", 2)
    ch.reads = 0
    (bucketed,) = await _sealed(ch, [0])
    assert ch.reads == 1 + len(chain.BUCKETS)  # the count, then a statement per bucket
    assert bucketed == whole
    ch.reads = 0
    many = await audit_markers.receipt_stats_many([whole], ch=ch)
    assert ch.reads == len(chain.BUCKETS)
    assert (many[whole.window_start].count, many[whole.window_start].digest) == (
        whole.receipt_count,
        whole.receipts_digest,
    )
