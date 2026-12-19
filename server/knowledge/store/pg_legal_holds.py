"""The record of the legal holds under the Postgres authority: loom.legal_holds, one row per
(org, namespace, hold_no) holding the hold's newest ClickHouse row under the same column
names (schemas/pg_migrations/121_legal_holds.sql). Every hold write records its row after
its ClickHouse insert (`server/knowledge/store/legal_holds.py`), and `loom reconcile`
reads the record to bring the store that was restored up to the other
(`server/knowledge/app/legal_holds_boot.py`). No request reads it: every hold read stays on
ClickHouse.

An upsert replaces a row only with a newer version, compared by Postgres, so a write that
repeats or arrives late changes nothing. `reason`, `placed_by`, `updated_by`,
`released_by` and `targets` hold JSON text (json.dumps), so any string ClickHouse stores
round-trips byte for byte and no hold write is refused for its text. A row whose org,
namespace, identity or state Postgres cannot store has no record (`storable`); no handler
writes one.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC
from typing import Any

from server.core import pg
from server.core.datetimes import as_aware_utc

KEY = ("org", "namespace", "hold_no")
# The columns Postgres stores as plain text, the times, and the columns stored as JSON text.
_PLAIN = ("org", "namespace", "agent", "user_id", "session_id", "state")
_TIMES = ("placed_at", "updated_at", "released_at", "erased_at")
_JSON = ("reason", "targets", "placed_by", "updated_by", "released_by")
# Every column of a ClickHouse loom.legal_holds row, in the order a statement binds them.
COLUMNS = (
    "org",
    "namespace",
    "hold_no",
    "agent",
    "user_id",
    "session_id",
    "state",
    "reason",
    "targets",
    "placed_by",
    "placed_at",
    "updated_by",
    "updated_at",
    "released_by",
    "released_at",
    "erased_at",
    "version",
)
_TYPES = {"hold_no": "integer", "version": "bigint"} | dict.fromkeys(_TIMES, "timestamptz")
_UNNEST = ", ".join(f"${i}::{_TYPES.get(c, 'text')}[]" for i, c in enumerate(COLUMNS, 1))
_RECORD = (
    f"INSERT INTO loom.legal_holds AS h ({', '.join(COLUMNS)}) SELECT * FROM unnest({_UNNEST}) "
    "ON CONFLICT (org, namespace, hold_no) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS if c not in KEY)
    + " WHERE EXCLUDED.version > h.version RETURNING 1"
)
_PAGE = (
    f"SELECT {', '.join(COLUMNS)} FROM loom.legal_holds "
    "WHERE (org, namespace, hold_no) > ($1, $2, $3) ORDER BY org, namespace, hold_no LIMIT $4"
)
_BEHIND = (
    "SELECT k.org, k.namespace, k.hold_no FROM unnest($1::text[], $2::text[], $3::integer[], "
    "$4::bigint[]) AS k(org, namespace, hold_no, version) "
    "LEFT JOIN loom.legal_holds h ON h.org = k.org AND h.namespace = k.namespace "
    "AND h.hold_no = k.hold_no WHERE h.version IS NULL OR h.version < k.version"
)
# Before every key: an org is never empty and a hold number is never below 1.
FIRST: tuple[str, str, int] = ("", "", 0)


def storable(hold_row: Mapping[str, Any]) -> bool:
    """Whether Postgres can store the plain-text columns of `hold_row`, a loom.legal_holds
    row; its other text is stored as JSON text, which holds any string."""
    return not pg.unstorable([hold_row[c] for c in _PLAIN])


def _values(hold_row: Mapping[str, Any]) -> tuple[Any, ...]:
    """What `COLUMNS` bind for `hold_row`."""
    out: dict[str, Any] = {c: hold_row[c] for c in COLUMNS}
    out |= {c: as_aware_utc(hold_row[c]) for c in _TIMES}
    out |= {c: json.dumps(hold_row[c]) for c in _JSON}
    return tuple(out[c] for c in COLUMNS)


def _row(record: Any) -> dict[str, Any]:
    """A recorded row as the ClickHouse row it was written from: times naive UTC, the
    targets as (kind, value, source_id)."""
    out: dict[str, Any] = {c: record[c] for c in COLUMNS}
    for c in _TIMES:
        if out[c] is not None:
            out[c] = out[c].astimezone(UTC).replace(tzinfo=None)
    out |= {c: json.loads(record[c]) for c in _JSON}
    out["targets"] = [tuple(t) for t in out["targets"]]
    return out


def _columns(rows: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
    return [list(c) for c in zip(*(_values(r) for r in rows), strict=True)]


async def record(rows: Sequence[Mapping[str, Any]]) -> int:
    """Record each loom.legal_holds row of `rows`, one per hold, where the record lacks
    the hold or holds an older version of it: the rows written."""
    if not rows:
        return 0
    return len(await pg.fetch(_RECORD, *_columns(rows)))


async def record_on(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """`record` on `conn`, inside its transaction."""
    if not rows:
        return 0
    return len(await conn.fetch(_RECORD, *_columns(rows)))


async def page(after: tuple[str, str, int], limit: int) -> list[dict[str, Any]]:
    """Up to `limit` recorded rows past the key `after` (`FIRST` at the start), in key
    order, each as its ClickHouse row."""
    return [_row(r) for r in await pg.fetch(_PAGE, *after, limit)]


async def behind(
    versions: Sequence[tuple[str, str, int, int]],
) -> set[tuple[str, str, int]]:
    """Of the ClickHouse rows `versions`, each (org, namespace, hold number, version), the
    keys the record lacks or holds at an older version."""
    if not versions:
        return set()
    columns = [list(c) for c in zip(*versions, strict=True)]
    rows = await pg.fetch(_BEHIND, *columns)
    return {(str(r["org"]), str(r["namespace"]), int(r["hold_no"])) for r in rows}


__all__ = ["COLUMNS", "FIRST", "KEY", "behind", "page", "record", "record_on", "storable"]
