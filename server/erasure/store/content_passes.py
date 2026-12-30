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
still make live: a restore inserts its marker before the version's rows (`_RESTORED`), and
a later run stages the version of a marker whose restore can no longer land.
"""

from __future__ import annotations

import secrets
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from server.core import ch, governance_journal
from server.erasure.domain.scopes import ERASED, PERSON_COLUMNS
from server.erasure.store.census import CONTENT_MASKS, CONTENT_SHARD_SUBSTRATES
from server.knowledge.domain.content_batch import RESTORES_RUN, RESTORING
from server.knowledge.domain.org_lists import SummedVersion

# The `pass_marks` passes: the masking pass's watermark, a slice's training mark (written by
# its training), and the compaction pass's two watermarks: erased versions past `compaction`
# get their slice's centres recomputed, and erased heads past `evidence` leave once their
# evidence window ends.
MASKING: Final = "masking"
TRAINING: Final = "training"
COMPACTION: Final = "compaction"
EVIDENCE: Final = "evidence"
# The `pass_sets` kinds besides the head states: a head row below its version's newest, and
# a dropped namespace whose every row goes.
HEAD: Final = "head"
DROPPING: Final = "dropping"
# The one ended state a head change takes back: `knowledge.restore` makes a deleted version
# live again and writes its code rows, chunk terms and postings again.
DELETED: Final = "deleted"

# The tables a masking delete reads by kind, by name on the shard, and the states each
# takes.
MASKED: Final = {t.removeprefix("content."): s for t, s in CONTENT_MASKS.items()}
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
# The run's deleted versions a restore made live again or can still make live when a
# delete reads them, whose rows the delete leaves: those whose newest head is `live`, and
# those a restore's marker names at their newest head, inserted after `marker_cutoff`. A
# restore inserts its marker before the version's rows and its head after them, so a delete
# that could take those rows, which reads its subquery after the rows it may take were
# inserted, finds one or the other. An older marker's restore has landed or never will.
# Markers stay until their namespace's drop, so the marker read takes only the run's
# namespaces, by the key's leading columns.
_RESTORED = f"""(org_id, ns_id, doc_key, content_version) NOT IN (
    SELECT org_id, ns_id, doc_key, content_version FROM heads
    WHERE (org_id, ns_id, doc_key, content_version) IN (
        SELECT org_id, ns_id, doc_key, content_version FROM pass_sets
        WHERE run = {{run:UInt64}} AND kind = '{DELETED}')
    GROUP BY org_id, ns_id, doc_key, content_version
    HAVING toString(argMax(state, head_version)) = 'live'
        OR (org_id, ns_id, doc_key, content_version, max(head_version)) IN (
            SELECT org_id, ns_id, doc_key, content_version, head_version FROM pass_sets
            WHERE run = {RESTORES_RUN} AND kind = '{RESTORING}'
              AND (org_id, ns_id) IN (
                  SELECT org_id, ns_id FROM pass_sets
                  WHERE run = {{run:UInt64}} AND kind = '{DELETED}')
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


def _key(table: str) -> tuple[str, str]:
    """A version-keyed delete's key on `table` and what it reads of the run's rows: the
    key's leading columns, so the delete reads only the granules of the keys it names, but
    on a table of `_VERSION_INDEXED`."""
    if table == "heads":
        cols = "org_id, ns_id, doc_key, content_version, head_version"
        return f"({cols})", cols
    if table in ("segments", "vectors", "chunk_terms"):
        cols = "content_version, org_id, ns_id, doc_key"
        return f"({cols})", cols
    if table == "postings":
        # A posting names its document by the first 8 bytes of the key, big-endian.
        key8 = "reinterpretAsUInt64(reverse(substring(doc_key, 1, 8)))"
        return (
            "(org_id, ns_id, doc_key8, content_version)",
            f"org_id, ns_id, {key8}, content_version",
        )
    cols = "org_id, ns_id, doc_key, content_version"
    return f"({cols})", cols


def mask_sql(table: str, states: Collection[str], dropping: bool) -> str:
    """The run's one delete on `table`: the rows of the staged versions of `states`, but
    those of a deleted version a restore made live again or can still make live, and with
    `dropping` every row of the run's dropped namespaces."""
    return f"/* content:masking */ DELETE FROM {table} WHERE {named_sql(table, states, dropping)}"


def named_sql(table: str, states: Collection[str], dropping: bool) -> str:
    """Where a row of `table` is one the run's delete on it names (`mask_sql`)."""
    terms = []
    if states:
        key, read = _key(table)
        staged = "run = {run:UInt64} AND kind IN {states:Array(String)}"
        if DELETED in states:
            staged += f" AND {_RESTORED}"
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
    params = {"run": run, "states": sorted(states), "marker_cutoff": utc(cutoff)}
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
