"""`loom.speaker_outside_rows`: the decisions and derived rows a person (speaker) erasure
found quoting or naming the person outside its reach and left, each with the person's
hashed identifiers and the keyed runs of the person's words in the row's own sources
(docs/architecture/speaker-erasure.md, "Copies left outside"). A later preview lists them
where its caller administers, and a later confirmation whose reach holds them judges them
against those runs and marks them removed. Keys, bases and hashes; no text and no clear
identifier. Every statement of the table is here."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

from server.core.ch import decision_settings, sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.naming import mirror_name_sql
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ

TABLE: Final = "loom.speaker_outside_rows"
# Every column, in the order a writer builds them.
COLUMNS: Final = (
    "org",
    "namespace",
    "row_key",
    "erasure_id",
    "kind",
    "basis",
    "person_sha256",
    "runs_sha256",
    "recorded_at",
    "removed_by",
    "version",
    "per_item",
    "mirror_line",
)
_INSERT_SETTINGS: Final = {"async_insert": 0, "wait_for_async_insert": 1}
_MARK_BATCH: Final = 500  # not a setting: rows one read and one insert of a mark carry
_READ: Final = (
    "namespace, row_key, erasure_id, kind, basis, person_sha256, runs_sha256, recorded_at,"
    " removed_by, per_item, mirror_line"
)
# What a preview lists and counts: never a per-item row, which only a requester every one
# of its items' lists admits may see, and whose items the table does not keep. A row
# stored in a mirror is one whatever its flag: a build before the flag records it with 0.
_LISTABLE: Final = " AND per_item = 0 AND NOT " + mirror_name_sql()


def _found(namespaces: str) -> str:
    """The rows of a person no confirmation judged yet, under the `namespaces` condition."""
    return (
        "org = {org:String}" + namespaces + " AND hasAny(person_sha256, {person:Array(String)})"
        " AND removed_by = ''"
    )


@dataclass(frozen=True, slots=True)
class Left:
    """A row a confirmation leaves outside its reach: where it is, its kind and basis,
    the keyed runs of the person's words in its own sources, whether it is per-item
    (stored in a mirror, or with a label that carries items) and the mirror line it counts
    on ('' for none)."""

    namespace: str
    row_key: str
    kind: str
    basis: str
    runs_sha256: frozenset[str]
    per_item: bool = False
    mirror_line: str = ""


@dataclass(frozen=True, slots=True)
class OutsideRow:
    """One recorded row as stored: one per row and erasure that left it."""

    namespace: str
    row_key: str
    erasure_id: str
    kind: str
    basis: str
    person_sha256: tuple[str, ...]
    runs_sha256: tuple[str, ...]
    recorded_at: datetime | None = None
    removed_by: str = ""
    per_item: bool = False
    mirror_line: str = ""

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.namespace, self.row_key, self.erasure_id)


@dataclass(frozen=True, slots=True)
class Listed:
    """A recorded row as a preview lists it: once whichever erasures left it, quoting
    when any of them found it quoting."""

    namespace: str
    row_key: str
    kind: str
    basis: str


def _row(org: str, r: OutsideRow, version: int) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": r.namespace,
        "row_key": r.row_key,
        "erasure_id": uuid.UUID(r.erasure_id),
        "kind": r.kind,
        "basis": r.basis,
        "person_sha256": sorted(r.person_sha256),
        "runs_sha256": sorted(r.runs_sha256),
        "recorded_at": r.recorded_at or naive_utc_now_ms(),
        "removed_by": r.removed_by,
        "version": version,
        "per_item": int(r.per_item),
        "mirror_line": r.mirror_line,
    }


async def _write(rows: Sequence[dict[str, Any]], ch: _CHClient | None) -> None:
    if rows:
        await (ch or _default_client()).insert(TABLE, list(rows), settings=_INSERT_SETTINGS)


async def record(
    org: str,
    erasure_id: str,
    rows: Iterable[Left],
    person_sha256: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> None:
    """One findable row per row `erasure_id` leaves, with the person's hashes. Written
    again by a resume: the key holds the erasure, so it replaces its own row."""
    version, now, person = time.time_ns(), naive_utc_now_ms(), tuple(sorted(person_sha256))
    await _write(
        [
            _row(
                org,
                OutsideRow(
                    namespace=r.namespace,
                    row_key=r.row_key,
                    erasure_id=erasure_id,
                    kind=r.kind,
                    basis=r.basis,
                    person_sha256=person,
                    runs_sha256=tuple(r.runs_sha256),
                    recorded_at=now,
                    per_item=r.per_item,
                    mirror_line=r.mirror_line,
                ),
                version,
            )
            for r in rows
        ],
        ch,
    )


def _scope(namespaces: Sequence[str] | None, params: dict[str, Any]) -> str:
    if namespaces is None:
        return ""
    params["nss"] = sorted(set(namespaces))
    return " AND namespace IN {nss:Array(String)}"


def _of(r: dict[str, Any]) -> OutsideRow:
    return OutsideRow(
        namespace=str(r["namespace"]),
        row_key=str(r["row_key"]),
        erasure_id=str(r["erasure_id"]),
        kind=str(r["kind"]),
        basis=str(r["basis"]),
        person_sha256=tuple(r["person_sha256"]),
        runs_sha256=tuple(r["runs_sha256"]),
        recorded_at=r.get("recorded_at"),
        removed_by=str(r.get("removed_by") or ""),
        per_item=bool(r.get("per_item")),
        mirror_line=str(r.get("mirror_line") or ""),
    )


async def for_person(
    org: str,
    namespaces: Sequence[str] | None,
    person_sha256: Collection[str],
    *,
    kinds: Collection[str],
    after: tuple[str, str, str] | None = None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[OutsideRow]:
    """The person's rows of `kinds` no confirmation judged yet, in `namespaces` (None:
    every namespace of the org), whose hashes meet `person_sha256`, in key order from just
    past `after` (the last key read), at most `limit`. What a confirmation erases."""
    if not person_sha256 or (namespaces is not None and not namespaces):
        return []
    params: dict[str, Any] = {
        "org": org,
        "person": sorted(person_sha256),
        "kinds": sorted(kinds),
        "lim": int(limit),
    }
    where = _found(_scope(namespaces, params)) + " AND kind IN {kinds:Array(String)}"
    if after is not None:
        where += (
            " AND (namespace, row_key, erasure_id) > ({a_ns:String}, {a_key:String}, {a_id:UUID})"
        )
        params |= {"a_ns": after[0], "a_key": after[1], "a_id": after[2]}
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT {_READ} FROM {TABLE} FINAL WHERE {where}"
            " ORDER BY namespace, row_key, erasure_id LIMIT {lim:UInt32}",
            params,
            settings=decision_settings(),
        )
    return [_of(r) for r in rows]


async def counts(
    org: str,
    namespaces: Sequence[str] | None,
    person_sha256: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """namespace -> how many of the person's rows no confirmation judged yet it holds,
    each row once whichever erasures left it, per-item ones left out (`_LISTABLE`): what
    a preview lists or counts."""
    if not person_sha256 or (namespaces is not None and not namespaces):
        return {}
    params: dict[str, Any] = {"org": org, "person": sorted(person_sha256)}
    where = _found(_scope(namespaces, params)) + _LISTABLE
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT namespace, uniqExact(row_key) AS n FROM {TABLE} FINAL WHERE {where}"
            " GROUP BY namespace ORDER BY namespace",
            params,
        )
    return {str(r["namespace"]): int(r["n"]) for r in rows}


async def listed(
    org: str,
    namespaces: Sequence[str],
    person_sha256: Collection[str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[Listed]:
    """The person's rows no confirmation judged yet in `namespaces`, each once in key
    order, per-item ones left out (`_LISTABLE`), at most `limit`: what a preview lists."""
    if not person_sha256 or not namespaces:
        return []
    params: dict[str, Any] = {"org": org, "person": sorted(person_sha256), "lim": int(limit)}
    where = _found(_scope(namespaces, params)) + _LISTABLE
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT namespace, row_key, any(kind) AS kind,"
            " if(countIf(basis = 'quotes') > 0, 'quotes', 'names') AS basis"
            f" FROM {TABLE} FINAL WHERE {where}"
            " GROUP BY namespace, row_key ORDER BY namespace, row_key LIMIT {lim:UInt32}",
            params,
        )
    return [
        Listed(str(r["namespace"]), str(r["row_key"]), str(r["kind"]), str(r["basis"]))
        for r in rows
    ]


async def mark_removed(
    org: str,
    keys: Iterable[tuple[str, str, str]],
    erasure_id: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """The next version of each row of `keys` ((namespace, row key, erasure that left
    it)) still unjudged, every column carried, with `removed_by` = `erasure_id`: no later
    preview lists it. Idempotent; answers the rows marked."""
    wanted = sorted(set(keys))
    if not wanted:
        return 0
    marked = 0
    client = ch or _default_client()
    for i in range(0, len(wanted), _MARK_BATCH):
        part = wanted[i : i + _MARK_BATCH]
        with sequential_reads():
            rows = await client.query_all(
                f"SELECT {_READ} FROM {TABLE} FINAL WHERE org = {{org:String}}"
                " AND namespace IN {nss:Array(String)}"
                " AND (namespace, row_key, erasure_id) IN {keys:Array(Tuple(String, String, UUID))}"
                " AND removed_by = ''",
                {"org": org, "nss": sorted({k[0] for k in part}), "keys": part},
            )
        version = time.time_ns()
        await _write(
            [_row(org, replace(_of(r), removed_by=erasure_id), version) for r in rows], client
        )
        marked += len(rows)
    return marked


async def delete_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """A namespace erasure's step: every row of the namespace, judged or not."""
    return await delete_scoped(TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


def key_text(row_key: str, erasure_id: str) -> str:
    """A judged row's key in a saga's items: the row's key and the erasure that left it."""
    return json.dumps([row_key, erasure_id])


def key_of(text: str) -> tuple[str, str]:
    """(row key, erasure id) of a key `key_text` wrote."""
    row_key, erasure_id = json.loads(text)
    return str(row_key), str(erasure_id)


__all__ = [
    "COLUMNS",
    "TABLE",
    "Left",
    "Listed",
    "OutsideRow",
    "counts",
    "delete_namespace",
    "for_person",
    "key_of",
    "key_text",
    "listed",
    "mark_removed",
    "record",
]
