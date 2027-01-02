"""The masking and compaction passes' statements on a content shard, and the batch-log
delete of a dropped namespace on the cell's service
(docs/architecture/content-shards.md#the-masking-pass). A shard statement goes through the
shard's writer client, which sends it under the decision settings and sequential
consistency. ClickHouse-only and Loom Lite never call this module.

A masking run stages the keys its deletes name in `pass_sets` under its run number, in one
INSERT … SELECT, then sends one lightweight delete per table that reads them back by kind
(`mask`). Each delete reads its subquery while it applies, so it runs with
`allow_nondeterministic_mutations`, and nothing changes the run's rows until every delete
has returned and the run's partition is dropped (`drop_run`). A delete that takes deleted
versions reads their heads then too, and leaves each one a restore made live again or can
still make live: a restore inserts its marker before the version's rows (`_restored`), and
a later run stages the version of a marker whose restore can no longer land.

A run sends no delete to the posting tables (`DAILY_MASKED`) for an ended version: once its
other deletes have returned, a run that staged such a version keeps its partition and hands
it over in one `handed` row there (`hand_over`). The masking pass's daily step deletes the
handed runs' keys a page at a time, one delete per posting table a page (`mask_handed`): the
runs side by side while their keys fit `HANDED_PAGE_ROWS`, and a run of more keys a key
range at a time (`page_end`), each range's last key recorded in the run's partition
(`mark_paged`). It drops each run's partition once its pages are deleted.
"""

from __future__ import annotations

import secrets
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from server.core import ch, ch_params, governance_journal
from server.erasure.domain.scopes import ERASED, PERSON_COLUMNS
from server.erasure.store.census import (
    CONTENT_DAILY_MASKS,
    CONTENT_MASKS,
    CONTENT_MOVED,
    CONTENT_SHARD_SUBSTRATES,
)
from server.knowledge.domain.content_batch import RESTORES_RUN, RESTORING, TAKEN_BACK, WITHDRAWN
from server.knowledge.domain.content_metering import STORED_BYTES, marker
from server.knowledge.domain.content_postings import POSTING_TABLES
from server.knowledge.domain.org_lists import SummedVersion
from server.settings import settings

# The `pass_marks` passes: the masking pass's watermark, a slice's training mark (written by
# its training), and the compaction pass's two watermarks: erased versions past `compaction`
# get their slice's centres recomputed, and erased heads past `evidence` leave once their
# evidence window ends.
MASKING: Final = "masking"
TRAINING: Final = "training"
COMPACTION: Final = "compaction"
EVIDENCE: Final = "evidence"
# The `pass_sets` kinds besides the head states: a head row below its version's newest, a
# dropped namespace whose every row goes, and a run that handed its posting keys to the
# daily step, one row of org and namespace 0 in the run's own partition. In a handed run's
# partition, the last key of each page of it the daily step deleted (`paged`); in a late
# step's restage run, one row of org and namespace 0 as it begins and one of each namespace
# it has staged (`restaging`).
HEAD: Final = "head"
DROPPING: Final = "dropping"
HANDED: Final = "handed"
PAGED: Final = "paged"
RESTAGING: Final = "restaging"
# The one ended state a head change takes back: `knowledge.restore` makes a deleted version
# live again and writes its code rows, chunk terms and postings again.
DELETED: Final = "deleted"

# The tables a masking delete reads by kind, by name on the shard, and the states each
# takes; and those of the daily step, whose keys the hourly runs hand over.
MASKED: Final = {t.removeprefix("content."): s for t, s in CONTENT_MASKS.items()}
DAILY_MASKED: Final = {t.removeprefix("content."): s for t, s in CONTENT_DAILY_MASKS.items()}
# The staged states whose run hands its keys over.
DAILY_STATES: Final = frozenset(s for states in DAILY_MASKED.values() for s in states)
# How long `pass_sets` keeps a run's keys, its TTL: a handed run no daily step reads leaves
# this long after it was handed over.
SETS_KEPT: Final = timedelta(days=30)
# Every table a dropped namespace leaves but its `placement` row, which stays as evidence,
# and `pass_sets`, whose partitions go by run.
DROPPED: Final = tuple(
    t
    for s in CONTENT_SHARD_SUBSTRATES
    if (t := s.table.removeprefix("content.")) not in ("placement", "pass_sets")
)
# Compact parts with block columns: a delete writes a patch part instead of rewriting them
# (docs/architecture/content-shards.md#partitions-and-parts).
PATCHED: Final = frozenset({"heads", "vectors", "chunk_terms"})
# Sealed rows, which merges remove: the compaction pass leaves their masks.
SEALED: Final = frozenset({"segments", "document_blobs", "held_keys"})

_KEYS = "{keys:Array(Tuple(UInt64, UInt64))}"
_AT = f"indexOf({_KEYS}, (org_id, ns_id))"
# A version names its writer's erasure where a person column holds `<erased>` (a scrub).
_SCRUBBED = " OR ".join(f"{c} = {{erased:String}}" for c in PERSON_COLUMNS)
_COLUMNS = "org_id, ns_id, run, kind, doc_key, content_version, head_version, org, namespace"

# A run's keys, in one insert:
# - each version with a head row inserted in its namespace's window, by its newest head read
#   under the decision settings: one row of its state unless it is live, and one row of each
#   head row below the newest of an erased, scrubbed or withdrawn version (a withdrawn one
#   never heads its document, and its erasure leaves the batch's row below its own);
# - each version whose segments its namespace's orphan window holds and that has no head
#   row: a batch that never reached its head insert, which no head insert can still land
#   for, staged as `withdrawn`, as its closing record would end it;
# - each version a restore's marker inserted in its namespace's window less the orphan lag
#   names, whose newest head is still `deleted`: a restore that did not land and no longer
#   can, staged as `deleted`, so its rows go, and the version's own that a run left for the
#   marker;
# - each dropped namespace.
_STAGE = f"""/* content:masking_stage */
INSERT INTO pass_sets ({_COLUMNS})
SELECT org_id, ns_id, {{run:UInt64}}, staged.1, doc_key, content_version, staged.2, org, namespace
FROM (
    SELECT org_id, ns_id, doc_key, content_version, any(org) AS org,
           any(namespace) AS namespace, max(head_version) AS top,
           toString(argMax(state, head_version)) AS newest,
           argMax({_SCRUBBED}, head_version) AS scrubbed,
           groupArray(head_version) AS versions
    FROM heads
    WHERE (org_id, ns_id) IN {_KEYS}
      AND (org_id, ns_id, doc_key, content_version) IN (
          SELECT org_id, ns_id, doc_key, content_version FROM heads
          WHERE (org_id, ns_id) IN {_KEYS}
            AND ins_time > {{lowest:DateTime64(3)}} AND ins_time <= {{upto:DateTime64(3)}}
            AND ins_time > {{since:Array(DateTime64(3))}}[{_AT}])
    GROUP BY org_id, ns_id, doc_key, content_version
    HAVING newest != 'live' OR scrubbed
)
ARRAY JOIN arrayConcat(
    if(newest = 'live', [], [(newest, toUInt64(0))]),
    if(newest IN ('erased', 'withdrawn') OR scrubbed,
       arrayMap(v -> ('{HEAD}', v), arrayFilter(v -> v < top, versions)), [])
) AS staged
UNION ALL
SELECT org_id, ns_id, {{run:UInt64}}, 'withdrawn', doc_key, content_version, 0,
       any(org), any(namespace)
FROM segments
WHERE (org_id, ns_id) IN {_KEYS}
  AND content_version > {{orphans_from:UInt64}} AND content_version <= {{orphans_to:UInt64}}
  AND content_version > {{orphans_after:Array(UInt64)}}[{_AT}]
  AND (org_id, ns_id, doc_key, content_version) NOT IN (
      SELECT org_id, ns_id, doc_key, content_version FROM heads
      WHERE (org_id, ns_id) IN {_KEYS} AND ins_time > {{headed_since:DateTime64(3)}})
GROUP BY org_id, ns_id, doc_key, content_version
UNION ALL
SELECT org_id, ns_id, {{run:UInt64}}, '{DELETED}', doc_key, content_version, 0,
       any(org), any(namespace)
FROM heads
WHERE (org_id, ns_id) IN {_KEYS}
  AND (org_id, ns_id, doc_key, content_version) IN (
      SELECT org_id, ns_id, doc_key, content_version FROM pass_sets
      WHERE run = {RESTORES_RUN} AND kind = '{RESTORING}' AND (org_id, ns_id) IN {_KEYS}
        AND ins_time > {{markers_after:Array(DateTime64(3))}}[{_AT}]
        AND ins_time <= {{marker_cutoff:DateTime64(3)}})
GROUP BY org_id, ns_id, doc_key, content_version
HAVING toString(argMax(state, head_version)) = '{DELETED}'
UNION ALL
SELECT d.1, d.2, {{run:UInt64}}, '{DROPPING}', toFixedString('', 16), 0, 0, '', ''
FROM (SELECT arrayJoin({{dropping:Array(Tuple(UInt64, UInt64))}}) AS d)
"""


def _key_bound(prefix: str, op: str) -> str:
    """Where a row's key, (org_id, ns_id, doc_key, content_version), is `op` ('>' or '<=')
    the key `prefix` binds (`_key_params`). It compares a column at a time: the primary
    key's index reads no tuple comparison, and a page would then read its whole run."""
    # Hex: a raw doc key would leave text that is not UTF-8 in the query log.
    doc = f"toFixedString(unhex({{{prefix}_doc:String}}), 16)"
    leading = [
        ("org_id", f"{{{prefix}_org:UInt64}}"),
        ("ns_id", f"{{{prefix}_ns:UInt64}}"),
        ("doc_key", doc),
    ]
    bound = f"content_version {op} {{{prefix}_version:UInt64}}"
    strict = op.rstrip("=")
    for column, value in reversed(leading):
        bound = f"({column} {strict} {value} OR ({column} = {value} AND {bound}))"
    return bound


# The rows a delete reads of `pass_sets`: its run's, or a page of the daily step's handed
# runs' keys, those past the page's first key and up to its last.
RUN: Final = "run = {run:UInt64}"
PAGE: Final = (
    f"run IN {{runs:Array(UInt64)}} AND {_key_bound('after', '>')} AND {_key_bound('upto', '<=')}"
)


def _restored(of_run: str) -> str:
    """The deleted versions of the runs `of_run` reads that a restore made live again or
    can still make live when a delete reads them, whose rows the delete leaves: those whose
    newest head is `live`, and those a restore's marker names at their newest head, inserted
    after `marker_cutoff`. A restore inserts its marker before the version's rows and its
    head after them, so a delete that could take those rows, which reads its subquery after
    the rows it may take were inserted, finds one or the other. An older marker's restore
    has landed or never will. Markers stay until their namespace's drop, so the marker read
    takes only the runs' namespaces, by the key's leading columns."""
    return f"""(org_id, ns_id, doc_key, content_version) NOT IN (
    SELECT org_id, ns_id, doc_key, content_version FROM heads
    WHERE (org_id, ns_id, doc_key, content_version) IN (
        SELECT org_id, ns_id, doc_key, content_version FROM pass_sets
        WHERE {of_run} AND kind = '{DELETED}')
    GROUP BY org_id, ns_id, doc_key, content_version
    HAVING toString(argMax(state, head_version)) = 'live'
        OR (org_id, ns_id, doc_key, content_version, max(head_version)) IN (
            SELECT org_id, ns_id, doc_key, content_version, head_version FROM pass_sets
            WHERE run = {RESTORES_RUN} AND kind = '{RESTORING}'
              AND (org_id, ns_id) IN (
                  SELECT org_id, ns_id FROM pass_sets
                  WHERE {of_run} AND kind = '{DELETED}')
              AND ins_time > {{marker_cutoff:DateTime64(3)}}))"""


_STAGED = (
    "/* content:masking_staged */ SELECT kind, count() AS n FROM pass_sets "
    "WHERE run = {run:UInt64} GROUP BY kind"
)
_DROPPING_PAIRS = (
    f"(org_id, ns_id) IN (SELECT org_id, ns_id FROM pass_sets WHERE run = {{run:UInt64}} "
    f"AND kind = '{DROPPING}')"
)
_MARKS = (
    "/* content:pass_marks_read */ SELECT org_id, ns_id, pass, watermark, cleared, nonce, "
    "ins_time FROM pass_marks FINAL WHERE pass IN {passes:Array(String)}"
)
_NOW = "/* content:shard_now */ SELECT now64(3) AS now"


# A table whose sort key the version does not lead, with a set index on `content_version`:
# a delete names the versions in a term of their own, which the index reads.
_VERSION_INDEXED: Final = frozenset({"vector_codes_org"})


def delete_key(table: str) -> tuple[str, str]:
    """A version-keyed delete's key on `table` and what it reads of the run's rows: the
    key's leading columns, so the delete reads only the granules of the keys it names, but
    on a table of `_VERSION_INDEXED`."""
    if table == "heads":
        cols = "org_id, ns_id, doc_key, content_version, head_version"
        return f"({cols})", cols
    if table in ("segments", "vectors", "chunk_terms"):
        cols = "content_version, org_id, ns_id, doc_key"
        return f"({cols})", cols
    if table in POSTING_TABLES:
        # A posting or a pair names its document by the key's first 8 bytes, big-endian.
        key8 = "reinterpretAsUInt64(reverse(substring(doc_key, 1, 8)))"
        return (
            "(org_id, ns_id, doc_key8, content_version)",
            f"org_id, ns_id, {key8}, content_version",
        )
    cols = "org_id, ns_id, doc_key, content_version"
    return f"({cols})", cols


def mask_sql(
    table: str, states: Collection[str], dropping: bool, marker: str = "masking", of_run: str = RUN
) -> str:
    """The run's one delete on `table`: the rows of the staged versions of `states`, but
    those of a deleted version a restore made live again or can still make live, and with
    `dropping` every row of the run's dropped namespaces; `marker` names the pass, and
    `of_run` the runs whose rows it reads (`named_sql`)."""
    named = named_sql(table, states, dropping, of_run)
    return f"/* content:{marker} */ DELETE FROM {table} WHERE {named}"


def mask_params(states: Collection[str], cutoff: datetime, *, run: int) -> dict[str, Any]:
    """The parameters of run `run`'s delete (`mask_sql`), which counts the restore markers
    inserted after `cutoff`."""
    return {"run": run, "states": sorted(states), "marker_cutoff": utc(cutoff)}


def named_sql(table: str, states: Collection[str], dropping: bool, of_run: str = RUN) -> str:
    """Where a row of `table` is one the run's delete on it names (`mask_sql`): the staged
    rows of the run (`RUN`), or of a page of the daily step's keys (`PAGE`)."""
    terms = []
    if states:
        key, read = delete_key(table)
        staged = f"{of_run} AND kind IN {{states:Array(String)}}"
        if DELETED in states:
            staged += f" AND {_restored(of_run)}"
        named = f"{key} IN (SELECT {read} FROM pass_sets WHERE {staged})"
        if table in _VERSION_INDEXED:
            versions = f"SELECT content_version FROM pass_sets WHERE {staged}"
            named = f"(content_version IN ({versions}) AND {named})"
        terms.append(named)
    if dropping:
        terms.append(_DROPPING_PAIRS)
    if not terms:
        raise ValueError(f"a masking delete on {table} names no rows")
    return " OR ".join(terms)


def mask_settings(table: str) -> dict[str, Any]:
    """A masking delete's settings: its subquery reads the run's rows while it applies, and
    on a table of `PATCHED` it writes a patch part."""
    patch = ch.SHARD_PATCH_DELETE if table in PATCHED else {}
    return {"allow_nondeterministic_mutations": 1, **patch}


@dataclass(frozen=True)
class Window:
    """A namespace's part of a masking run: its head rows inserted after `since`, and the
    segments of versions written after `orphans_after` (epoch nanoseconds)."""

    org_id: int
    ns_id: int
    since: datetime
    orphans_after: int


@dataclass(frozen=True)
class Mark:
    """A namespace's newest `pass_marks` row of one pass."""

    org_id: int
    ns_id: int
    pass_: str
    watermark: datetime
    cleared: bool
    nonce: UUID
    ins_time: datetime


def utc(at: datetime) -> datetime:
    """`at` as an aware UTC time: the driver reads a `DateTime64` as a naive UTC wall
    time."""
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


async def now(c: ch.ContentShardClient) -> datetime:
    """The shard's clock, which sets every row's `ins_time`."""
    row = await c.query_one(_NOW)
    if row is None:
        raise RuntimeError("a content shard did not answer its clock")
    return utc(row["now"])


async def marks(
    c: ch.ContentShardClient, passes: Sequence[str]
) -> dict[tuple[int, int, str], Mark]:
    """The shard's newest `pass_marks` row of each namespace and pass of `passes`."""
    rows = await c.query_all(_MARKS, {"passes": list(passes)})
    return {
        (int(r["org_id"]), int(r["ns_id"]), str(r["pass"])): Mark(
            int(r["org_id"]),
            int(r["ns_id"]),
            str(r["pass"]),
            utc(r["watermark"]),
            bool(r["cleared"]),
            UUID(str(r["nonce"])),
            utc(r["ins_time"]),
        )
        for r in rows
    }


def mark_row(
    org_id: int, ns_id: int, names: Mapping[str, str], pass_: str, watermark: datetime, nonce: UUID
) -> dict[str, Any]:
    """A pass's watermark row of a namespace, with its `org` and `namespace` (`names`)."""
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        **names,
        "pass": pass_,
        "watermark": utc(watermark),
        "nonce": nonce,
    }


async def write_marks(c: ch.ContentShardClient, rows: Sequence[Mapping[str, Any]]) -> None:
    if rows:
        await c.insert("pass_marks", [dict(r) for r in rows])


def marker_cutoff(upto: datetime, orphan_lag_s: float) -> datetime:
    """The insert time at or before which a run whose window ends at `upto` no longer counts
    a restore marker: the orphan lag before `upto`, by when its restore has landed its head
    or never will."""
    return utc(upto) - timedelta(seconds=orphan_lag_s)


async def stage(
    c: ch.ContentShardClient,
    run: int,
    windows: Sequence[Window],
    *,
    upto: datetime,
    orphans_to: int,
    orphan_lag_s: float,
    cutoff: datetime,
    dropping: Iterable[tuple[int, int]],
) -> None:
    """Stage run `run`'s keys (`_STAGE`): the versions whose heads changed in each window up
    to `upto`, the headless versions written in each orphan window up to `orphans_to`, the
    deleted versions of the restore markers inserted in each window less the orphan lag up
    to `cutoff` (`marker_cutoff`), and the namespaces of `dropping`."""
    since = [utc(w.since) for w in windows]
    after = [w.orphans_after for w in windows]
    orphans_from = min(after, default=orphans_to)
    lowest = min(since, default=upto)
    # Every head row of a version written in an orphan window is inserted after the version
    # was written; the lag covers the writer's clock against the shard's.
    headed_since = datetime.fromtimestamp(max(0.0, orphans_from / 1e9 - orphan_lag_s), UTC)
    epoch = datetime.fromtimestamp(0, UTC)
    lag = timedelta(seconds=orphan_lag_s)
    # A retry selects again what a cut attempt left: a deduplication token, which names each
    # block by its index, would drop the retry's first blocks whatever they hold.
    await c.execute(
        _STAGE,
        {
            "run": run,
            "keys": [(w.org_id, w.ns_id) for w in windows],
            "since": since,
            "lowest": lowest,
            "upto": utc(upto),
            "erased": ERASED,
            "orphans_from": orphans_from,
            "orphans_to": orphans_to,
            "orphans_after": after,
            "headed_since": headed_since,
            "markers_after": [max(epoch, s - lag) for s in since],
            "marker_cutoff": utc(cutoff),
            "dropping": sorted(dropping),
        },
        dedup=False,
    )


async def staged(c: ch.ContentShardClient, run: int) -> dict[str, int]:
    """Run `run`'s rows by kind, read back under sequential consistency."""
    rows = await c.query_all(_STAGED, {"run": run})
    return {str(r["kind"]): int(r["n"]) for r in rows}


async def mask(
    c: ch.ContentShardClient,
    table: str,
    run: int,
    states: Collection[str],
    dropping: bool,
    *,
    cutoff: datetime,
) -> None:
    """Run `run`'s delete on `table` (`mask_sql`), returned once applied: a patch part on a
    table of `PATCHED`, a mask every replica has applied on any other. It counts the restore
    markers inserted after `cutoff` (`marker_cutoff`)."""
    sql = mask_sql(table, states, dropping)
    params = mask_params(states, cutoff, run=run)
    with governance_journal.not_journalled("content.masking"):
        await c.execute(sql, params, settings=mask_settings(table))


# -- the daily step ------------------------------------------------------------------------

# A staged key as the daily step pages a run's keys: org, namespace, document key, version.
Key = tuple[int, int, bytes, int]
# Before and past every staged key: a version is its write time in nanoseconds, never 0.
FIRST_KEY: Final[Key] = (0, 0, bytes(16), 0)
LAST_KEY: Final[Key] = (2**64 - 1, 2**64 - 1, b"\xff" * 16, 2**64 - 1)
# The keys one daily-step delete's set holds at most, with the runs' numbers it binds in one
# form field (`ch_params.FIELD_BYTES`): a page of the handed runs. A set of a million keys
# took 163 MiB on ClickHouse 26.12.
HANDED_PAGE_ROWS: Final = 1_000_000  # not a setting: bounds one delete's set in memory


@dataclass(frozen=True)
class HandedPage:
    """A page of the daily step's keys: those of `runs` past `after` and up to `upto`, in
    key order. A page of whole runs takes every key of them."""

    runs: tuple[int, ...]
    after: Key = FIRST_KEY
    upto: Key = LAST_KEY


# The runs that handed their keys over, whose partitions are left until the daily step, each
# with its keys of the states the step takes.
_HANDED_RUNS = f"""/* content:handed_runs */
SELECT run, countIf(kind IN {{states:Array(String)}}) AS n FROM pass_sets
WHERE run IN (SELECT run FROM pass_sets WHERE org_id = 0 AND ns_id = 0 AND kind = '{HANDED}')
GROUP BY run ORDER BY run
"""
_OLDEST_HANDED = (
    "/* content:handed_oldest */ SELECT ins_time FROM pass_sets "
    f"WHERE org_id = 0 AND ns_id = 0 AND kind = '{HANDED}' ORDER BY ins_time LIMIT 1"
)
# The (org_id, ns_id) of the key `page` keys past `after` in run `run`; the page ends in
# that namespace or an earlier one. The keys are read in the table's order, so ClickHouse
# reads about a page of them and stops. No row: the rest of the run fits one page.
_PAGE_NAMESPACE = f"""/* content:handed_page_namespace */
SELECT org_id, ns_id FROM pass_sets
WHERE run = {{run:UInt64}} AND kind IN {{states:Array(String)}} AND {_key_bound("after", ">")}
ORDER BY org_id, ns_id LIMIT 1 OFFSET {{page:UInt64}}
"""
# The parameter of each state of `DAILY_STATES` in `_PAGE_END`.
_PAGE_STATES: Final = {f"state_{i}": state for i, state in enumerate(sorted(DAILY_STATES))}


def _namespace_keys(param: str) -> str:
    """The first `page` keys past `after` of namespace `ns` of org `org` in run `run`, of
    the state `param` binds. With every column before the document key fixed, ClickHouse
    reads them in the table's order and stops at the limit."""
    return f"""(SELECT org_id, ns_id, doc_key, content_version FROM pass_sets
    WHERE org_id = {{org:UInt64}} AND ns_id = {{ns:UInt64}} AND run = {{run:UInt64}}
    AND kind = {{{param}:String}} AND {_key_bound("after", ">")}
    ORDER BY doc_key, content_version LIMIT {{page:UInt64}})"""


# The page's last key, given the namespace `ns` of org `org` that `_PAGE_NAMESPACE` read:
# the `page`th key of the union of the run's keys past `after` in earlier namespaces (fewer
# than a page) and each state's first `page` keys past `after` in that namespace. A
# namespace's keys are stored state by state, so only a read of one state can stop at its
# limit.
_PAGE_END = f"""/* content:handed_page */
SELECT org_id, ns_id, hex(doc_key) AS doc_key_hex, content_version FROM (
    (SELECT org_id, ns_id, doc_key, content_version FROM pass_sets
    WHERE run = {{run:UInt64}} AND kind IN {{states:Array(String)}} AND {_key_bound("after", ">")}
    AND (org_id < {{org:UInt64}} OR (org_id = {{org:UInt64}} AND ns_id < {{ns:UInt64}})))
    UNION ALL {" UNION ALL ".join(_namespace_keys(p) for p in _PAGE_STATES)}
)
ORDER BY org_id, ns_id, doc_key, content_version LIMIT 1 OFFSET {{skip:UInt64}}
"""
# How `_PAGE_NAMESPACE` and `_PAGE_END` read: in blocks of one granule of `pass_sets` (its
# index_granularity, the default), with no read-ahead buffer. With the defaults, a read in
# key order of a namespace whose keys lie in several parts read ahead in each part about
# as far as the run's end.
_PAGE_READ: Final = {"max_block_size": 8192, "read_in_order_use_buffering": 0}
# The last key of the last page of a run the daily step deleted.
_PAGED_TO = f"""/* content:handed_paged */
SELECT org_id, ns_id, hex(doc_key) AS doc_key_hex, content_version FROM pass_sets
WHERE run = {{run:UInt64}} AND kind = '{PAGED}'
ORDER BY org_id DESC, ns_id DESC, doc_key DESC, content_version DESC LIMIT 1
"""
# A late daily step's keys of one namespace, staged again from its heads whenever they were
# written: each version whose newest head, read under the decision settings, is in a state
# the step takes, one row of that state. The step reads no head row below the newest.
_RESTAGE = """/* content:restage */
INSERT INTO pass_sets (org_id, ns_id, run, kind, doc_key, content_version, org, namespace)
SELECT org_id, ns_id, {run:UInt64}, toString(argMax(state, head_version)) AS newest, doc_key,
       content_version, any(org), any(namespace)
FROM heads
WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
GROUP BY org_id, ns_id, doc_key, content_version
HAVING newest IN {states:Array(String)}
"""
# The newest restage not handed over yet, with when it began.
_RESTAGING = f"""/* content:restaging */
SELECT run, min(ins_time) AS began FROM pass_sets
WHERE org_id = 0 AND ns_id = 0 AND kind IN ('{RESTAGING}', '{HANDED}')
GROUP BY run HAVING countIf(kind = '{HANDED}') = 0
ORDER BY began DESC LIMIT 1
"""
_RESTAGED_IN = (
    "/* content:restaged */ SELECT DISTINCT org_id, ns_id FROM pass_sets "
    f"WHERE run = {{run:UInt64}} AND kind = '{RESTAGING}' AND (org_id, ns_id) != (0, 0)"
)


def _row(run: int, kind: str, key: Key = FIRST_KEY) -> dict[str, Any]:
    """A `pass_sets` row of `kind` in run `run`'s partition at `key`, with no names."""
    org_id, ns_id, doc_key, content_version = key
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "run": run,
        "kind": kind,
        "doc_key": doc_key,
        "content_version": content_version,
        "org": "",
        "namespace": "",
    }


def _key(row: Mapping[str, Any]) -> Key:
    return (
        int(row["org_id"]),
        int(row["ns_id"]),
        bytes.fromhex(str(row["doc_key_hex"])),
        int(row["content_version"]),
    )


def _key_params(prefix: str, key: Key) -> dict[str, Any]:
    org_id, ns_id, doc_key, content_version = key
    return {
        f"{prefix}_org": org_id,
        f"{prefix}_ns": ns_id,
        f"{prefix}_doc": doc_key.hex(),
        f"{prefix}_version": content_version,
    }


def _key_text(key: Sequence[int | bytes]) -> str:
    """A staged key, or the ids it starts with, as a fault's text writes it: its ids and
    version as numbers and its document key in hex, none of them a name a request sent."""
    return "/".join(part.hex() if isinstance(part, bytes) else str(part) for part in key)


def page_params(page: HandedPage) -> dict[str, Any]:
    """The parameters `PAGE` binds for `page`."""
    return {
        "runs": list(page.runs),
        **_key_params("after", page.after),
        **_key_params("upto", page.upto),
    }


async def hand_over(c: ch.ContentShardClient, run: int) -> None:
    """Hand run `run`'s keys of `DAILY_STATES` to the daily step: its `handed` row, of org
    and namespace 0, in the partition the run keeps, which the step drops."""
    await c.insert("pass_sets", [_row(run, HANDED)])


async def handed_runs(c: ch.ContentShardClient) -> dict[int, int]:
    """The runs that handed their keys over, in order, each with its keys the step takes."""
    rows = await c.query_all(_HANDED_RUNS, {"states": sorted(DAILY_STATES)})
    return {int(r["run"]): int(r["n"]) for r in rows}


def handed_pages(handed: Mapping[int, int]) -> list[tuple[list[int], bool]]:
    """The runs of `handed`, each with its keys, in pages in order: runs side by side while
    their keys sum to at most `HANDED_PAGE_ROWS` and their numbers fit one form field. A run
    of more keys is a page alone, which the step deletes a key range at a time: each page
    comes with whether it is one."""
    pages: list[list[int]] = []
    keys = width = 0
    for run, n in handed.items():
        added = ch_params.rendered_width(run)
        if not pages or keys + n > HANDED_PAGE_ROWS or width + added > ch_params.FIELD_BYTES:
            pages.append([])
            keys, width = 0, 2  # the brackets
        pages[-1].append(run)
        keys += n
        width += added
    return [(runs, len(runs) == 1 and handed[runs[0]] > HANDED_PAGE_ROWS) for runs in pages]


async def page_end(c: ch.ContentShardClient, run: int, after: Key) -> Key | None:
    """The last key of the page of run `run` that starts past `after`, `HANDED_PAGE_ROWS`
    keys on, or None when no key is left past that: the page takes the rest of the run."""
    params = {
        "run": run,
        "states": sorted(DAILY_STATES),
        **_PAGE_STATES,
        "page": HANDED_PAGE_ROWS,
        "skip": HANDED_PAGE_ROWS - 1,
        **_key_params("after", after),
    }
    found = await c.query_all(_PAGE_NAMESPACE, params, settings=_PAGE_READ)
    if not found:
        return None
    namespace = {"org": found[0]["org_id"], "ns": found[0]["ns_id"]}
    rows = await c.query_all(_PAGE_END, {**params, **namespace}, settings=_PAGE_READ)
    if not rows:
        # A page of keys lay past `after`, so this is a fault: taking the rest of the run
        # as the page would send one delete of unbounded size.
        raise RuntimeError(
            f"handed run {run}: no page end in namespace"
            f" {_key_text((namespace['org'], namespace['ns']))} past key {_key_text(after)}"
        )
    return _key(rows[0])


async def paged_to(c: ch.ContentShardClient, run: int) -> Key:
    """The last key of the pages of run `run` a daily step deleted, `FIRST_KEY` for none."""
    row = await c.query_one(_PAGED_TO, {"run": run})
    return FIRST_KEY if row is None else _key(row)


async def mark_paged(c: ch.ContentShardClient, run: int, upto: Key) -> None:
    """Record that a daily step deleted run `run`'s keys up to `upto`."""
    await c.insert("pass_sets", [_row(run, PAGED, upto)])


async def oldest_handed(c: ch.ContentShardClient) -> datetime | None:
    """When the oldest run that handed its keys over and still keeps them did so, or None."""
    row = await c.query_one(_OLDEST_HANDED)
    return None if row is None else utc(row["ins_time"])


async def restaging(c: ch.ContentShardClient) -> tuple[int, datetime] | None:
    """The newest restage begun and not handed over, and when it began; None for none."""
    row = await c.query_one(_RESTAGING)
    return None if row is None else (int(row["run"]), utc(row["began"]))


async def restaged_in(c: ch.ContentShardClient, run: int) -> set[tuple[int, int]]:
    """The (org_id, ns_id) of each namespace the restage of run `run` has staged."""
    rows = await c.query_all(_RESTAGED_IN, {"run": run})
    return {(int(r["org_id"]), int(r["ns_id"])) for r in rows}


async def begin_restage(c: ch.ContentShardClient, run: int, *, at: datetime) -> None:
    """Record in run `run`'s partition that a restage began in it at `at`, by the shard's
    clock: its row of org and namespace 0, which `restaging` reads."""
    await c.insert("pass_sets", [{**_row(run, RESTAGING), "ins_time": utc(at)}])


async def mark_restaged(c: ch.ContentShardClient, run: int, org_id: int, ns_id: int) -> None:
    """Record in run `run`'s partition that its restage staged namespace `ns_id` of org
    `org_id`."""
    await c.insert("pass_sets", [_row(run, RESTAGING, (org_id, ns_id, bytes(16), 0))])


async def restage(c: ch.ContentShardClient, run: int, org_id: int, ns_id: int) -> None:
    """Stage under run `run` every ended version of namespace `ns_id` of org `org_id` that
    the daily step takes, by its newest head (`_RESTAGE`)."""
    params = {"run": run, "org_id": org_id, "ns_id": ns_id, "states": sorted(DAILY_STATES)}
    # A retry selects again what a cut attempt left, as `stage` does.
    await c.execute(_RESTAGE, params, dedup=False)


async def mask_handed(
    c: ch.ContentShardClient, table: str, page: HandedPage, *, cutoff: datetime
) -> None:
    """The daily step's delete on `table`, a posting table, of one page of the handed keys:
    the rows of the page's versions in the states it takes (`DAILY_MASKED`), but those of a
    deleted version a restore made live again or can still make live, counting the restore
    markers inserted after `cutoff`; returned once every replica has applied its mask."""
    states = DAILY_MASKED[table]
    sql = mask_sql(table, states, dropping=False, marker="postings_mask", of_run=PAGE)
    params = {**page_params(page), "states": sorted(states), "marker_cutoff": utc(cutoff)}
    with governance_journal.not_journalled("content.masking"):
        await c.execute(sql, params, settings=mask_settings(table))


# The versions of the summed rows the run's delete on `vector_codes_org` names, in key order
# past the last one read, with their rows: what the org lists' sums lose before that delete
# (`knowledge.app.org_lists.subtract`).
_SUMMED_VERSIONS = (
    "/* content:masking_org_versions */ SELECT org_id, model, ns_id, hex(doc_key) AS doc_key_hex, "
    "content_version, count() AS n FROM vector_codes_org WHERE summed = 1 AND ({named}){past} "
    "GROUP BY org_id, model, ns_id, doc_key, content_version "
    "ORDER BY org_id, model, ns_id, doc_key, content_version LIMIT {limit:UInt32}"
)
_SUMMED_PAST = (
    " AND (org_id, model, ns_id, doc_key, content_version) > ({a_org:UInt64}, {a_model:String}, "
    "{a_ns:UInt64}, {a_doc:FixedString(16)}, {a_version:UInt64})"
)


async def summed_versions(
    c: ch.ContentShardClient,
    run: int,
    states: Collection[str],
    dropping: bool,
    *,
    limit: int,
    after: SummedVersion | None = None,
) -> list[SummedVersion]:
    """Up to `limit` versions with summed rows that run `run`'s delete on `vector_codes_org`
    names (`mask`), past `after`, in key order."""
    sql = _SUMMED_VERSIONS.replace("{named}", named_sql("vector_codes_org", states, dropping))
    params: dict[str, Any] = {"run": run, "states": sorted(states), "limit": limit}
    if after is None:
        sql = sql.replace("{past}", "")
    else:
        sql = sql.replace("{past}", _SUMMED_PAST)
        params.update(
            a_org=after.org_id,
            a_model=after.model,
            a_ns=after.ns_id,
            a_doc=after.doc_key,
            a_version=after.content_version,
        )
    rows = await c.query_all(sql, params)
    return [
        SummedVersion(
            int(r["org_id"]),
            str(r["model"]),
            int(r["ns_id"]),
            bytes.fromhex(str(r["doc_key_hex"])),
            int(r["content_version"]),
            int(r["n"]),
        )
        for r in rows
    ]


def new_run() -> int:
    """A run number, drawn at random and never 0, the restore markers' partition
    (`RESTORES_RUN`): a masking run and a compaction run on one shard never share a
    partition of `pass_sets`."""
    return 1 + secrets.randbelow(2**63 - 1)


async def drop_run(c: ch.ContentShardClient, run: int) -> None:
    """Drop run `run`'s partition of `pass_sets`, which is not a mutation. A partition id is
    the run number, which a statement cannot bind: it is an int, written in."""
    await c.execute(f"/* content:masking_done */ ALTER TABLE pass_sets DROP PARTITION {int(run)}")


# -- a dropped namespace -------------------------------------------------------------------

_FORGET_PLACEMENT = (
    "/* content:namespace_dropped */ DELETE FROM placement WHERE org_id = {org_id:UInt64} "
    "AND ns_id IN {ns_ids:Array(UInt64)} AND state != 'dropped'"
)
# A dropped namespace's restore markers, in the partition no run drops.
_FORGET_RESTORES = (
    f"/* content:restores_dropped */ DELETE FROM pass_sets WHERE run = {RESTORES_RUN} "
    "AND (org_id, ns_id) IN {pairs:Array(Tuple(UInt64, UInt64))}"
)
# A dropped namespace's rows on the cell's service: its batch logs and its term statistics.
_FORGET_LOGS = (
    "/* content:batch_log_drop */ DELETE FROM loom.content_batch_logs "
    "WHERE (org_id, ns_id) IN {pairs:Array(Tuple(UInt64, UInt64))}"
)
_FORGET_TERM_STATS = (
    "/* content:term_stats_drop */ DELETE FROM loom.content_term_stats "
    "WHERE (org_id, ns_id) IN {pairs:Array(Tuple(UInt64, UInt64))}"
)
# The org lists' records of the namespace on the shard: the run subtracted its members
# before its deletes, and no row of it is left to subtract or sum.
_FORGET_ORG_LISTS = (
    "/* content:org_lists_drop */ DELETE FROM loom.content_org_lists "
    "WHERE shard = {shard:UInt64} AND (org_id, ns_id) IN {pairs:Array(Tuple(UInt64, UInt64))}"
)


# The dropped namespaces with rows below their `dropped` row.
_DROPPED_BELOW = (
    "/* content:namespace_dropped_below */ SELECT org_id, ns_id FROM placement "
    "GROUP BY org_id, ns_id HAVING count() > 1 AND argMax(state, generation) = 'dropped'"
)


async def dropped_below(c: ch.ContentShardClient) -> list[tuple[int, int]]:
    """(org_id, ns_id) of each dropped namespace whose older `placement` rows are left."""
    rows = await c.query_all(_DROPPED_BELOW)
    return [(int(r["org_id"]), int(r["ns_id"])) for r in rows]


async def forget_placements(c: ch.ContentShardClient, org_id: int, ns_ids: Sequence[int]) -> None:
    """Delete the rows below each dropped namespace's `dropped` `placement` row, which stays
    as evidence: a census that counts without FINAL finds that row alone."""
    await c.execute(_FORGET_PLACEMENT, {"org_id": org_id, "ns_ids": sorted(ns_ids)})


async def forget_restores(c: ch.ContentShardClient, pairs: Collection[tuple[int, int]]) -> None:
    """Delete the restore markers of each dropped (org_id, ns_id) of `pairs`."""
    await c.execute(_FORGET_RESTORES, {"pairs": sorted(pairs)})


async def forget_cell_rows(orgs: Collection[str], pairs: Collection[tuple[int, int]]) -> None:
    """Delete the batch logs and the term statistics of each dropped (org_id, ns_id) of
    `pairs` from the cell's service, one lightweight delete a table, each waited for."""
    if not pairs:
        return
    params = {"pairs": sorted(pairs)}
    with governance_journal.not_journalled("content.namespace_drop"):
        for sql in (_FORGET_LOGS, _FORGET_TERM_STATS):
            await ch.mutate_org(sorted(orgs), sql, params)


async def forget_org_lists(
    orgs: Collection[str], shard: int, pairs: Collection[tuple[int, int]]
) -> None:
    """Delete the org lists' records of each dropped (org_id, ns_id) of `pairs` on shard
    `shard` from the cell's service, waited for."""
    if not pairs:
        return
    params = {"shard": shard, "pairs": sorted(pairs)}
    with governance_journal.not_journalled("content.namespace_drop"):
        await ch.mutate_org(sorted(orgs), _FORGET_ORG_LISTS, params)


# -- the compaction pass -------------------------------------------------------------------

# Each table of the shard's database with a part a delete masked, or a patch part.
_MASKED_TABLES = (
    "/* content:compaction_tables */ SELECT table, max(has_lightweight_delete) AS masked, "
    "max(startsWith(name, 'patch-')) AS patched FROM system.parts "
    "WHERE database = currentDatabase() AND active GROUP BY table "
    "HAVING masked OR patched ORDER BY table"
)
# The parts a table's patch parts may mask: each active part of a partition with a patch
# part whose data version is below the patch's newest block, so it was written before it.
_PATCHED_PARTS = """/* content:compaction_parts */
SELECT p.name AS name
FROM system.parts AS p
INNER JOIN (
    SELECT extract(partition_id, '^patch-[0-9a-f]+-(.*)$') AS partition_id,
           max(max_block_number) AS top
    FROM system.parts
    WHERE database = currentDatabase() AND table = {table:String} AND active
      AND startsWith(name, 'patch-')
    GROUP BY partition_id
) AS patches ON p.partition_id = patches.partition_id
WHERE p.database = currentDatabase() AND p.table = {table:String} AND p.active
  AND NOT startsWith(p.name, 'patch-') AND p.data_version < patches.top
ORDER BY p.name
"""
# The versions with an erased head inserted in their namespace's span.
_ERASED_IN = f"""(org_id, ns_id, doc_key, content_version) IN (
          SELECT org_id, ns_id, doc_key, content_version FROM heads
          WHERE (org_id, ns_id) IN {_KEYS} AND state = 'erased'
            AND ins_time > {{lowest:DateTime64(3)}} AND ins_time <= {{highest:DateTime64(3)}}
            AND ins_time > {{since:Array(DateTime64(3))}}[{_AT}]
            AND ins_time <= {{upto:Array(DateTime64(3))}}[{_AT}])"""
# The erased heads past each namespace's evidence window, in its span: a version whose
# erased head is its only head row loses it, and one with earlier rows left loses those
# first, so its erased head stays for the next run.
_ERASED_HEADS = f"""/* content:compaction_erased_heads */
INSERT INTO pass_sets ({_COLUMNS})
SELECT org_id, ns_id, {{run:UInt64}}, '{HEAD}', doc_key, content_version, staged, org, namespace
FROM (
    SELECT org_id, ns_id, doc_key, content_version, any(org) AS org,
           any(namespace) AS namespace, max(head_version) AS top,
           groupArray(head_version) AS versions
    FROM heads
    WHERE (org_id, ns_id) IN {_KEYS} AND {_ERASED_IN}
    GROUP BY org_id, ns_id, doc_key, content_version
    HAVING toString(argMax(state, head_version)) = 'erased'
)
ARRAY JOIN if(length(versions) = 1, versions, arrayFilter(v -> v < top, versions)) AS staged
"""
# Each namespace's earliest erased head in its span whose version still has earlier rows:
# its evidence watermark stays below it.
_ERASED_LEFT = f"""/* content:compaction_erased_left */
SELECT org_id, ns_id, min(erased_at) AS erased_at FROM (
    SELECT org_id, ns_id, maxIf(ins_time, state = 'erased') AS erased_at
    FROM heads
    WHERE (org_id, ns_id) IN {_KEYS} AND {_ERASED_IN}
    GROUP BY org_id, ns_id, doc_key, content_version
    HAVING count() > 1 AND toString(argMax(state, head_version)) = 'erased'
)
GROUP BY org_id, ns_id
"""
# The namespaces with a version erased in their span: their slices' centres still average
# its vectors.
_ERASED_SINCE = f"""/* content:compaction_erased */
SELECT DISTINCT org_id, ns_id FROM heads WHERE (org_id, ns_id) IN {_KEYS} AND {_ERASED_IN}
"""


@dataclass(frozen=True)
class Span:
    """A namespace's head rows inserted after `since` and up to `upto`."""

    org_id: int
    ns_id: int
    since: datetime
    upto: datetime


@dataclass(frozen=True)
class Masked:
    """A table of a shard with masked parts (`masked`) or patch parts (`patched`)."""

    table: str
    masked: bool
    patched: bool


async def masked_tables(c: ch.ContentShardClient) -> list[Masked]:
    rows = await c.query_all(_MASKED_TABLES)
    return [Masked(str(r["table"]), bool(r["masked"]), bool(r["patched"])) for r in rows]


# One row from each replica of the service that answers: one that does not is skipped.
_REPLICAS: Final = (
    "/* content:compaction_replicas */ SELECT count() AS n "
    "FROM clusterAllReplicas({cluster:String}, system.one) SETTINGS skip_unavailable_shards = 1"
)


async def replicas_answering(c: ch.ContentShardClient) -> int:
    """How many replicas of the service behind `c`, those of the cluster `ch_cluster`
    names, answer now. A cluster the service does not know, or none set, fails the read."""
    row = await c.query_one(_REPLICAS, {"cluster": settings.ch_cluster})
    return int((row or {}).get("n") or 0)


async def patched_parts(c: ch.ContentShardClient, table: str) -> list[str]:
    """The active parts of `table` that its patch parts may mask, by name."""
    rows = await c.query_all(_PATCHED_PARTS, {"table": table})
    return [str(r["name"]) for r in rows]


# A compaction rewrite returns once every replica has applied it.
_WAITED: Final = {"mutations_sync": 2}


def _table(table: str, of: Collection[str]) -> str:
    """`table` as a statement names it, one of `of`: a statement cannot bind a table."""
    if table not in of:
        raise ValueError(f"{table!r} is no content table this pass rewrites")
    return table


async def apply_mask(c: ch.ContentShardClient, table: str) -> None:
    """Rewrite `table`'s masked parts without their masked rows, waited for."""
    await c.execute(
        f"/* content:compaction */ ALTER TABLE {_table(table, DROPPED)} APPLY DELETED MASK",
        settings=_WAITED,
    )


async def rewrite_patched(c: ch.ContentShardClient, table: str, parts: Sequence[str]) -> None:
    """Rewrite `parts` of `table` without the rows its patch parts mask, waited for: an
    `APPLY DELETED MASK` keeps them, since a part a patch masks has no mask of its own."""
    with governance_journal.not_journalled("content.compaction"):
        await c.execute(
            f"/* content:compaction */ ALTER TABLE {_table(table, PATCHED)} DELETE "
            "WHERE _row_exists = 0 AND _part IN {parts:Array(String)}",
            {"parts": list(parts)},
            settings=_WAITED,
        )


def _spans(spans: Sequence[Span]) -> dict[str, Any]:
    since = [utc(s.since) for s in spans]
    upto = [utc(s.upto) for s in spans]
    return {
        "keys": [(s.org_id, s.ns_id) for s in spans],
        "since": since,
        "upto": upto,
        "lowest": min(since),
        "highest": max(upto),
    }


async def stage_erased_heads(
    c: ch.ContentShardClient, run: int, spans: Sequence[Span]
) -> dict[tuple[int, int], datetime]:
    """Stage under run `run` the erased heads of `spans` that leave, and the earlier rows
    of the others (`_ERASED_HEADS`). The earliest erased head of each namespace whose
    version kept earlier rows, which its watermark stays below."""
    if not spans:
        return {}
    params = _spans(spans)
    await c.execute(_ERASED_HEADS, {**params, "run": run}, dedup=False)
    rows = await c.query_all(_ERASED_LEFT, params)
    return {(int(r["org_id"]), int(r["ns_id"])): utc(r["erased_at"]) for r in rows}


async def erased_in(c: ch.ContentShardClient, spans: Sequence[Span]) -> set[tuple[int, int]]:
    """The namespaces of `spans` with an erased head inserted in their span."""
    if not spans:
        return set()
    rows = await c.query_all(_ERASED_SINCE, _spans(spans))
    return {(int(r["org_id"]), int(r["ns_id"])) for r in rows}


async def delete_heads(c: ch.ContentShardClient, run: int) -> None:
    """The compaction run's one delete on `heads`: the head rows it staged."""
    with governance_journal.not_journalled("content.compaction"):
        await c.execute(
            mask_sql("heads", (HEAD,), False),
            {"run": run, "states": [HEAD]},
            settings=mask_settings("heads"),
        )


# -- the retired-version purge -------------------------------------------------------------

# The purge's watermarks, a namespace's newest end of each window it purged: superseded
# versions past the retirement window, and deleted ones past the restore window.
RETIRED_SUPERSEDED: Final = "retired_superseded"
RETIRED_DELETED: Final = "retired_deleted"
# The `pass_sets` kind of a version the purge deletes, one row a head row of it.
RETIRED: Final = "retired"
# The tables the purge deletes a version's rows from, in order: its segments and vectors,
# the per-document tables a content document's rows live in, and last its heads, through
# which a run cut short finds the version again. The masking pass deleted the index rows of
# a superseded or deleted version already (`MASKED`).
RETIRED_TABLES: Final = ("segments", "vectors", *CONTENT_MOVED, "heads")

# A run's versions, in one insert: each version of an `imported` document whose newest
# head is `superseded` since `superseded_upto` or earlier, or `deleted` since `deleted_upto`
# or earlier, found by that head inserted in its namespace's window, one row a head row.
_RETIRED_IN = """(
    (state = 'superseded' AND ins_time > {superseded_since:Array(DateTime64(3))}[{at}]
        AND ins_time <= {superseded_upto:DateTime64(3)})
    OR (state = 'deleted' AND ins_time > {deleted_since:Array(DateTime64(3))}[{at}]
        AND ins_time <= {deleted_upto:DateTime64(3)}))"""
_STAGE_RETIRED = f"""/* content:retired_stage */
INSERT INTO pass_sets ({_COLUMNS})
SELECT org_id, ns_id, {{run:UInt64}}, '{RETIRED}', doc_key, content_version, head, org, namespace
FROM (
    SELECT org_id, ns_id, doc_key, content_version, any(org) AS org,
           any(namespace) AS namespace,
           toString(argMax(state, head_version)) AS newest,
           argMax(source_class, head_version) AS class,
           argMax(ins_time, head_version) AS ended,
           groupArray(head_version) AS versions
    FROM heads
    WHERE (org_id, ns_id) IN {_KEYS}
      AND (org_id, ns_id, doc_key, content_version) IN (
          SELECT org_id, ns_id, doc_key, content_version FROM heads
          WHERE (org_id, ns_id) IN {_KEYS} AND {_RETIRED_IN.replace("{at}", _AT)})
    GROUP BY org_id, ns_id, doc_key, content_version
    HAVING class = 'imported'
       AND ((newest = 'superseded' AND ended <= {{superseded_upto:DateTime64(3)}})
         OR (newest = 'deleted' AND ended <= {{deleted_upto:DateTime64(3)}}))
)
ARRAY JOIN versions AS head
"""


@dataclass(frozen=True)
class Retired:
    """A namespace's part of a purge run: its superseded heads inserted after
    `superseded_since`, and its deleted heads inserted after `deleted_since`."""

    org_id: int
    ns_id: int
    superseded_since: datetime
    deleted_since: datetime


async def stage_retired(
    c: ch.ContentShardClient,
    run: int,
    windows: Sequence[Retired],
    *,
    superseded_upto: datetime,
    deleted_upto: datetime,
) -> None:
    """Stage run `run`'s versions (`_STAGE_RETIRED`) of each namespace of `windows`."""
    await c.execute(
        _STAGE_RETIRED,
        {
            "run": run,
            "keys": [(w.org_id, w.ns_id) for w in windows],
            "superseded_since": [utc(w.superseded_since) for w in windows],
            "deleted_since": [utc(w.deleted_since) for w in windows],
            "superseded_upto": utc(superseded_upto),
            "deleted_upto": utc(deleted_upto),
        },
        dedup=False,
    )


# The head states that end a version, onto which nothing is carried.
_ENDED: Final = ("erased", WITHDRAWN, TAKEN_BACK)
# The versions a run stages, and the documents they are of.
_OF_RUN = f"FROM pass_sets WHERE {RUN} AND kind = '{RETIRED}'"
_RETIRED_VERSIONS = f"SELECT org_id, ns_id, doc_key, content_version {_OF_RUN}"
_RETIRED_DOCS = f"SELECT org_id, ns_id, doc_key {_OF_RUN}"
# The versions a run leaves of the documents it stages a version of, each with its revision
# and its writer's identity: those it does not stage that no erasure, withdrawal or
# take-back ended.
_LEFT = f"""SELECT org_id, ns_id, doc_key, content_version,
        argMax(revision, head_version) AS revision, argMax(agent, head_version) AS agent,
        argMax(user_id, head_version) AS user_id,
        argMax(session_id, head_version) AS session_id
    FROM heads
    WHERE (org_id, ns_id, doc_key) IN ({_RETIRED_DOCS})
      AND (org_id, ns_id, doc_key, content_version) NOT IN ({_RETIRED_VERSIONS})
    GROUP BY org_id, ns_id, doc_key, content_version
    HAVING toString(argMax(state, head_version)) NOT IN {_ENDED}"""
# A person's decision on a held value (a released or purged row) that is still the value's
# newest row, on a staged version: stored again on the document's newest version the run
# leaves, at its revision and under its writer, with no placeholders, preview or sealed
# value, as main's purge carries a decision to its floor (`held_items.carry_decisions`).
_CARRY_DECISIONS = f"""/* content:retired_carry_decisions */
INSERT INTO knowledge_held_items
SELECT * EXCEPT (floor) REPLACE (
    floor.1 AS content_version, floor.2 AS revision, floor.3 AS agent, floor.4 AS user_id,
    floor.5 AS session_id, CAST([], 'Array(UInt32)') AS char_starts, '' AS preview_enc,
    '' AS sealed_span, greatest(version + 1, toUInt64(toUnixTimestamp64Nano(now64(9))))
    AS version, now64(3) AS ins_time)
FROM (
    WITH (SELECT (groupArray(k), groupArray(v)) FROM (
              SELECT (org_id, ns_id, doc_key) AS k,
                     max((content_version, revision, agent, user_id, session_id)) AS v
              FROM ({_LEFT}) GROUP BY k)) AS floors
    SELECT *, floors.2[indexOf(floors.1, (org_id, ns_id, doc_key))] AS floor
    FROM knowledge_held_items FINAL
    WHERE (org_id, ns_id, doc_key) IN ({_RETIRED_DOCS})
      AND (org_id, ns_id, doc_key, content_version) IN ({_RETIRED_VERSIONS})
      AND state != 'held' AND removed = 0
      AND has(floors.1, (org_id, ns_id, doc_key)))"""
# The rows of a snapshot on a staged version that a catalog row of a version the run leaves
# names: stored again on the newest such version, whose catalog serves them, as main keeps
# a snapshot's rows at the version they were written at while a later catalog row names
# them (`datasets.forget_published`). A row that version holds already is not inserted
# again.
_CARRY_SNAPSHOTS = f"""/* content:retired_carry_snapshots */
INSERT INTO dataset_rows
SELECT * EXCEPT (onto) REPLACE (onto AS content_version, now64(3) AS ins_time)
FROM (
    WITH (SELECT (groupArray(k), groupArray(v)) FROM (
              SELECT (org_id, ns_id, doc_key, dataset_id, snapshot_id) AS k,
                     max(content_version) AS v
              FROM datasets FINAL
              WHERE (org_id, ns_id, doc_key) IN ({_RETIRED_DOCS})
                AND (org_id, ns_id, doc_key, content_version) IN (
                    SELECT org_id, ns_id, doc_key, content_version FROM ({_LEFT}))
              GROUP BY k)) AS named
    SELECT *,
           named.2[indexOf(named.1, (org_id, ns_id, doc_key, dataset_id, snapshot_id))] AS onto
    FROM dataset_rows
    WHERE (org_id, ns_id, doc_key, content_version) IN ({_RETIRED_VERSIONS})
      AND has(named.1, (org_id, ns_id, doc_key, dataset_id, snapshot_id))
      AND (org_id, ns_id, doc_key, onto, dataset_id, snapshot_id, row_id) NOT IN (
          SELECT org_id, ns_id, doc_key, content_version, dataset_id, snapshot_id, row_id
          FROM dataset_rows WHERE (org_id, ns_id, doc_key) IN ({_RETIRED_DOCS})))"""


async def carry_forward(c: ch.ContentShardClient, run: int) -> None:
    """Before run `run`'s deletes, what a version the run leaves still needs of a staged
    one, stored on it: a person's decision on a held value (`_CARRY_DECISIONS`), so a sync
    after the version retired reads the decision and does not hold the value again, and the
    rows of a snapshot its catalog names (`_CARRY_SNAPSHOTS`). A document the run leaves no
    version of keeps neither, as main's purge of a whole address keeps no decision. A run
    cut short carries again what it did not: a decision it carried is no longer on a staged
    version, and a snapshot row it carried is not inserted twice."""
    for sql in (_CARRY_DECISIONS, _CARRY_SNAPSHOTS):
        await c.execute(sql, {"run": run}, dedup=False)


async def purge(c: ch.ContentShardClient, table: str, run: int) -> None:
    """Run `run`'s one delete on `table` (`RETIRED_TABLES`): the rows of its staged
    versions, returned once applied; on a table of `PATCHED` a patch part, which reads apply
    and the next merge folds in, so no part is rewritten whole."""
    sql = mask_sql(_table(table, RETIRED_TABLES), (RETIRED,), False, "retired_purge")
    with governance_journal.not_journalled("content.retired_purge"):
        await c.execute(sql, {"run": run, "states": [RETIRED]}, settings=mask_settings(table))


# -- the compaction bound and the space pass -----------------------------------------------

# Each org with an active namespace on the shard, with the bytes its active namespaces store
# there at the shard's newest hour the metering worker metered them
# (`server/knowledge/app/content_metering.py`): 0 for a namespace it has not metered.
_ORG_STORED = """/* content:compaction_org_stored */
WITH (SELECT max(hour) FROM metering
      WHERE org_id = 0 AND ns_id = 0 AND metric = {stored_marker:String}) AS stored_hour
SELECT p.org_id AS org_id, toInt64(sum(m.value)) AS stored_bytes
FROM (SELECT DISTINCT org_id, ns_id FROM placement FINAL WHERE state = 'active') AS p
LEFT JOIN (
    SELECT org_id, ns_id, value FROM metering
    WHERE (org_id, ns_id) IN (SELECT org_id, ns_id FROM placement FINAL WHERE state = 'active')
      AND hour = stored_hour AND metric = {stored:String}
) AS m ON m.org_id = p.org_id AND m.ns_id = p.ns_id
GROUP BY p.org_id
"""


# The pass marks of a shard's compaction cadence, under org and namespace 0: when its masked
# parts were last rewritten (`REWRITE`), when its space pass last ran (`SPACE`), when the
# masking pass's daily step last ran (`POSTINGS`) and when a late step last staged every
# ended version on the shard again (`RESTAGED`).
REWRITE: Final = "rewrite"
SPACE: Final = "space"
POSTINGS: Final = "postings"
RESTAGED: Final = "restaged"
# The sealed table the space pass rewrites, whose masked rows no compaction does.
SPACE_TABLE: Final = "segments"

# Each partition of `segments` with masked parts, with its masked rows and its rows: the
# masked ones are read past the deleted mask, and only from the partitions that have one.
_SPACE_SHARES = """/* content:space_shares */
SELECT _partition_id AS partition_id, countIf(NOT _row_exists) AS masked, count() AS total
FROM segments
WHERE _partition_id IN (
    SELECT partition_id FROM system.parts
    WHERE database = currentDatabase() AND table = 'segments' AND active
      AND has_lightweight_delete)
GROUP BY partition_id ORDER BY partition_id
"""


@dataclass(frozen=True)
class Share:
    """A `segments` partition's masked rows out of its rows."""

    partition_id: str
    masked: int
    total: int


def shard_mark_row(pass_: str, at: datetime) -> dict[str, Any]:
    """The shard's `pass_` mark (`REWRITE`, `SPACE`, `POSTINGS`, `RESTAGED`) at `at`."""
    return mark_row(0, 0, {"org": "", "namespace": ""}, pass_, at, UUID(int=0))


async def org_stored(c: ch.ContentShardClient) -> dict[int, int]:
    """Each org with an active namespace on the shard, with the bytes they store there."""
    rows = await c.query_all(
        _ORG_STORED, {"stored": STORED_BYTES, "stored_marker": marker(STORED_BYTES)}
    )
    return {int(r["org_id"]): int(r["stored_bytes"]) for r in rows}


async def space_shares(c: ch.ContentShardClient) -> list[Share]:
    rows = await c.query_all(_SPACE_SHARES, settings={"apply_deleted_mask": 0})
    return [Share(str(r["partition_id"]), int(r["masked"]), int(r["total"])) for r in rows]


async def apply_partition_mask(c: ch.ContentShardClient, partition_id: str) -> None:
    """Rewrite `segments`' masked parts of the partition `partition_id` without their masked
    rows, waited for. A partition id of `ns_id % 64` is digits: a statement cannot bind
    one."""
    if not partition_id.isdigit():
        raise ValueError(f"{partition_id!r} is no partition of {SPACE_TABLE}")
    await c.execute(
        f"/* content:space */ ALTER TABLE {SPACE_TABLE} APPLY DELETED MASK "
        f"IN PARTITION ID '{partition_id}'",
        settings=_WAITED,
    )
