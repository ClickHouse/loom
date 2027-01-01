"""`loom.speaker_outside_rows`: the decisions and derived rows a person (speaker) erasure
found quoting or naming the person outside its reach and left, each with the person's
hashed identifiers and the keyed hashes of the person's words the row held
(docs/architecture/speaker-erasure.md, "Copies left outside"). A later preview lists them
where its caller administers, and a later confirmation whose reach holds them judges them
against those hashes and marks them removed. Keys, bases, label set ids and hashes, no
text: a decision's or memory's key holds its agent, user and session, so a user erasure
deletes the rows whose key names the user. Every statement of the table is here."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final

from server.core.ch import decision_settings, sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.naming import SHADOW_SUFFIX, mirror_name_sql
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ, OUTSIDE_ROW_USER

TABLE: Final = "loom.speaker_outside_rows"
_INSERT_SETTINGS: Final = {"async_insert": 0, "wait_for_async_insert": 1}
_MARK_BATCH: Final = 500  # not a setting: rows one read and one insert of a mark carry
# A row no confirmation has judged: a later preview lists it, and an instance export
# refuses its namespace.
UNJUDGED: Final = "removed_by = ''"
_READ: Final = (
    "namespace, row_key, erasure_id, kind, basis, label_set_id, person_sha256, runs_sha256,"
    " recorded_at, removed_by, per_item, mirror_line"
)
# What a preview lists and counts: never a per-item row, which only a requester every one
# of its items' lists admits may see, and whose items the table does not keep. A row
# stored in a mirror is one whatever its flag: a build before the flag records it with 0.
_LISTABLE: Final = " AND per_item = 0 AND NOT " + mirror_name_sql()


# A recorded row's place in what a preview lists and counts: a decision recorded under
# the derived shadow's name has its row key without the shadow's suffix, so a decision
# recorded before and after a labelled write moved it there is one row; any other row
# has its own key. JSON escapes a name one character at a time and a quote inside it as
# `\"`, so the first suffix followed by a closing quote ends the first part, and the
# text left is the namespace's key as `speaker_items.key_text` writes it, whatever the
# name's alphabet.
_LISTED_KEY: Final = (
    "if(kind = 'decision' AND JSONExtractString(row_key, 1) = concat(namespace,"
    f" '{SHADOW_SUFFIX}'), replaceOne(row_key, '{SHADOW_SUFFIX}\", ', '\", '), row_key)"
)


# What every statement that matches `_found` sends: the bloom index on `person_sha256`
# serves the match under FINAL only in exact mode, which keeps every granule holding a
# newer version of a kept row, so a mark, whose hashes are cleared, still outranks the
# row it judged. Sent rather than left to the server's default, which a profile can turn
# off.
_EXACT_FINAL: Final = {"use_skip_indexes_if_final_exact_mode": 1}


def _found(namespace_condition: str) -> str:
    """The rows of a person no confirmation judged yet, under `namespace_condition`, read
    under `_EXACT_FINAL`."""
    return (
        "org = {org:String}"
        + namespace_condition
        + f" AND hasAny(person_sha256, {{person:Array(String)}}) AND {UNJUDGED}"
    )


@dataclass(frozen=True, slots=True)
class Left:
    """A row a confirmation leaves outside its reach: where it is, its kind and basis,
    the keyed hashes of the person's words it holds, the label set of a row stored in a
    derived shadow (a shadow row, or a decision a labelled write stored there), whether
    it is per-item (stored in a mirror, or with a label that carries items) and the
    mirror line it counts on ('' for none)."""

    namespace: str
    row_key: str
    kind: str
    basis: str
    runs_sha256: frozenset[str]
    label_set_id: int = 0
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
    label_set_id: int = 0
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
    when any of them found it quoting, with every label set they left it under. A
    decision is one row under either name it was recorded under: its `row_key` and label
    sets are those of its records under the shadow's name when there are any.
    `cursor`: its place in key order (`_LISTED_KEY`), which the next page reads past."""

    namespace: str
    row_key: str
    kind: str
    basis: str
    label_set_ids: tuple[int, ...] = ()
    cursor: str = ""


def _row(org: str, r: OutsideRow, version: int) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": r.namespace,
        "row_key": r.row_key,
        "erasure_id": uuid.UUID(r.erasure_id),
        "kind": r.kind,
        "basis": r.basis,
        "label_set_id": r.label_set_id,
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
    version: int | None = None,
    ch: _CHClient | None = None,
) -> None:
    """One findable row per row `erasure_id` leaves, with the person's hashes, at
    `version` (nanoseconds; None: now), recorded at its millisecond. The key holds the
    erasure, so a write again replaces its own row: a resume or a replay passes the
    version first written, which stays below any later mark."""
    version = version or time.time_ns()
    recorded_at = datetime.fromtimestamp(version // 1_000_000 / 1_000, UTC).replace(tzinfo=None)
    person = tuple(sorted(person_sha256))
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
                    label_set_id=r.label_set_id,
                    recorded_at=recorded_at,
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
        label_set_id=int(r["label_set_id"]),
        recorded_at=r["recorded_at"],
        removed_by=str(r["removed_by"]),
        per_item=bool(r["per_item"]),
        mirror_line=str(r["mirror_line"]),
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
            settings=decision_settings() | _EXACT_FINAL,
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
    each row once whichever erasures left it, a decision once under either name it was
    recorded under (`_LISTED_KEY`), per-item ones left out (`_LISTABLE`): what a preview
    lists or counts."""
    if not person_sha256 or (namespaces is not None and not namespaces):
        return {}
    params: dict[str, Any] = {"org": org, "person": sorted(person_sha256)}
    where = _found(_scope(namespaces, params)) + _LISTABLE
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT namespace, uniqExact({_LISTED_KEY}) AS n FROM {TABLE} FINAL WHERE {where}"
            " GROUP BY namespace ORDER BY namespace",
            params,
            settings=dict(_EXACT_FINAL),
        )
    return {str(r["namespace"]): int(r["n"]) for r in rows}


async def listed(
    org: str,
    namespaces: Sequence[str],
    person_sha256: Collection[str],
    *,
    kinds: Collection[str],
    after: tuple[str, str] | None = None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[Listed]:
    """The person's rows of `kinds` no confirmation judged yet in `namespaces`, each once
    with every label set it was left under, a decision once under either name it was
    recorded under (`Listed`), per-item ones left out (`_LISTABLE`), in key order from
    just past `after` (the last (namespace, cursor) read), at most `limit`: what a preview
    lists."""
    if not person_sha256 or not namespaces:
        return []
    params: dict[str, Any] = {
        "org": org,
        "person": sorted(person_sha256),
        "kinds": sorted(kinds),
        "lim": int(limit),
    }
    where = _found(_scope(namespaces, params)) + " AND kind IN {kinds:Array(String)}" + _LISTABLE
    if after is not None:
        where += f" AND (namespace, {_LISTED_KEY}) > ({{a_ns:String}}, {{a_key:String}})"
        params |= {"a_ns": after[0], "a_key": after[1]}
    # A shadow's row key sorts after the namespace's (`~` after `"`): a decision recorded
    # under both names is shown by the shadow's, with the label sets recorded there.
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT namespace, {_LISTED_KEY} AS listed_key, max(row_key) AS shown_key,"
            " any(kind) AS row_kind,"
            " if(countIf(basis = 'quotes') > 0, 'quotes', 'names') AS row_basis,"
            " arraySort(if(shown_key != listed_key,"
            " groupUniqArrayIf(label_set_id, row_key != listed_key),"
            " groupUniqArray(label_set_id))) AS label_set_ids"
            f" FROM {TABLE} FINAL WHERE {where}"
            " GROUP BY namespace, listed_key ORDER BY namespace, listed_key LIMIT {lim:UInt32}",
            params,
            settings=dict(_EXACT_FINAL),
        )
    return [
        Listed(
            str(r["namespace"]),
            str(r["shown_key"]),
            str(r["row_kind"]),
            str(r["row_basis"]),
            tuple(int(i) for i in r["label_set_ids"]),
            str(r["listed_key"]),
        )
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
    it)) still unjudged, with `removed_by` = `erasure_id` and its person and run hashes
    cleared: no later preview lists it, and nothing reads a judged row's hashes, which
    would otherwise outlive the erasure. Idempotent; answers the rows marked."""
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
                f" AND {UNJUDGED}",
                {"org": org, "nss": sorted({k[0] for k in part}), "keys": part},
                settings=decision_settings(),
            )
        version = time.time_ns()
        await _write(
            [
                _row(
                    org,
                    replace(_of(r), removed_by=erasure_id, person_sha256=(), runs_sha256=()),
                    version,
                )
                for r in rows
            ],
            client,
        )
        marked += len(rows)
    return marked


async def left_in(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The ids of the erasures, at most `limit`, that left a row of `namespace` no
    confirmation has judged. A decision read: a short read would let an instance export
    carry a copy it must refuse."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT toString(erasure_id) AS id FROM {TABLE} FINAL WHERE org = {{org:String}} "
        f"AND namespace = {{ns:String}} AND {UNJUDGED} GROUP BY erasure_id ORDER BY id "
        "LIMIT {lim:UInt32}",
        {"org": org, "ns": namespace, "lim": int(limit)},
        settings=decision_settings(),
    )
    return [str(r["id"]) for r in rows]


async def delete_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """A namespace erasure's step: every row of the namespace, judged or not."""
    return await delete_scoped(TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


async def delete_user(org: str, user_id: str, *, ch: _CHClient | None = None) -> int:
    """A user erasure's step: every row, judged or not, whose key names a decision or
    memory of the user, in every namespace of the org."""
    return await delete_scoped(
        TABLE, org=org, scope_where=OUTSIDE_ROW_USER, params={"uid": user_id}, ch=ch
    )


def judged_item_key(row_key: str, erasure_id: str) -> str:
    """A judged row's key in a saga's items: the row's key and the erasure that left it."""
    return json.dumps([row_key, erasure_id])


def parse_judged_item_key(text: str) -> tuple[str, str]:
    """(row key, erasure id) of a key `judged_item_key` wrote."""
    row_key, erasure_id = json.loads(text)
    return str(row_key), str(erasure_id)


__all__ = [
    "TABLE",
    "UNJUDGED",
    "Left",
    "Listed",
    "OutsideRow",
    "counts",
    "delete_namespace",
    "delete_user",
    "for_person",
    "judged_item_key",
    "left_in",
    "listed",
    "mark_removed",
    "parse_judged_item_key",
    "record",
]
