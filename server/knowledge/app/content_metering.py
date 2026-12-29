"""The hourly metering of content shards (docs/architecture/content-shards.md#metering).
Postgres authority only: only content shards hold `metering` rows.

A pass meters each shard no restore replaced, writing `metering` rows per namespace of an
org that takes work and whose `placement` row is not dropping or dropped:

- each full hour the search service's query log holds, once it is
  `content_metering_log_lag_seconds` old: the CPU of its selects that read the shard's
  database, to the org of their quota key and the namespaces their tag names
  (`ch.namespaces_tag`), split over those in proportion to their chunks on the shard,
  their `segments` rows, or evenly while those cannot be read. A statement that names none
  of the org's namespaces there, such as one of private work, whose tag is empty, is split
  so over every one of them;
- then, once an hour, its bytes on disk summed over the shard's tables, each table's
  apportioned by the namespace's row share of each part, and its chunks, its `segments`
  rows, as the levels of the hour it reads them in, with the shard's totals that placement
  reads (`content_load`): every table's bytes, the text bytes written in the hour before and
  the search CPU of the newest hour metered. An hour whose reads fail is tried again the
  next hour.

Each table read, including the chunks read for the search CPU split, runs at most
`content_metering_scan_seconds` and starts only while the pass has that long left. What a
pass has no time left for stays due for the next pass, which starts after the first shard
that ran out of time and reads only the tables of the hour this process has not read yet, so
a shard whose reads take longer than a pass is metered over several. Either measure is
metered whatever the other does.

Each hour's rows of a measure go out in one insert with the shard's marker row of that
hour, so a pass reads which hours are metered and writes none twice; a first pass reads
the last `content_metering_backfill_hours` hours of the log, and a pass at most as many.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from server.core import ch, content_directory, content_load, org_registry
from server.core.datetimes import utc_now
from server.knowledge.domain import content_metering as cm
from server.knowledge.store import content_metering as store
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

_HOUR = timedelta(hours=1)
# The `placement` states whose namespaces are metered: a dropping one's rows are being
# deleted, and a dropped one names no org.
_METERED = frozenset({"active", "draining", "restoring"})
# The table whose rows a namespace's chunks are.
_CHUNKS = "segments"

Key = tuple[int, int]

# Shard -> the hour whose stored bytes this process failed to meter on it: the next try
# waits for the next hour, so a table too large for its read is not read again every pass.
_stored_failed: dict[int, datetime] = {}
# Shard -> the hour a pass ran out of time on its stored bytes in, and the tables it read by
# then: the next pass in that hour reads only the rest.
_stored_read: dict[int, tuple[datetime, dict[str, list[store.TableShare]]]] = {}
# The key of the pass cursor that names the shard a pass ran out of time on.
_CUT = "cut"


@dataclass
class Result:
    # The shards whose hours the pass metered, and the hours of each measure it wrote.
    shards: int = 0
    stored_hours: int = 0
    search_hours: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "shards": self.shards,
            "stored_hours": self.stored_hours,
            "search_hours": self.search_hours,
        }


def search_hours(last: datetime | None, now: datetime) -> list[datetime]:
    """The full hours of the query log to meter after `last`, the newest one metered (None:
    none), up to the newest one `content_metering_log_lag_seconds` old by `now`: at most
    `content_metering_backfill_hours`, the oldest first, none older than that many hours."""
    lag = timedelta(seconds=settings.content_metering_log_lag_seconds)
    newest = store.hour_of(now - lag) - _HOUR
    room = settings.content_metering_backfill_hours
    first = newest - (room - 1) * _HOUR
    if last is not None:
        first = max(first, store.hour_of(last) + _HOUR)
    hours: list[datetime] = []
    at = first
    while at <= newest and len(hours) < room:
        hours.append(at)
        at += _HOUR
    return hours


@dataclass(frozen=True)
class _Namespaces:
    """The shard's metered namespaces: each one's names by (org_id, ns_id), its org's id by
    org, and each org's namespace ids by org id."""

    names: Mapping[Key, tuple[str, str]]
    org_ids: Mapping[str, int]
    of_org: Mapping[int, frozenset[int]]


def _namespaces(placed: Sequence[store.Placed], refused: Collection[str]) -> _Namespaces:
    names = {
        (p.org_id, p.ns_id): (p.org, p.namespace)
        for p in placed
        if p.state in _METERED and p.org and org_registry.takes_work(p.org, refused)
    }
    of_org: dict[int, set[int]] = defaultdict(set)
    for org_id, ns_id in names:
        of_org[org_id].add(ns_id)
    return _Namespaces(
        names,
        {org: org_id for (org_id, _), (org, _) in names.items()},
        {org_id: frozenset(ns) for org_id, ns in of_org.items()},
    )


def stored_rows(
    shares: Mapping[str, Sequence[store.TableShare]], spaces: _Namespaces, hour: datetime
) -> list[dict[str, object]]:
    """The hour's `stored_bytes` rows: one a metered namespace with bytes, its bytes in
    every table summed."""
    stored: dict[Key, int] = defaultdict(int)
    for found in shares.values():
        for s in found:
            stored[(s.org_id, s.ns_id)] += s.bytes
    return [
        store.row(*key, *spaces.names[key], cm.STORED_BYTES, n, hour=hour)
        for key, n in sorted(stored.items())
        if key in spaces.names and n > 0
    ]


def chunk_rows(
    segments: Sequence[store.TableShare], spaces: _Namespaces, hour: datetime
) -> list[dict[str, object]]:
    """The hour's `chunks` rows: one a metered namespace with chunks, its `segments` rows."""
    return [
        store.row(
            s.org_id, s.ns_id, *spaces.names[(s.org_id, s.ns_id)], cm.CHUNKS, s.rows, hour=hour
        )
        for s in sorted(segments, key=lambda s: (s.org_id, s.ns_id))
        if (s.org_id, s.ns_id) in spaces.names and s.rows > 0
    ]


def total_rows(
    shares: Mapping[str, Sequence[store.TableShare]],
    written: int,
    search_cpu: int,
    hour: datetime,
) -> list[dict[str, object]]:
    """The shard's totals of the hour (`content_load`): the bytes of every table's rows,
    those of namespaces not metered and the worker's own included, `written` and
    `search_cpu`. A total of 0 is left out, as the table would drop it."""
    stored = sum(s.bytes for found in shares.values() for s in found)
    totals = (
        (content_load.STORED, stored),
        (content_load.WRITTEN, written),
        (content_load.SEARCH_CPU, search_cpu),
    )
    return [store.row(0, 0, "", "", metric, n, hour=hour) for metric, n in totals if n > 0]


def search_rows(
    found: Sequence[store.SearchCpu],
    chunks: Mapping[Key, int],
    spaces: _Namespaces,
    hour: datetime,
) -> list[dict[str, object]]:
    """The hour's `search_cpu_us` rows: each statement group's CPU to its org's namespaces
    its tag names on the shard, or to every one of them there when it names none, in
    proportion to their chunks (`content_metering.split`). An org with no metered namespace
    on the shard is metered nothing."""
    cpu: dict[Key, int] = defaultdict(int)
    for f in found:
        org_id = spaces.org_ids.get(f.org)
        if org_id is None or f.cpu_us <= 0:
            continue
        mine = spaces.of_org[org_id]
        named = [ns for ns in cm.named_namespaces(f.namespaces) if ns in mine] or sorted(mine)
        weights = {ns: chunks.get((org_id, ns), 0) for ns in named}
        for ns, part in cm.split(f.cpu_us, weights).items():
            cpu[(org_id, ns)] += part
    return [
        store.row(org_id, ns, *spaces.names[(org_id, ns)], cm.SEARCH_CPU, n, hour=hour)
        for (org_id, ns), n in sorted(cpu.items())
        if n > 0
    ]


async def _table_shares(
    c: ch.ContentShardClient, table: str, seconds: float
) -> list[store.TableShare]:
    """`table`'s bytes by namespace, read within `seconds`."""
    with ch.statement_timeout(seconds):
        return await store.table_shares(c, table)


def _has_time() -> bool:
    """Whether the pass has the time a table read may take left."""
    return pass_context.time_left() >= settings.content_metering_scan_seconds


async def _segments(c: ch.ContentShardClient, shard: int) -> list[store.TableShare] | None:
    """Each namespace's chunks on the shard, the search CPU split's weights; None, so an
    even split, when they cannot be read."""
    try:
        return await _table_shares(c, _CHUNKS, settings.content_metering_scan_seconds)
    except Exception as e:  # noqa: BLE001 — search CPU is metered with an even split then
        log.warning(
            "content metering: chunks of shard %d unread: %s: %s", shard, type(e).__name__, e
        )
        return None


async def _search_cpu(shard: int, at: datetime) -> list[store.SearchCpu]:
    """The search CPU of the hour from `at` in the query log of the shard's search service,
    which runs its search statements."""
    client = await content_directory.search_client(shard)
    database = (await content_directory.get_shard(shard)).database
    return await store.search_cpu(client, database, at, at + _HOUR)


def _token(shard: int, measure: str, hour: datetime) -> str:
    return f"metering:{measure}:{shard}:{int(hour.timestamp())}"


async def _meter_search(
    shard: int,
    writer: ch.ContentShardClient,
    spaces: _Namespaces,
    due: Sequence[datetime],
    segments: Sequence[store.TableShare],
    result: Result,
) -> None:
    chunks = {(s.org_id, s.ns_id): s.rows for s in segments}
    for at in due:
        pass_context.check_stop()
        found = await _search_cpu(shard, at)
        rows = [*search_rows(found, chunks, spaces, at), store.marker_row(cm.SEARCH_CPU, at)]
        # A runner past its workers lease writes nothing.
        with ch.checked_attempts(pass_context.check_stop):
            await store.insert(writer, rows, _token(shard, cm.SEARCH_CPU, at))
        result.search_hours += 1


async def _meter_stored(
    shard: int,
    writer: ch.ContentShardClient,
    spaces: _Namespaces,
    hour: datetime,
    segments: list[store.TableShare] | None,
    result: Result,
) -> bool:
    """The hour's stored bytes and chunks, with the shard's totals, `segments` as the
    search CPU split read them, if it did. False, with nothing written, when the pass has
    too little time left for a table's read (`_has_time`): the tables read by then are kept
    for the next pass in the hour, and a read that fails ran its whole bound."""
    read_in, shares = _stored_read.pop(shard, (hour, {}))
    if read_in != hour:
        shares = {}
    if segments is not None:
        shares[_CHUNKS] = segments
    for table in await store.tables(writer):
        pass_context.check_stop()
        if table in shares:
            continue
        if not _has_time():
            _stored_read[shard] = (hour, shares)
            return False
        shares[table] = await _table_shares(writer, table, settings.content_metering_scan_seconds)
    written, search_cpu = await store.shard_usage(writer, hour - _HOUR)
    rows = [
        *stored_rows(shares, spaces, hour),
        *chunk_rows(shares.get(_CHUNKS, []), spaces, hour),
        *total_rows(shares, written, search_cpu, hour),
        store.marker_row(cm.STORED_BYTES, hour),
    ]
    with ch.checked_attempts(pass_context.check_stop):
        await store.insert(writer, rows, _token(shard, cm.STORED_BYTES, hour))
    result.stored_hours += 1
    return True


async def meter_shard(shard: int, refused: Collection[str], result: Result) -> bool:
    """Meter what is due on `shard`: each due hour of search CPU (`search_hours`), then this
    hour's stored bytes unless metered, or tried and failed in this hour. False when the
    pass had too little time left for a read (`_has_time`), and what needs it stays due. A
    measure that fails leaves the other metered, and raises once it is."""
    writer = await content_directory.writer_client(shard)
    now = utc_now()
    hour = store.hour_of(now)
    marked = await store.markers(writer)
    stored_at = marked.get(cm.STORED_BYTES)
    due = search_hours(marked.get(cm.SEARCH_CPU), now)
    stored_due = (stored_at is None or store.hour_of(stored_at) < hour) and (
        _stored_failed.get(shard) != hour
    )
    if not stored_due and not due:
        return True
    spaces = _namespaces(await store.placements(writer), refused)
    segments = None
    failed: Exception | None = None
    # With too little time for the chunks read, the hours wait rather than split evenly.
    searched = not due or _has_time()
    if due and searched:
        segments = await _segments(writer, shard)
        try:
            await _meter_search(shard, writer, spaces, due, segments or [], result)
        except Exception as e:  # noqa: BLE001 — the stored bytes are metered all the same
            failed = e
    stored = True
    if stored_due:
        try:
            stored = await _meter_stored(shard, writer, spaces, hour, segments, result)
        except Exception:
            _stored_failed[shard] = hour
            raise
        _stored_failed.pop(shard, None)
    if failed is not None:
        raise failed
    return searched and stored


async def meter(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every content shard no restore replaced by default, from the
    one after the shard the last cut pass ran out of time on: a shard whose stored bytes
    take longer than a pass leaves the others theirs, and is metered over several passes."""
    result = Result()
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    if shards is None:
        shards = await content_directory.serving_shards()
    cut = pass_context.resume_key(_CUT)
    if isinstance(cut, int):
        shards = [s for s in shards if s > cut] + [s for s in shards if s <= cut]
    cut_here = False
    for shard in shards:
        pass_context.check_stop()
        try:
            done = await meter_shard(shard, refused, result)
            result.shards += 1
        except Exception as e:  # noqa: BLE001 — one unreachable shard must not stop the others
            pass_context.note_failure(e, f"content shard {shard}")
            continue
        if not done and not cut_here:
            pass_context.set_cursor_key(_CUT, shard)
            cut_here = True
    if not result.stored_hours and not result.search_hours:
        pass_context.mark_idle()
    return result


__all__ = [
    "Result",
    "chunk_rows",
    "meter",
    "meter_shard",
    "search_hours",
    "search_rows",
    "stored_rows",
    "total_rows",
]
