"""Every statement on the governance outbox, in ClickHouse and in Postgres
(`server/core/governance_journal.py`). `committed_at` is never sent: the store's clock
stamps it (ClickHouse `DEFAULT now64(6)`, Postgres `DEFAULT clock_timestamp()`), so the
drainer reads one clock."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final

from server.core import election_fence, org_move, pg
from server.core.ch import CHClient, decision_reads, decision_settings, get_client
from server.core.datetimes import as_aware_utc

TABLE: Final = "loom.governance_outbox"
COLUMNS: Final = (
    "record_id",
    "org",
    "namespace",
    "kind",
    "effect",
    "filed_on",
    "change_id",
    "actor",
    "config_generation",
    "body",
    "agent",
    "user_id",
    "session_id",
)

# One row per record id: a record written again (a removal's commit retried, its
# fallback after a failed commit) keeps the first.
INSERT_PG: Final = f"""
INSERT INTO {TABLE} ({", ".join(COLUMNS)})
SELECT * FROM unnest($1::uuid[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[],
    $7::text[], $8::text[], $9::text[], $10::text[], $11::text[], $12::text[], $13::text[])
ON CONFLICT (org, record_id) DO NOTHING
"""


async def insert_ch(rows: list[dict[str, Any]], *, ch: CHClient | None = None) -> None:
    """The rows, one insert; the caller holds `ch.quorum_writes()`."""
    await (ch or get_client()).insert(TABLE, rows)


async def insert_pg(rows: list[dict[str, Any]], *, conn: Any | None) -> None:
    """The rows, one statement: on `conn`, in the caller's transaction, or else in a
    transaction of its own."""
    args = [[r[c] for r in rows] for c in COLUMNS]
    if conn is None:
        await pg.execute_in_transaction(INSERT_PG, *args)
    else:
        await conn.execute(INSERT_PG, *args)


# -- the drainer's reads and drops (server/workers/governance_journal_drainer.py) -----------
# Each read is in (committed_at, record_id) order, the outbox's sort key, and sends no
# sequential-consistency setting: the drainer's hold-back covers a replica behind.

# The columns a journal record carries, in the order the drainer reads them.
READ_COLUMNS: Final = (
    "record_id",
    "committed_at",
    "org",
    "namespace",
    "kind",
    "effect",
    "filed_on",
    "change_id",
    "actor",
    "config_generation",
    "agent",
    "user_id",
    "session_id",
    "body",
)
_READ: Final = ", ".join(READ_COLUMNS)

READ_SINCE_CH: Final = f"""
SELECT {_READ}
FROM {TABLE}
WHERE committed_at >= {{from_t:DateTime64(6)}}
  AND (committed_at, record_id) > ({{after_t:DateTime64(6)}}, {{after_id:UUID}})
ORDER BY committed_at, record_id
LIMIT {{limit:UInt32}}
"""
READ_SINCE_PG: Final = f"""
SELECT {_READ}
FROM {TABLE}
WHERE committed_at >= $1 AND (committed_at, record_id) > ($2, $3::uuid)
ORDER BY committed_at, record_id
LIMIT $4
"""
WINDOW_COUNT_CH: Final = (
    f"SELECT count() AS n FROM {TABLE} "
    "WHERE committed_at >= {a:DateTime64(6)} AND committed_at < {b:DateTime64(6)}"
)
WINDOW_COUNT_PG: Final = (
    f"SELECT count(*) AS n FROM {TABLE} WHERE committed_at >= $1 AND committed_at < $2"
)
WINDOW_IDS_CH: Final = (
    f"SELECT record_id, committed_at FROM {TABLE} "
    "WHERE committed_at >= {a:DateTime64(6)} AND committed_at < {b:DateTime64(6)} "
    "AND (committed_at, record_id) > ({after_t:DateTime64(6)}, {after_id:UUID}) "
    "ORDER BY committed_at, record_id LIMIT {limit:UInt32}"
)
WINDOW_IDS_PG: Final = (
    f"SELECT record_id, committed_at FROM {TABLE} "
    "WHERE committed_at >= $1 AND committed_at < $2 AND (committed_at, record_id) > ($3, $4::uuid) "
    "ORDER BY committed_at, record_id LIMIT $5"
)
# The oldest day that holds a row: an active part's partition (`toDate(committed_at)`).
OLDEST_DAY_CH: Final = (
    "SELECT min(partition_id) AS day FROM system.parts "
    "WHERE database = currentDatabase() AND table = 'governance_outbox' AND active"
)
# The orgs the Postgres day check and its delete leave out: a state that refuses work
# (`org_move.REFUSES_WORK`), where a move's fence refuses the delete, but for a `moved` row
# whose move has ended here (removal or an abort cleared its `move_id`). The cell keeps the
# outbox, and its day delete takes that org's rows as any org's, as the ClickHouse
# partition drop does; the fence passes that delete.
_FENCED_TENANCY: Final = (
    f"FROM loom.tenancy t WHERE t.state IN ({org_move.sql_list(org_move.REFUSES_WORK)}) "
    "AND NOT (t.state = 'moved' AND t.move_id IS NULL)"
)
FENCED_PG: Final = f"SELECT t.org {_FENCED_TENANCY}"
_UNFENCED: Final = (
    f'NOT EXISTS (SELECT 1 {_FENCED_TENANCY} AND t.org = governance_outbox.org COLLATE "C")'
)
# ORDER BY and LIMIT, not min(): Postgres reads min() over the leave-out's anti join by a
# scan of the whole table instead of the index.
OLDEST_DAY_PG: Final = (
    f"SELECT committed_at AS day FROM {TABLE} WHERE {_UNFENCED} ORDER BY committed_at LIMIT 1"
)
DAY_IDS_CH: Final = (
    f"SELECT record_id, committed_at FROM {TABLE} "
    "WHERE committed_at >= {a:DateTime64(6)} AND committed_at < {b:DateTime64(6)} "
    "AND record_id > {after:UUID} ORDER BY record_id LIMIT {limit:UInt32}"
)
# The day's check leaves out the orgs a move fenced when it began ($5), and so does the
# day's delete: it deletes only rows the check read.
DAY_IDS_PG: Final = (
    f"SELECT record_id, committed_at FROM {TABLE} "
    "WHERE committed_at >= $1 AND committed_at < $2 AND record_id > $3::uuid "
    "AND org <> ALL($5::text[]) ORDER BY record_id LIMIT $4"
)
ROWS_BY_ID_CH: Final = f"""
SELECT {_READ}
FROM {TABLE}
WHERE committed_at >= {{a:DateTime64(6)}} AND committed_at < {{b:DateTime64(6)}}
  AND record_id IN {{ids:Array(UUID)}}
ORDER BY committed_at, record_id
"""
ROWS_BY_ID_PG: Final = f"""
SELECT {_READ}
FROM {TABLE}
WHERE committed_at >= $1 AND committed_at < $2 AND record_id = ANY($3::uuid[])
ORDER BY committed_at, record_id
"""
# A whole day once the journal holds every row of it; never a row's own delete.
DROP_DAY_CH: Final = (
    "ALTER TABLE loom.governance_outbox DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
UNDRAINED_CH: Final = (
    f"SELECT count() AS n, min(committed_at) AS oldest FROM {TABLE} "
    "WHERE committed_at > {w:DateTime64(6)}"
)
UNDRAINED_PG: Final = (
    f"SELECT count(*) AS n, min(committed_at) AS oldest FROM {TABLE} WHERE committed_at > $1"
)
# The clock that stamps committed_at.
NOW_CH: Final = "SELECT now64(6) AS now"
NOW_PG: Final = "SELECT clock_timestamp() AS now"
REPLICA_DELAY_CH: Final = (
    "SELECT max(absolute_delay) AS delay FROM system.replicas "
    "WHERE database = currentDatabase() AND table = 'governance_outbox'"
)
# The rows of one verified day, under the workers term: a deposed term deletes nothing.
# It leaves out the orgs the check left out ($3), and an org fenced since, whose fence
# would refuse the delete.
_DELETE_DAY_PG: Final = (
    f"DELETE FROM {TABLE} WHERE committed_at >= $1 AND committed_at < $2 "
    f"AND org <> ALL($3::text[]) AND {_UNFENCED} AND {election_fence.fence(4, 5)}"
)
# The zero UUID, which sorts before every record id: a page that starts at a time.
FIRST_ID: Final = "00000000-0000-0000-0000-000000000000"


# The earliest time a ClickHouse DateTime64 parameter here is sent as: a read "from the
# start" (datetime.min) begins before every row.
_CH_FLOOR: Final = datetime(1970, 1, 1, tzinfo=UTC)


def _ch_time(value: datetime) -> datetime:
    """A time as ClickHouse takes a DateTime64 parameter: naive UTC, from _CH_FLOOR on."""
    return max(as_aware_utc(value), _CH_FLOOR).replace(tzinfo=None)


def _row(raw: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    out["record_id"] = str(out["record_id"])
    out["committed_at"] = as_aware_utc(out["committed_at"])
    return out


async def read_since(
    from_t: datetime,
    after: tuple[datetime, str],
    limit: int,
    *,
    in_pg: bool,
    ch: CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` rows committed at or after `from_t` and after `after` (a committed_at
    and a record id), in (committed_at, record_id) order."""
    if in_pg:
        rows = await pg.fetch(
            READ_SINCE_PG, as_aware_utc(from_t), as_aware_utc(after[0]), after[1], limit
        )
    else:
        params = {
            "from_t": _ch_time(from_t),
            "after_t": _ch_time(after[0]),
            "after_id": after[1],
            "limit": limit,
        }
        rows = await (ch or get_client()).query_all(READ_SINCE_CH, params)
    return [_row(r) for r in rows]


async def window_count(a: datetime, b: datetime, *, in_pg: bool, ch: CHClient | None = None) -> int:
    """How many rows were committed in [a, b): a decision read, since an equal count skips
    the window's straggler check."""
    if in_pg:
        return int(await pg.fetchval(WINDOW_COUNT_PG, a, b) or 0)
    with decision_reads():
        row = await (ch or get_client()).query_one(
            WINDOW_COUNT_CH, {"a": _ch_time(a), "b": _ch_time(b)}
        )
    return int((row or {}).get("n") or 0)


async def window_ids(
    a: datetime,
    b: datetime,
    after: tuple[datetime, str],
    limit: int,
    *,
    in_pg: bool,
    ch: CHClient | None = None,
) -> list[tuple[str, datetime]]:
    """Up to `limit` (record id, committed_at) of the rows committed in [a, b) after `after`
    (a committed_at and a record id), in (committed_at, record_id) order: a decision read,
    since an id it misses is never checked against the journal."""
    if in_pg:
        rows = await pg.fetch(WINDOW_IDS_PG, a, b, as_aware_utc(after[0]), after[1], limit)
    else:
        params = {
            "a": _ch_time(a),
            "b": _ch_time(b),
            "after_t": _ch_time(after[0]),
            "after_id": after[1],
            "limit": limit,
        }
        rows = await (ch or get_client()).query_all(
            WINDOW_IDS_CH, params, settings=decision_settings()
        )
    return [(str(r["record_id"]), as_aware_utc(r["committed_at"])) for r in rows]


async def rows_by_id(
    a: datetime, b: datetime, ids: list[str], *, in_pg: bool, ch: CHClient | None = None
) -> list[dict[str, Any]]:
    """The rows of `ids` committed in [a, b), in (committed_at, record_id) order: a decision
    read, since the day check drops an outbox day once each row it reads is journalled."""
    if not ids:
        return []
    if in_pg:
        rows = await pg.fetch(ROWS_BY_ID_PG, as_aware_utc(a), as_aware_utc(b), ids)
    else:
        params = {"a": _ch_time(a), "b": _ch_time(b), "ids": ids}
        rows = await (ch or get_client()).query_all(
            ROWS_BY_ID_CH, params, settings=decision_settings()
        )
    return [_row(r) for r in rows]


async def oldest_day(*, in_pg: bool, ch: CHClient | None = None) -> date | None:
    """The oldest UTC day that holds a row, None for an empty outbox."""
    if in_pg:
        oldest = await pg.fetchval(OLDEST_DAY_PG)
        return None if oldest is None else as_aware_utc(oldest).date()
    row = await (ch or get_client()).query_one(OLDEST_DAY_CH)
    day = str((row or {}).get("day") or "")
    return datetime.strptime(day, "%Y%m%d").date() if day.isdigit() and len(day) == 8 else None


async def fenced_orgs() -> list[str]:
    """The orgs the Postgres day check leaves out now: the drainer binds them into the day's
    reads and its delete, so the delete leaves out every org the check did."""
    return [str(r["org"]) for r in await pg.fetch(FENCED_PG)]


async def day_ids(
    day: date,
    after: str,
    limit: int,
    *,
    in_pg: bool,
    ch: CHClient | None = None,
    fenced: Sequence[str] = (),
) -> list[tuple[str, datetime]]:
    """Up to `limit` (record id, committed_at) of the rows of UTC `day` whose id is above
    `after`, in record id order: a decision read, the check before the day is dropped. In
    Postgres, none of the orgs in `fenced`."""
    a = datetime.combine(day, time.min, UTC)
    b = a + timedelta(days=1)
    if in_pg:
        rows = await pg.fetch(DAY_IDS_PG, a, b, after, limit, list(fenced))
    else:
        params = {"a": _ch_time(a), "b": _ch_time(b), "after": after, "limit": limit}
        rows = await (ch or get_client()).query_all(
            DAY_IDS_CH, params, settings=decision_settings()
        )
    return [(str(r["record_id"]), as_aware_utc(r["committed_at"])) for r in rows]


async def drop_day(day: date, *, ch: CHClient | None = None) -> None:
    """Drop UTC `day`'s ClickHouse partition, every row of which the journal holds."""
    await (ch or get_client()).execute(DROP_DAY_CH, {"partition_id": day.strftime("%Y%m%d")})


async def delete_journalled(day: date, fenced: Sequence[str]) -> None:
    """Delete UTC `day`'s rows, every one of which the journal holds, from the Postgres
    outbox, under the workers term: none of the orgs in `fenced`, which `day_ids` left out,
    nor of an org a move fences now."""
    a = datetime.combine(day, time.min, UTC)
    await pg.execute(
        _DELETE_DAY_PG, a, a + timedelta(days=1), list(fenced), *election_fence.fence_args()
    )


async def undrained(
    watermark: datetime, *, in_pg: bool, ch: CHClient | None = None
) -> tuple[int, datetime | None]:
    """How many rows were committed after `watermark`, and the oldest one's commit time."""
    if in_pg:
        row = await pg.fetchrow(UNDRAINED_PG, watermark)
    else:
        row = await (ch or get_client()).query_one(UNDRAINED_CH, {"w": _ch_time(watermark)})
    n = int((row or {}).get("n") or 0)
    oldest = (row or {}).get("oldest")
    return n, (as_aware_utc(oldest) if n and oldest is not None else None)


async def store_now(*, in_pg: bool, ch: CHClient | None = None) -> datetime:
    """The outbox store's clock, the one that stamps committed_at."""
    now: datetime
    if in_pg:
        now = await pg.fetchval(NOW_PG)
    else:
        now = ((await (ch or get_client()).query_one(NOW_CH)) or {})["now"]
    return as_aware_utc(now)


async def replica_delay(*, ch: CHClient | None = None) -> float:
    """Seconds the outbox's most delayed ClickHouse replica is behind; 0 with none."""
    row = await (ch or get_client()).query_one(REPLICA_DELAY_CH)
    return float((row or {}).get("delay") or 0)
