"""The audit chain's receipt stream and its removal markers (`loom.audit_removal_markers`):
the receipt seal of a window, the recount of many, the expiry coverage and the expired
markers the verifier writes. The removed receipts' markers (`erased`, `revoked`) are
written by every receipt delete before it runs (`server/erasure/store/removal_markers.py`);
the rules are in `server/insights/domain/audit_chain.py`.

Neither the seal nor the recount names an org, and neither receipt table is ordered by
time: a statement prunes by the monthly partition, by each part's `ts` range, which
ClickHouse keeps for the partition column, and by the ordinary table's `ts` minmax index.
The `ts` bounds are in PREWHERE, so the hashed columns are read only for granules holding
a record of the range. The window just closed lies in the newest, small parts, so a seal
reads little; once merges have joined a month's parts, the table's key scatters any
window over the whole month, and each statement reads the receipts of the months its
windows touch (`tests/unit/test_audit_receipt_stats.py` measures it). So a verifier pass
reads such a month once per statement:

- the recount, one statement per run, at most `RECOUNT_MAX_RUNS` runs, and 16 for a run
  of one window sealed past `ONE_PASS_MAX`, read by hash bucket;
- the seal, one statement per window sealed: one window a pass, the one just closed, but
  up to `audit_checkpoint_max_seal_per_pass` in a pass that catches up, and 16 for a
  window read by hash bucket (after a seal past `ONE_PASS_MAX`, with no receipt seal
  before it, or after its one statement failed).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.insights.domain import audit_chain as chain
from server.insights.domain.audit_checkpoints import Checkpoint
from server.settings import settings

log = logging.getLogger(__name__)

_IN_RANGE = "ts >= {ws:DateTime} AND ts < {we:DateTime}"
_MARKER_IN_RANGE = "record_ts >= {ws:DateTime} AND record_ts < {we:DateTime}"
# Each record of [ws, we) with its window, the 1-based index of the first of `ends` after
# it: the live records of both tables and the removed receipts' markers' hashes, as one
# distinct set, a marker with its reason.
_RECORDS = " UNION ALL ".join(
    [
        *(
            "SELECT arrayFirstIndex(e -> ts < e, {ends:Array(DateTime)}) AS w, "
            f"{chain.RECEIPT_HASH_SQL} AS h, 1 AS live, '' AS reason FROM {table} "
            f"PREWHERE {_IN_RANGE}"
            for table in chain.RECEIPT_TABLES
        ),
        "SELECT arrayFirstIndex(e -> record_ts < e, {ends:Array(DateTime)}) AS w, "
        "record_hash AS h, 0 AS live, CAST(reason AS String) AS reason "
        f"FROM {chain.MARKERS} WHERE {chain.REMOVED_SQL} AND {_MARKER_IN_RANGE}",
    ]
)


def _stats_sql(where: str) -> str:
    """Each window's bucket rows (records, live records, digest, the reasons its markers
    give) over `_RECORDS`, of the records the `where` clause keeps ('' for all)."""
    return (
        f"WITH recs AS ({_RECORDS}) "
        "SELECT w, substring(h, 1, 1) AS b, length(groupUniqArray(h)) AS n, "
        "uniqExactIf(h, live = 1) AS n_live, "
        "lower(hex(SHA256(arrayStringConcat(arraySort(groupUniqArray(h)))))) AS d, "
        "groupUniqArrayIf(reason, live = 0) AS reasons "
        f"FROM recs {where} GROUP BY w, b ORDER BY w, b"
    )


_STATS = _stats_sql("")
_STATS_BUCKET = _stats_sql("WHERE substring(h, 1, 1) = {b:String}")


async def _stats(
    params: dict[str, Any], *, bucketed: bool, ch: _CHClient
) -> dict[int, list[tuple[str, int, int, str, list[str]]]]:
    """The bucket rows of each window of one statement's range, by window index: in one
    statement, or with `bucketed` one statement per hash bucket."""
    if bucketed:
        rows = [
            r
            for b in chain.BUCKETS
            for r in await ch.query_all(_STATS_BUCKET, params={**params, "b": b})
        ]
    else:
        rows = await ch.query_all(_STATS, params=params)
    out: dict[int, list[tuple[str, int, int, str, list[str]]]] = defaultdict(list)
    for r in rows:
        reasons = [str(x) for x in r.get("reasons") or ()]
        out[int(r["w"])].append((str(r["b"]), int(r["n"]), int(r["n_live"]), str(r["d"]), reasons))
    return out


async def receipt_seal(
    window_start: datetime,
    window_end: datetime,
    *,
    expected: int | None,
    ch: _CHClient | None = None,
) -> chain.ReceiptObs:
    """The receipt stream of one window as the seal digests it: one statement, or one per
    hash bucket when the newest receipt seal before it (`expected`) held more than
    `ONE_PASS_MAX` records or there is none (`seal_bucketed`). A window read in one
    statement that fails, such as one grown far past the seal before it, is read again by
    bucket."""
    ch = ch or _default_client()
    params = {"ws": window_start, "we": window_end, "ends": [window_end]}
    if not chain.seal_bucketed(expected):
        try:
            return chain.receipt_obs((await _stats(params, bucketed=False, ch=ch)).get(1, []))
        except Exception as e:  # noqa: BLE001 — a window past one statement's memory is read by bucket
            log.warning(
                "audit chain: window %s read again by hash bucket: %s",
                window_start.isoformat(),
                type(e).__name__,
            )
    return chain.receipt_obs((await _stats(params, bucketed=True, ch=ch)).get(1, []))


async def receipt_stats_many(
    windows: Sequence[Checkpoint], *, max_runs: int | None = None, ch: _CHClient | None = None
) -> dict[datetime, chain.ReceiptObs]:
    """The receipt stream of each receipt-sealed window of `windows` (sorted), by window
    start, with each window's figures equal to `receipt_seal`'s: one statement per run of
    contiguous windows whose sealed counts fit `ONE_PASS_MAX` (`chain.runs`), so each
    record is hashed once; a window sealed past it alone, per hash bucket. With `max_runs`,
    the newest runs alone: a window before them is left out."""
    ch = ch or _default_client()
    bound = chain.ONE_PASS_MAX
    sealed = [cp for cp in windows if cp.receipts_digest]
    out: dict[datetime, chain.ReceiptObs] = {}
    runs = chain.runs(sealed, bound, lambda cp: cp.receipt_count)
    for run in runs if max_runs is None else runs[max(len(runs) - max_runs, 0) :]:
        params = {
            "ws": run[0].window_start,
            "we": run[-1].window_end,
            "ends": [cp.window_end for cp in run],
        }
        bucketed = len(run) == 1 and run[0].receipt_count > bound
        stats = await _stats(params, bucketed=bucketed, ch=ch)
        for i, cp in enumerate(run, 1):
            out[cp.window_start] = chain.receipt_obs(stats.get(i, []))
    return out


async def receipts_from(*, ch: _CHClient | None = None) -> datetime | None:
    """When the receipt stream starts (`RECEIPTS_FROM_SQL`); None when the ledger holds no
    row for it."""
    return chain.stream_start(await (ch or _default_client()).query_one(chain.RECEIPTS_FROM_SQL))


async def expiry_coverage(*, ch: _CHClient | None = None) -> dict[str, datetime | None]:
    """Each stream's expiry coverage: the newest expired marker's time, None for none."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT stream, max(record_ts) AS through FROM {chain.MARKERS} "
        "WHERE stream IN {streams:Array(String)} AND reason = 'expired' GROUP BY stream",
        params={"streams": list(chain.STREAMS)},
    )
    found = {str(r["stream"]): to_naive_utc(r["through"]) for r in rows}
    return {s: found.get(s) for s in chain.STREAMS}


async def write_expired(
    now: datetime,
    window_seconds: int,
    coverage: Mapping[str, datetime | None],
    *,
    ch: _CHClient | None = None,
) -> dict[str, datetime]:
    """Advance each stream's expiry coverage, the streams whose retention is set, to the
    last sealed window end at or before `EXPIRY_LEAD` past its retention's cut, at most one
    row per stream and pass (`expiry_due`); the coverage written, by stream."""
    days = {
        "audit": int(settings.retention_audit_log_days),
        "receipts": int(settings.retention_read_receipts_days),
    }
    cuts = {s: now - timedelta(days=d) + chain.EXPIRY_LEAD for s, d in days.items() if d > 0}
    if not cuts:
        return {}
    ch = ch or _default_client()
    ends = ", ".join(
        f"maxOrNullIf(window_end, window_end <= {{{s}:DateTime}}) AS {s}" for s in cuts
    )
    row = await ch.query_one(f"SELECT {ends} FROM loom.audit_checkpoints", params=cuts) or {}
    due: dict[str, datetime] = {}
    for stream in cuts:
        through = row.get(stream)
        if not isinstance(through, datetime):
            continue  # no sealed window ends at or before the cut
        through = to_naive_utc(through)
        if chain.expiry_due(through, coverage.get(stream), window_seconds):
            due[stream] = through
    if due:
        rows = [{"stream": s, "reason": "expired", "record_ts": t} for s, t in due.items()]
        await ch.insert(chain.MARKERS, rows)
    return due


async def drop_covered_removed(through: datetime, *, ch: _CHClient | None = None) -> int:
    """Delete the removed receipts' markers (`erased`, `revoked`) of the windows the receipt
    stream's expiry coverage has reached (`through`, a sealed window end): a recount there
    reads fewer records as lawful without them, so each is kept only until then, not for its
    TTL. A lightweight delete, sent only when there is one (a read by the table's key); the
    markers counted."""
    ch = ch or _default_client()
    where = f"{chain.REMOVED_SQL} AND record_ts < {{through:DateTime64(3)}}"
    params = {"through": through}
    row = await ch.query_one(
        f"SELECT count() AS n FROM {chain.MARKERS} WHERE {where}", params=params
    )
    n = int((row or {}).get("n") or 0)
    if n:
        # The table is named in the statement, where the mutation inventory's scan reads it.
        await ch.execute(
            f"DELETE FROM loom.audit_removal_markers WHERE {where} "
            "SETTINGS lightweight_deletes_sync = 0",
            params=params,
        )
    return n
