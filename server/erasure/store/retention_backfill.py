"""Statements of the retention backfill worker: its markers, the directory ranges it walks
and the statement that sets one range's stamps.

Before a table's TTL reads a stamp, every row's stamp is set from the directory: a row
written before stamping, by a build that copied another scope's stamp, or by the history
view from such a row, carries a wrong one. The walk takes the key space in
(org, namespace) ranges, each bounded by the namespaces with a value or a change in it,
and sets every row of a range whose stamp differs from its namespace's (0 for one
without), so a part with no wrong stamp matches nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from server.core.ch_params import chunks_multi, rendered_width
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import EPOCH
from server.erasure.domain.retention_restamp import Entry, key
from server.storage.retention_state import RETENTION

MARKERS = "loom.retention_backfills"

# Directory rows one range read takes; a statement's lists fill well before this.
_READ_ROWS = 20_000  # not a setting: a bound on one read, not on the walk


@dataclass(frozen=True)
class Marker:
    table: str
    stamp: str
    started_at: datetime = EPOCH
    finished_at: datetime = EPOCH
    next_org: str = ""
    next_namespace: str = ""

    @property
    def finished(self) -> bool:
        return self.finished_at > EPOCH


async def markers(*, ch: _CHClient | None = None) -> dict[tuple[str, str], Marker]:
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT table_name, stamp, started_at, finished_at, next_org, next_namespace"
        " FROM loom.retention_backfills FINAL SETTINGS select_sequential_consistency = 1"
    )
    return {
        (str(r["table_name"]), str(r["stamp"])): Marker(
            str(r["table_name"]),
            str(r["stamp"]),
            _naive(r["started_at"]),
            _naive(r["finished_at"]),
            str(r["next_org"] or ""),
            str(r["next_namespace"] or ""),
        )
        for r in rows
    }


def _naive(value: Any) -> datetime:
    if not isinstance(value, datetime):
        return EPOCH
    return value.replace(tzinfo=None)


async def write_marker(marker: Marker, *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert(
        MARKERS,
        [
            {
                "table_name": marker.table,
                "stamp": marker.stamp,
                "started_at": marker.started_at,
                "finished_at": marker.finished_at,
                "next_org": marker.next_org,
                "next_namespace": marker.next_namespace,
                "updated_at": naive_utc_now(),
            }
        ],
        settings={"async_insert": 0},
    )


@dataclass(frozen=True)
class Item:
    """A namespace with a value or a change, or an org default (`namespace` '')."""

    org: str
    namespace: str
    days: int
    changed_at: datetime


@dataclass(frozen=True)
class Range:
    """One statement's part of the walk: [lo, hi), hi None for the end of the key space,
    and the values it writes."""

    lo: tuple[str, str]
    hi: tuple[str, str] | None
    pairs: tuple[Item, ...]
    orgs: tuple[Item, ...]


async def next_range(stamp: str, lo: tuple[str, str], *, ch: _CHClient | None = None) -> Range:
    """The range that starts at `lo`: the directory rows from there with a value or a
    change, as many as one statement's lists carry."""
    ch = ch or _default_client()
    column = "retention_days" if stamp == RETENTION else "warm_days"
    rows = await ch.query_all(
        f"""
        SELECT org, namespace, {column} AS days, retention_changed_at AS changed_at
        FROM loom.namespaces FINAL
        WHERE (org, namespace) >= ({{lo_org:String}}, {{lo_ns:String}})
          AND ({column} != 0 OR retention_changed_at > 0)
        ORDER BY org, namespace
        LIMIT {{n:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"lo_org": lo[0], "lo_ns": lo[1], "n": _READ_ROWS},
    )
    items = [
        Item(str(r["org"]), str(r["namespace"]), int(r["days"] or 0), _naive(r["changed_at"]))
        for r in rows
    ]
    # A read that stopped short of the end: its last row starts the next range.
    bound = (items[-1].org, items[-1].namespace) if len(items) == _READ_ROWS else None
    if stamp == RETENTION:
        orgs = await _org_items(lo[0], ch)
        if len(orgs) == _READ_ROWS:
            last = (orgs[-1].org, "")
            bound = last if bound is None else min(bound, last)
        items += orgs
    if bound is not None:
        items = [i for i in items if (i.org, i.namespace) < bound]
    items.sort(key=lambda i: (i.org, i.namespace))
    chunk = next(iter(chunks_multi(items, widths=_widths)), [])
    hi = (items[len(chunk)].org, items[len(chunk)].namespace) if len(chunk) < len(items) else bound
    # The org of `lo` is read whole, so a range that starts inside an org also writes
    # that org's default.
    pairs = tuple(i for i in chunk if i.namespace)
    return Range(lo, hi, pairs, tuple(i for i in chunk if not i.namespace))


async def _org_items(lo_org: str, ch: _CHClient) -> list[Item]:
    """Org defaults with a value or a change from `lo_org` on."""
    rows = await ch.query_all(
        """
        SELECT org, retention_days AS days, retention_changed_at AS changed_at
        FROM loom.org_retention FINAL
        WHERE org >= {lo:String}
          AND (retention_days != 0 OR retention_changed_at > 0)
        ORDER BY org
        LIMIT {n:UInt32}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"lo": lo_org, "n": _READ_ROWS},
    )
    return [Item(str(r["org"]), "", int(r["days"] or 0), _naive(r["changed_at"])) for r in rows]


def _widths(item: Item) -> tuple[int, int, int, int]:
    if item.namespace:
        return (rendered_width(key(item.org, item.namespace)), rendered_width(item.days), 0, 0)
    return (0, 0, rendered_width(item.org), rendered_width(item.days))


def range_sql(stamp: str, r: Range) -> tuple[str, str, dict[str, Any]]:
    """The SET and WHERE of a range's statement and their values: every row of the range
    whose stamp is not its namespace's (and org's) current value."""
    row_key = "concat(org, '\\0', namespace)"
    own = f"transform({row_key}, {{keys:Array(String)}}, {{days:Array(UInt16)}}, toUInt16(0))"
    params: dict[str, Any] = {
        "lo_org": r.lo[0],
        "lo_ns": r.lo[1],
        "keys": [key(i.org, i.namespace) for i in r.pairs],
        "days": [i.days for i in r.pairs],
    }
    where = "(org, namespace) >= ({lo_org:String}, {lo_ns:String})"
    if r.hi is not None:
        where += " AND (org, namespace) < ({hi_org:String}, {hi_ns:String})"
        params.update(hi_org=r.hi[0], hi_ns=r.hi[1])
    if stamp != RETENTION:
        return f"warm_days = {own}", f"{where} AND warm_days != {own}", params
    org = "transform(org, {orgs:Array(String)}, {odays:Array(UInt16)}, toUInt16(0))"
    params.update(orgs=[i.org for i in r.orgs], odays=[i.days for i in r.orgs])
    return (
        f"retention_days = {own}, org_retention_days = {org}",
        f"{where} AND (retention_days != {own} OR org_retention_days != {org})",
        params,
    )


async def ledger_rows(
    table: str, keys: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], Entry]:
    """The ledger rows `table` holds for `keys`, as restamp entries."""
    from server.core.ch_params import chunks

    ch = ch or _default_client()
    out: dict[tuple[str, str], Entry] = {}
    for chunk in chunks(keys):
        rows = await ch.query_all(
            """
            SELECT org, namespace, done_changed_at, issued_changed_at, issued_tag, issued_at,
                   recalc_lowered_at, recalc_issued_lowered_at, recalc_issued_at
            FROM loom.retention_restamps FINAL
            WHERE table_name = {t:String}
              AND (org, namespace) IN {keys:Array(Tuple(String, String))}
            SETTINGS select_sequential_consistency = 1
            """,
            params={"t": table, "keys": chunk},
        )
        for r in rows:
            k = (str(r["org"]), str(r["namespace"]))
            out[k] = Entry(
                org=k[0],
                namespace=k[1],
                changed_at=EPOCH,
                days=0,
                done_changed_at=_naive(r["done_changed_at"]),
                issued_changed_at=_naive(r["issued_changed_at"]),
                issued_tag=str(r["issued_tag"] or ""),
                issued_at=_naive(r["issued_at"]),
                recalc_lowered_at=_naive(r["recalc_lowered_at"]),
                recalc_issued_lowered_at=_naive(r["recalc_issued_lowered_at"]),
                recalc_issued_at=_naive(r["recalc_issued_at"]),
            )
    return out


def covered(entry: Entry, changed_at: datetime) -> Entry:
    """`entry` with the change the backfill wrote recorded as restamped."""
    return replace(entry, done_changed_at=max(entry.done_changed_at, changed_at))
