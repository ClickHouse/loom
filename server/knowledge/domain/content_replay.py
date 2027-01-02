"""What a content shard's restore replays from its namespaces' batch logs
(docs/architecture/content-shards.md#restore). Pure: no I/O.

A restore reads each (namespace, writer bucket)'s batch log rows written since an hour
before its backup started, in head order, a page at a time (`batch_logs.page`), and
replays (`Reader`):

- a batch row whose outcome the bucket's next row records as having reached its head
  insert: the writer's next batch row of the same epoch, whose `prev_landed` records it, or
  a closing row at the batch's head version, written by the writer at its epoch's end or by
  the next holder at its take;
- a batch row with no such record, whose callers got no answer (`outcome_unknown`): no
  writer ran on its bucket since, or its next row would record it. A user erasure that
  did not see its heads could have run since, so the replay ends each of its versions whose
  head is an erased user's with an `erased` head, and writes `<erased>` in a person column
  that names the erased user, as the erasure's step would have (`erasure_heads`): the
  version answers as missing and never serves. As that step, the restore skips a document an
  active legal hold names and writes its `hold_waits` rows instead;
- the `withdrawn` heads a closing row holds, which the next holder wrote to end a batch
  that did not land.

It skips a batch row whose record says it did not reach its head insert, so a write
answered with an error never appears, and a batch row above the lowest closing row of its
epoch, which a holder wrote past its lease and which never committed.

A backup copies the tables one at a time while writes go on, so a batch's rows can be in
some of the restored tables and missing from others. A replay inserts only what the restored
table lacks (`TABLES`, `missing`): on a MergeTree table a row whose key it does not hold,
since such a table holds one row a key; on `heads` a row whose key and head version it does
not hold, since the passes read every head row. On a ReplacingMergeTree table that the shard
versions by insert time it inserts each key's newest logged row of a page, pages in log
order: the log carries no insert time, which the shard sets, and every row of those tables
comes from a logged batch, so a key's newest logged row is the newest the shard took, and
inserted after a copy in the backup or an older page's row it replaces them. A run started
again inserts the same rows in the same order, which leaves each key's newest.
`access_principal_groups` rows go in whole, since their bitmaps only union, and the restore
then rebuilds each holder's row with its count of code rows
(`vector_codes.rebuild_bitmaps`), which a row inserted twice would have summed twice.
`embed_queue` rows go in whole too: the writer sets their `ins_time`, which their key holds,
so a copy in the backup is the same row and the table folds the two. So do the rows of the
per-document tables a ReplacingMergeTree keeps by their own `version`: the table keeps each
key's row of the highest version, whatever order they arrive in.
`term_df` and `metering` deltas are not replayed: a backup copies a sum and the rows it
counts at different times, and a sum has no key to cut by, so the restore recounts each
namespace's `term_df` from its postings and its counts of chunks without a vector from its
chunks. Code rows are not logged: the restore codes again the versions a replayed head
moved to another group (`recoded`, `coded_again`), and the re-list codes every vector left
without a code row.
"""

from __future__ import annotations

import heapq
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Final, Protocol
from uuid import UUID

from server.erasure.domain.scopes import ERASED
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import vector_lists
from server.knowledge.domain.content_batch import StoredHead
from server.knowledge.domain.content_postings import POSTING_TABLES
from server.memory.domain.trust import principal_subject

BATCH: Final = "batch"
CLOSING: Final = "closing"

# How a replay finds what a restored table lacks.
KEY: Final = "key"  # a MergeTree table: a row whose key the table does not hold
HEAD: Final = "head"  # `heads`: a row whose key and head version the table does not hold
NEWEST: Final = "newest"  # versioned by insert time: each key's newest logged row
# every row: bitmaps that only union, rows keyed by their own time or replaced by version
WHOLE: Final = "whole"


@dataclass(frozen=True)
class Table:
    """A table a replay inserts into: its key, its rule, and on a KEY or HEAD table the
    columns of its key (after `org_id` and `ns_id`) a presence read filters by, with their
    ClickHouse type."""

    name: str
    key: tuple[str, ...]
    rule: str
    lead: tuple[str, ...] = ()
    lead_type: str = ""

    def lead_of(self, row: Mapping[str, Any]) -> Any:
        """`row`'s value of the presence read's filter: a tuple for several columns."""
        if len(self.lead) == 1:
            return row[self.lead[0]]
        return tuple(row[c] for c in self.lead)


_IDS: Final = ("org_id", "ns_id")
_DOC: Final = (("doc_key",), "FixedString(16)")
_VERSION: Final = (("content_version",), "UInt64")
# The key of both posting tables, and the prefix of it a presence read filters by.
_POSTING_KEY: Final = (*_IDS, "term", "level", "doc_key8", "content_version", "chunk")
_POSTING: Final = (("term", "level", "doc_key8"), "Tuple(UInt64, UInt16, UInt64)")


def _table(
    name: str, key: Sequence[str], rule: str, lead: tuple[tuple[str, ...], str] = ((), "")
) -> Table:
    return Table(name, tuple(key), rule, lead[0], lead[1])


# Every table the batch log carries rows of, in the order a batch inserts them, the heads
# after every row a version needs. Their keys are the tables' sort keys
# (schemas/content_schema.sql; tests/unit/test_content_replay.py checks them).
TABLES: Final[Mapping[str, Table]] = {
    t.name: t
    for t in (
        _table("segments", ("content_version", *_IDS, "doc_key", "chunk"), KEY, _VERSION),
        _table("vectors", ("content_version", *_IDS, "doc_key", "chunk", "model"), KEY, _VERSION),
        _table("chunk_terms", ("content_version", *_IDS, "doc_key", "chunk"), KEY, _VERSION),
        *(_table(t, _POSTING_KEY, KEY, _POSTING) for t in POSTING_TABLES),
        _table("dataset_rows", (*_IDS, *cb.PER_DOCUMENT["dataset_rows"]), KEY, _DOC),
        # The per-document tables a ReplacingMergeTree keeps by their row's `version`.
        *(
            _table(t, (*_IDS, *key), WHOLE)
            for t, key in cb.PER_DOCUMENT.items()
            if t not in ("dataset_rows", "document_mark_events")
        ),
        _table(
            "document_mark_events",
            (*_IDS, *cb.PER_DOCUMENT["document_mark_events"]),
            KEY,
            (("repo_id",), "String"),
        ),
        _table(
            "embed_queue",
            ("org_id", "ins_time", "ns_id", "doc_key", "content_version", "chunk", "model"),
            WHOLE,
        ),
        _table("access_groups", (*_IDS, "access_group", "bucket"), NEWEST),
        _table("access_members", (*_IDS, "access_group", "principal"), NEWEST),
        _table("access_principal_groups", (*_IDS, "principal", "source"), WHOLE),
        _table("held_keys", (*_IDS, "doc_key", "content_version", "hold_no"), NEWEST),
        _table("hold_waits", (*_IDS, "hold", "erasure", "doc_key"), NEWEST),
        _table("document_blobs", (*_IDS, "sha256", "hold_no", "part"), NEWEST),
        _table("heads", (*_IDS, "doc_key", "content_version"), HEAD, _DOC),
        _table("sync_entries", (*_IDS, "source_id", "consumer", "scope", "map", "entry"), NEWEST),
    )
}
# Logged and never replayed: sums, recounted from the rows they count.
NOT_REPLAYED: Final = frozenset({"term_df", "metering"})


class LogRow(Protocol):
    """A batch log row, as `batch_logs.Log` holds it."""

    @property
    def head_version(self) -> int: ...
    @property
    def kind(self) -> str: ...
    @property
    def prev_landed(self) -> bool: ...
    @property
    def payload(self) -> str: ...
    @property
    def written_at(self) -> datetime: ...


@dataclass(frozen=True)
class Batch:
    """A logged batch a replay inserts: its head version, its rows by table as the batch
    inserted them (`term_df` left out), whether a record says it landed (False: its
    outcome is unknown), when its log row was written, and the length of that row's
    payload, which a replay's page is measured by."""

    head_version: int
    rows: Mapping[str, Sequence[Mapping[str, Any]]]
    recorded: bool = True
    written_at: datetime | None = None
    size: int = 0


def _order(row: LogRow) -> tuple[int, bool]:
    # A closing row sorts after the batch row of its head version.
    return row.head_version, row.kind == CLOSING


def _record(row: LogRow, nxt: LogRow, nxt_past: bool) -> bool | None:
    """Whether the batch row `row` landed, as `nxt`, the row after it, records: a closing
    row at its head version, or a batch row of its epoch that a holder wrote under its
    lease (`nxt_past` False). None for no record."""
    if nxt.kind == CLOSING and nxt.head_version == row.head_version:
        return nxt.prev_landed
    same_epoch = cb.epoch_of(nxt.head_version) == cb.epoch_of(row.head_version)
    if nxt.kind == BATCH and same_epoch and not nxt_past:
        return nxt.prev_landed
    return None


def _batch(row: LogRow, recorded: bool) -> Batch:
    rows = {t: r for t, r in cb.rows_of(row.payload).items() if t not in NOT_REPLAYED}
    return Batch(row.head_version, rows, recorded, row.written_at, len(row.payload))


class Reader:
    """What a replay of one (namespace, writer bucket) inserts (the module's rules), from
    its log rows fed in head order a page at a time: a batch row is decided once the row
    after it is read, so the last batch row read waits for the next page or `end`."""

    def __init__(self) -> None:
        # Each epoch's lowest closing row read: a batch row above it never committed.
        self._lowest: dict[int, int] = {}
        self._held: LogRow | None = None

    def feed(self, rows: Iterable[LogRow]) -> Iterator[Batch]:
        """The batches decided by `rows`, the next rows in head order, each parsed only as
        it is taken, so a page holds one parsed batch at a time. Take them all before the
        next `feed` or `end`."""
        for row in rows:
            epoch = cb.epoch_of(row.head_version)
            past = row.kind == BATCH and row.head_version > self._lowest.get(epoch, 1 << 64)
            if self._held is not None:
                held, self._held = self._held, None
                landed = _record(held, row, past)
                if landed is not False:
                    yield _batch(held, landed is True)
            if row.kind == CLOSING:
                self._lowest.setdefault(epoch, row.head_version)
                withdrawn = cb.heads_of(row.payload)
                if withdrawn:
                    heads = {"heads": withdrawn}
                    yield Batch(row.head_version, heads, True, row.written_at, len(row.payload))
            elif not past:
                self._held = row

    def end(self) -> list[Batch]:
        """The last batch row, which no row after it records: its outcome is unknown."""
        held, self._held = self._held, None
        return [] if held is None else [_batch(held, False)]


def batches(logs: Iterable[LogRow]) -> list[Batch]:
    """What a replay of one (namespace, writer bucket)'s rows `logs` inserts, in head order
    (`Reader`)."""
    reader = Reader()
    return [*reader.feed(sorted(logs, key=_order)), *reader.end()]


def unknown_since(found: Sequence[Batch]) -> datetime | None:
    """When the earliest batch of `found` whose outcome is unknown was logged, or None for
    none: the erasures requested since then may not have seen its heads."""
    return min((b.written_at for b in found if not b.recorded and b.written_at), default=None)


@dataclass(frozen=True)
class Erasure:
    """A user erasure that may have run after a batch of unknown outcome was logged: its
    ledger id, the user whose versions it ends, as `heads.user_id` holds them, and every
    spelling of theirs it scrubs from a person column, lower-cased."""

    id: UUID
    user: str
    names: frozenset[str]


def erasure_heads(
    found: Sequence[Batch], erasures: Sequence[Erasure], version: int
) -> list[tuple[dict[str, Any], list[Erasure]]]:
    """The heads the erasures `erasures` would have written over the versions of each batch
    of `found` whose outcome is unknown, at head version `version`, above the batch's, each
    with the erasures that reach its version: an `erased` head for a version whose head is
    an erased user's, and for another version whose head names an erased user, a head row
    with `<erased>` in those columns. A batch a record names gets none."""
    out: dict[tuple[bytes, int], tuple[dict[str, Any], list[Erasure]]] = {}
    for b in found:
        if b.recorded:
            continue
        for row in b.rows.get("heads", ()):
            user = str(row.get("user_id", ""))
            person = {c: principal_subject(str(row.get(c, ""))).lower() for c in cb.PERSON_COLUMNS}
            by = [e for e in erasures if e.user == user or not e.names.isdisjoint(person.values())]
            if not by:
                continue
            at = {**row, "head_version": version}
            if any(e.user == user for e in by):
                head = cb.head_row({**at, "state": "erased", **cb.ERASED_COLUMNS})
            else:
                names = frozenset().union(*(e.names for e in by))
                head = cb.head_row({**at, **{c: ERASED for c, n in person.items() if n in names}})
            out[cb.version_of(row)] = (head, by)
    return list(out.values())


# -- what the restored tables lack --------------------------------------------------------


def _text(value: Any) -> str:
    """A key value as a presence read returns it, `hex(toString(column))`."""
    if isinstance(value, bytes):
        return value.hex().upper()
    if isinstance(value, str):
        return value.encode().hex().upper()
    if isinstance(value, UUID | int):
        return str(value).encode().hex().upper()
    if isinstance(value, date):
        return value.isoformat().encode().hex().upper()
    raise TypeError(f"a key column holds a {type(value).__name__}")


def present_key(table: Table, row: Mapping[str, Any]) -> str:
    """`row`'s key on `table` as a presence read returns it (`joined`); on `heads` with its
    head version."""
    key = [_text(row[c]) for c in table.key]
    if table.rule == HEAD:
        key.append(_text(int(row["head_version"])))
    return joined(key)


def joined(texts: Iterable[str]) -> str:
    """A key's column texts as one string. Not a tuple of them: a set of a batch's keys is
    freed in one call, which holds the GIL for each object it frees."""
    return ",".join(texts)


def present_columns(table: Table) -> list[str]:
    """The columns a presence read of `table` returns, in `present_key`'s order."""
    return [*table.key, "head_version"] if table.rule == HEAD else list(table.key)


def candidates(table: Table, found: Sequence[Batch]) -> list[Mapping[str, Any]]:
    """The rows of `table` the replayed batches `found` hold that a replay may insert, in
    their order: on a NEWEST table only each key's newest logged row."""
    rows = [r for b in found for r in b.rows.get(table.name, ())]
    if table.rule != NEWEST:
        return rows
    newest: dict[str, Mapping[str, Any]] = {}
    for r in rows:
        key = present_key(table, r)
        newest.pop(key, None)
        newest[key] = r
    return list(newest.values())


# Not a setting: the leads one `sorted` call takes (`leads`), which holds the GIL from its
# start to its end. It bounds only that hold, a few milliseconds.
_SORT_SLICE: Final = 4096


def leads(table: Table, rows: Iterable[Mapping[str, Any]]) -> list[Any]:
    """The values a presence read of `table` filters `rows` by (`Table.lead_of`), sorted,
    each once: sorted a slice a call, then merged."""
    found = list({table.lead_of(r) for r in rows})
    cuts = range(0, len(found), _SORT_SLICE)
    return list(heapq.merge(*(sorted(found[i : i + _SORT_SLICE]) for i in cuts)))


def missing(
    table: Table, rows: Sequence[Mapping[str, Any]], present: set[str]
) -> list[dict[str, Any]]:
    """Of `rows`, those to insert into `table`, whose restored copy holds the keys
    `present` (none on a NEWEST table, whose newest logged rows all go in): each once."""
    if table.rule == WHOLE:
        return [dict(r) for r in rows]
    out: list[dict[str, Any]] = []
    seen = set(present)
    for r in rows:
        key = present_key(table, r)
        if key not in seen:
            seen.add(key)
            out.append(dict(r))
    return out


# -- code rows ----------------------------------------------------------------------------


def _newest(heads: Iterable[StoredHead]) -> dict[tuple[bytes, int], StoredHead]:
    """Each version's newest head row, a `withdrawn` one left out: it closes a batch that
    did not land."""
    out: dict[tuple[bytes, int], StoredHead] = {}
    for h in heads:
        key = (h.doc_key, h.content_version)
        if h.state != cb.WITHDRAWN and (key not in out or h.head_version > out[key].head_version):
            out[key] = h
    return out


def recoded(found: Sequence[Batch], heads: Sequence[StoredHead]) -> set[tuple[bytes, int]]:
    """The versions a replayed head of `found` made `live` from another state or in another
    group than its newest head below that batch's (`vector_lists.recoded`: a restore, a
    narrowing, a widening). `heads` holds every head row of the batches' documents once
    they are inserted. A version with no head below, a new one's, is coded by the re-list
    (`vector_training.cover`)."""
    wanted: set[tuple[bytes, int]] = set()
    by_doc = cb.by_document(heads)
    for b in found:
        written = b.rows.get("heads", ())
        before = [
            h
            for doc in {bytes(r["doc_key"]) for r in written}
            for h in by_doc.get(doc, [])
            if h.head_version < b.head_version
        ]
        wanted |= vector_lists.recoded(written, before)
    return wanted


def coded_again(
    versions: Collection[tuple[bytes, int]], heads: Sequence[StoredHead]
) -> dict[tuple[bytes, int], bytes]:
    """Of the `recoded` `versions`, those a replay codes again from their stored vectors,
    whose newest head of `heads` (every head row of their documents after the replay) is
    still `live`, with the access group it names."""
    newest = _newest(heads)
    return {
        v: bytes(newest[v].row["access_group"])
        for v in sorted(versions)
        if v in newest and newest[v].state == "live"
    }


def top_epoch(found: Sequence[Batch]) -> int:
    """The highest epoch of the replayed batches' head rows, 0 for none."""
    return max(
        (cb.epoch_of(int(r["head_version"])) for b in found for r in b.rows.get("heads", ())),
        default=0,
    )


__all__ = [
    "BATCH",
    "CLOSING",
    "HEAD",
    "KEY",
    "NEWEST",
    "NOT_REPLAYED",
    "TABLES",
    "WHOLE",
    "Batch",
    "Erasure",
    "LogRow",
    "Reader",
    "Table",
    "batches",
    "candidates",
    "coded_again",
    "erasure_heads",
    "joined",
    "leads",
    "missing",
    "present_columns",
    "present_key",
    "recoded",
    "top_epoch",
    "unknown_since",
]
