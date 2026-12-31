"""The record of the legal holds under the Postgres authority: loom.legal_holds, one row per
(org, namespace, hold_no) holding the hold's newest ClickHouse row under the same column
names (schemas/pg_migrations/147_legal_holds.sql). Every hold write records its row after
its ClickHouse insert (`server/knowledge/store/legal_holds.py`), each pass of the release
leg records the hold of a write whose record write failed, and `loom reconcile` reads the
record to bring the store that was restored up to the other
(`server/knowledge/app/legal_holds_boot.py`). A content namespace's writer reads its
namespace's active holds here, in its batch's key statement
(`source_keys.batch_keys`), and so do the erasure steps on content namespaces
(`active_rows_in`); a content restore reads whether a namespace has a hold record at all
(`any_on`); every other hold read stays on ClickHouse. A hold placement reads here whether
such a step is between its hold read and its key deletion (`in_key_step`).

An upsert replaces a row only with a newer version, compared by Postgres, so a write that
repeats or arrives late changes nothing. It records nothing for an org whose deletion has
left its stop wait (`loom.org_deletions`): that deletion's Postgres batches delete the
org's rows, and a row recorded after them would outlive it. The read of the holds the
record is behind on leaves out the same orgs, so no hold counts as behind that the upsert
would not write. The upsert locks the deletion rows of its orgs in share mode, so the step
that ends an org's wait waits for the statement, and a row recorded while the org still
waited is there for the batches to delete. `reason`, `placed_by`, `updated_by`,
`released_by` and `targets` hold JSON text (json.dumps), so any string ClickHouse stores
round-trips byte for byte and no hold write is refused for its text; a target is stored as
`[kind, value, source_id]` whichever shape the row carries it in.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.naming import is_reserved_name, shadow_of
from server.knowledge.domain.legal_holds import MAX_ACTIVE_HOLDS

KEY = ("org", "namespace", "hold_no")
# The times, and the columns stored as JSON text; the rest is stored as it is.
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
# A deletion still in its stop wait, or cancelled, deletes no row yet or none at all
# (`server.erasure.store.org_deletions`: WAIT, CANCELLED); at every other step the org gets
# no row. `d` is a deletion row and `k` a bound key.
_LEFT_ITS_WAIT = "d.org = k.org AND d.step NOT IN ('wait', 'cancelled')"
# `$1` is the rows' orgs.
_RECORD = (
    "WITH deleting AS MATERIALIZED (SELECT org, step FROM loom.org_deletions "
    "WHERE org = ANY($1::text[]) FOR SHARE) "
    f"INSERT INTO loom.legal_holds AS h ({', '.join(COLUMNS)}) "
    f"SELECT k.* FROM unnest({_UNNEST}) AS k({', '.join(COLUMNS)}) "
    f"WHERE NOT EXISTS (SELECT 1 FROM deleting d WHERE {_LEFT_ITS_WAIT}) "
    "ON CONFLICT (org, namespace, hold_no) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS if c not in KEY)
    + " WHERE EXCLUDED.version > h.version RETURNING 1"
)
_PAGE = (
    f"SELECT {', '.join(COLUMNS)} FROM loom.legal_holds "
    "WHERE (org, namespace, hold_no) > ($1, $2, $3) ORDER BY org, namespace, hold_no LIMIT $4"
)
# One probe of the primary key per bound key: the LIMIT keeps Postgres from flattening the
# read into a join, which it may run by reading the whole record for each page. A key of an
# org the upsert records nothing for is not behind, so a caller counts what it can record.
_BEHIND = (
    "SELECT k.org, k.namespace, k.hold_no FROM unnest($1::text[], $2::text[], $3::integer[], "
    "$4::bigint[]) AS k(org, namespace, hold_no, version) "
    "LEFT JOIN LATERAL (SELECT r.version FROM loom.legal_holds r WHERE r.org = k.org "
    "AND r.namespace = k.namespace AND r.hold_no = k.hold_no LIMIT 1) h ON true "
    "WHERE (h.version IS NULL OR h.version < k.version) "
    f"AND NOT EXISTS (SELECT 1 FROM loom.org_deletions d WHERE {_LEFT_ITS_WAIT})"
)
# Before every key: an org is never empty and a hold number is never below 1.
FIRST: tuple[str, str, int] = ("", "", 0)


def _target(raw: Any) -> list[Any]:
    """`[kind, value, source_id]`: a handler builds a tuple, and the driver reads the named
    tuple of a stored row as a mapping."""
    if isinstance(raw, Mapping):
        return [raw["kind"], raw["value"], raw["source_id"]]
    return list(raw)


def _values(hold_row: Mapping[str, Any]) -> tuple[Any, ...]:
    """What `COLUMNS` bind for `hold_row`."""
    out: dict[str, Any] = {c: hold_row[c] for c in COLUMNS}
    out |= {c: as_aware_utc(hold_row[c]) for c in _TIMES}
    out |= {c: json.dumps(hold_row[c]) for c in _JSON}
    out["targets"] = json.dumps([_target(t) for t in hold_row["targets"]])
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


def row_from_json(text: str) -> dict[str, Any]:
    """A recorded row read as one JSON object (`row_to_json`), as the ClickHouse row it was
    written from, as `_row` gives it: a content writer's batch reads its namespace's holds
    beside its keys in one statement."""
    found = json.loads(text)
    out: dict[str, Any] = {c: found[c] for c in COLUMNS}
    for c in _TIMES:
        if out[c] is not None:
            out[c] = as_aware_utc(datetime.fromisoformat(out[c])).replace(tzinfo=None)
    out |= {c: json.loads(out[c]) for c in _JSON}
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


async def in_key_step(org: str, namespace: str) -> bool:
    """Whether a content namespace that a hold on `namespace` keeps is in a namespace
    erasure's key step (`content_directory.begin_key_step`): `namespace` itself, its derived
    shadow or one of its mirrors. A hold placement asks it under the directory row claim the
    erasure's hold read takes."""
    names = [namespace]
    if not is_reserved_name(namespace):
        names.append(shadow_of(namespace))
    return bool(
        await pg.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.content_namespaces c WHERE c.org = $1 "
            "AND c.key_step AND (c.namespace = ANY($2::text[]) OR c.namespace IN "
            "(SELECT m.mirror FROM loom.knowledge_mirrors m WHERE m.org = $1 "
            "AND m.namespace = $3)))",
            org,
            names,
            namespace,
        )
    )


async def active_rows_in(
    conn: Any, org: str, namespaces: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """The active holds of each of `namespaces` of `org`, read on `conn` in one statement,
    each as its ClickHouse row, one more than a namespace may hold so the caller sees too
    many: the content namespaces' hold read (`content_holds`)."""
    rows = await conn.fetch(
        "SELECT o.namespace, row_to_json(h)::text AS hold "
        "FROM unnest($2::text[]) AS o(namespace) "
        "CROSS JOIN LATERAL ("
        "    SELECT * FROM loom.legal_holds h "
        "    WHERE h.org = $1 AND h.namespace = o.namespace AND h.state = 'active' "
        "    ORDER BY h.hold_no LIMIT $3"
        ") AS h "
        "ORDER BY o.namespace, h.hold_no",
        org,
        sorted(set(namespaces)),
        MAX_ACTIVE_HOLDS + 1,
    )
    found: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        found.setdefault(str(r["namespace"]), []).append(row_from_json(str(r["hold"])))
    return found


async def any_on(conn: Any, org: str, namespace: str) -> bool:
    """Whether `namespace` of `org` has a hold, active or released, read on `conn`."""
    return bool(
        await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.legal_holds WHERE org = $1 AND namespace = $2)",
            org,
            namespace,
        )
    )


async def page(after: tuple[str, str, int], limit: int) -> list[dict[str, Any]]:
    """Up to `limit` recorded rows past the key `after` (`FIRST` at the start), in key
    order, each as its ClickHouse row."""
    return [_row(r) for r in await pg.fetch(_PAGE, *after, limit)]


async def behind(
    versions: Sequence[tuple[str, str, int, int]],
) -> set[tuple[str, str, int]]:
    """Of the ClickHouse rows `versions`, each (org, namespace, hold number, version), the
    keys the record lacks or holds at an older version, but for those of an org `record`
    writes nothing for."""
    if not versions:
        return set()
    columns = [list(c) for c in zip(*versions, strict=True)]
    rows = await pg.fetch(_BEHIND, *columns)
    return {(str(r["org"]), str(r["namespace"]), int(r["hold_no"])) for r in rows}


__all__ = ["COLUMNS", "FIRST", "KEY", "behind", "page", "record", "record_on"]
