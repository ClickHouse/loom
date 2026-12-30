"""The reads behind `curator.status`: a namespace's proposal queue in counts, its facts
with a harm report, the keys its failed graded runs relied on, the rows at the
identities its open problem reports name, its facts under a tag,
its pinned facts, the facts served on several days and the `used` labels of its pins.
Every statement of a section names one (org, namespace) and returns no value and no
content hash. One reads the value column, of the pinned rows alone, and returns the
length of the text the startup context prints for each. Two more locate the
namespace-wide facts that cite a document or are a definition taken from one, and read
from the stored citations of the first kind the documents they name, each with the
document hash it cited. The handler reads the hash a
finding cites with `finding_evidence.revisions_for`. Two statements are the scheduled
pass's: the namespaces whose mode lets it read them, and one namespace's mode. The last
two are the model step's: the pending proposals a model may be asked about, with the
stored hash of each and no value, and the text of the few it asks about, cut in the
statement. One more is a request's: the pending proposals among the ids it names, with
the mark and the scope that pass one over. One is the count of overridden opinions':
the decisions people made on the proposals it names, each with the content hash the
audit log recorded for it and the labels of its audit row, which the handler compares
and never serves. The statements that read audit rows count, or let the handler count,
only the rows the request is served (`audit_label.served_labels`)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date, timedelta
from itertools import groupby
from typing import Any

from server.core import audit_label, label_scope, org_registry, pg, pg_registry
from server.core.ch import decision_reads, op_named
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.datetimes import naive_utc_now
from server.core.diagnostics import private_work
from server.core.hashing import hash_text
from server.core.naming import key_names, target_of
from server.core.principals import HUMAN_PREFIX
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.citation_pointer import MAX_STORED_BYTES
from server.memory.domain.curator import MODE_OFF

# not a setting: bounds one read; a section whose read reaches it answers `too_large`
SCAN_CAP = 2000

# `age` counts the days that have passed whole; `dateDiff` counts the midnights between.
_PENDING_SQL = """
    SELECT count() AS pending,
           if(count() = 0, 0, age('day', min(created_at), now())) AS oldest_days
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/
      AND tombstoned_at IS NULL AND status = 'proposed'
"""

# A fact keeps its `created_at` through every version, so a version written as a proposal
# with a `created_at` inside the window is a proposal filed inside it, whatever its row
# says now. The history holds every version, each read under the request's label
# condition; the distinct count folds them.
_FILED_SQL = """
    SELECT uniqExact(memory_id) AS filed
    FROM loom.memory_versions
    WHERE org = {org:String} AND /*label*/
      AND status = 'proposed'
      AND created_at >= now() - INTERVAL 7 DAY
"""

# The audit log's sort key is (org, namespace, event_type, ts): the three decision events
# of the window are three key ranges. One audit row is one decision on a proposal,
# whoever made it and whatever identity the proposal was filed under, and it stands
# unless it is a rejection whose next decision row on the same proposal is a reopen
# (the rejection's Undo): that proposal waits again, and the rejection counts as none.
# The decisions are counted by the labels their rows carry (`audit_label.LABELS_SQL`),
# so each label is judged once. The statement reads one group more than
# `DECISION_LABELS_BOUND`, which tells whether the bound was passed.
_DECISIONS_SQL = (
    """
    SELECT labels,
           countIf(event_type = 'memory.proposal_accept'
                   AND ts >= now64(3) - INTERVAL 7 DAY) AS accepted_7d,
           countIf(event_type = 'memory.proposal_reject' AND NOT undone
                   AND ts >= now64(3) - INTERVAL 7 DAY) AS rejected_7d,
           countIf(event_type = 'memory.proposal_accept') AS accepted_30d,
           countIf(event_type = 'memory.proposal_reject' AND NOT undone) AS rejected_30d
    FROM (
        SELECT event_type, ts, """
    + audit_label.LABELS_SQL
    + """ AS labels,
               leadInFrame(event_type) OVER (
                   PARTITION BY JSONExtractString(subject, 'memory_id') ORDER BY ts
                   ROWS BETWEEN CURRENT ROW AND 1 FOLLOWING
               ) = 'memory.proposal_reopen' AS undone
        FROM loom.audit_log
        WHERE org = {org:String} AND namespace = {ns:String}
          AND event_type IN ('memory.proposal_accept', 'memory.proposal_reject',
                             'memory.proposal_reopen')
          AND ts >= now64(3) - INTERVAL 30 DAY
    )
    GROUP BY labels
    LIMIT {lim:UInt32}
"""
)
# The labels one count of the decisions judges. With more, no decision is counted: a
# count over the labels a cut kept would leave out the decisions under the rest, a
# label the caller is served among them, and read low. Whether the bound is passed is
# the number of labels the namespace's decisions carry, served or not, the same for
# every caller: it names no label and moves with no label scope.
# not a setting: bounds one read of the audit log; the docs state it
DECISION_LABELS_BOUND = 1000

# The decisions of the same three key ranges on the proposals named, no earlier than the
# window of `_DECISIONS_SQL` and than `since_ms`: the acceptances and rejections a person
# made, and every reopen, which undoes the rejection before it whoever sent it. The
# subject is the audit row's JSON: the id, the content hash of the decided proposal and
# the labels of the row are read from it, and nothing else of it.
_DECISIONS_BY_PEOPLE_SQL = (
    """
    SELECT event_type,
           toUnixTimestamp64Milli(ts) AS decided_ms,
           JSONExtractString(subject, 'memory_id') AS id,
           JSONExtractString(subject, 'content_sha256') AS content_sha256,
           """
    + audit_label.LABELS_SQL
    + """ AS labels
    FROM loom.audit_log
    WHERE org = {org:String} AND namespace = {ns:String}
      AND event_type IN ('memory.proposal_accept', 'memory.proposal_reject',
                         'memory.proposal_reopen')
      AND ts >= greatest(now64(3) - INTERVAL 30 DAY, fromUnixTimestamp64Milli({since_ms:Int64}))
      AND (event_type = 'memory.proposal_reopen' OR startsWith(actor, {person:String}))
      AND JSONExtractString(subject, 'memory_id') IN {ids:Array(String)}
    LIMIT {lim:UInt32}
"""
)


def _read_rows(bound: str) -> str:
    """`(namespace, memory_id)` of the live rows that the request's label condition admits
    (`/*label*/`) among those `bound`, a condition over `loom.memory`, names. The ledger
    names a credit by the namespace and memory id it was recorded under and holds no label
    column, so a credit counts for the row stored under that name alone: one under labels
    the request does not hold, such as a person's kept version, which keeps the shared
    version's id under the shadow, adds nothing to a row the request reads."""
    return (
        "(SELECT namespace, memory_id FROM loom.memory FINAL"
        " WHERE org = {org:String} AND /*label*/ AND tombstoned_at IS NULL"
        f" AND {bound})"
    )


# Each statement that reads `loom.memory` FINAL by memory id (`_read_rows`, the usage
# label probe) sends these, as the store's other FINAL reads by a skip index do: with
# exact mode FINAL keeps every granule that holds a newer version of a kept key. The
# memory_id bloom filter passes a granule for a set of n ids with a chance of about
# 1 - 0.99^n, so a set of a few hundred ids reads the names' whole range once.
_BY_ID_FINAL = "SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1"


def _totals_with(column: str) -> str:
    """The (namespace, memory_id) of the namespace's totals, under both names, whose
    `column` is not 0: bound by the pair, a read of `loom.memory` takes only the names that
    hold such a total, and the shadow's alone where only its rows have one."""
    return (
        "(SELECT namespace, memory_id FROM loom.memory_usage_totals"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        f" AND {column} != 0)"
    )


# `AS id`, not `AS memory_id`: a same-name alias shadows the column the GROUP BY reads.
# Every recall, use and evidence event writes a total with no harm, which cannot change
# the sum: only the totals that hold a report or a retraction are grouped, and only those
# of a live row the request reads (`_read_rows`, bound through the memory_id skip index by
# the reported names and ids), so a row it does not read is neither listed nor counted
# toward the cap.
_HARMED_SQL = (
    """
    SELECT toString(memory_id) AS id, sum(harm_count) AS harm
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace IN {nss:Array(String)}
      AND harm_count != 0
      AND (namespace, memory_id) IN """
    + _read_rows("(namespace, memory_id) IN " + _totals_with("harm_count"))
    + """
    GROUP BY memory_id
    HAVING harm > 0
    ORDER BY harm DESC, memory_id
    LIMIT {lim:UInt32}
"""
    + _BY_ID_FINAL
)

# A run counts once for each key it relied on, as `memory.proposals` counts graded runs.
# The empty key is dropped where the keys are unrolled, so the WHERE names no alias.
_FAILED_KEYS_SQL = """
    SELECT key AS memory_key, count() AS fails
    FROM loom.agent_runs FINAL
    ARRAY JOIN arrayFilter(k -> k != '', arrayDistinct(memories_used)) AS key
    WHERE org = {org:String} AND namespace = {ns:String}
      AND grade = 'fail'
    GROUP BY key
    ORDER BY fails DESC, key
    LIMIT {lim:UInt32}
"""

# `AS id`, not `AS memory_id`: a same-name alias shadows the column in every clause.
_ROW = "toString(memory_id) AS id, memory_key"
# The live rows the request's label scope admits, after FINAL (`label_scope.fill`). A
# read by exact (memory_id, version) without FINAL names the namespace alone (`/*key*/`):
# the versions passed the whole condition when a read of `_LIVE` listed them.
_LIVE = (
    "FROM loom.memory FINAL "
    "WHERE org = {org:String} AND /*label*/ "
    "AND tombstoned_at IS NULL AND status IN {statuses:Array(String)}"
)

# The length of a value as the startup context prints it (`context_pack._value_text`): a value
# stored as a JSON string is printed decoded, any other as stored, and the budget counts
# characters. The stored length counts bytes, and JSON writes a character outside ASCII as
# six of them. The rows are named by id and version and read without FINAL, so the value
# column is read for the granules that hold them and not for the namespace; a version
# two parts hold is one row.
_SHOWN_CHARS_SQL = """
    SELECT namespace, toString(memory_id) AS id, version,
           lengthUTF8(if(JSONType(value) = 'String', JSONExtractString(value), value)) AS chars
    FROM loom.memory
    WHERE org = {org:String} AND /*key*/
      AND (namespace, memory_id, version) IN {versions:Array(Tuple(String, UUID, UInt64))}
    LIMIT 1 BY namespace, memory_id, version
    LIMIT {lim:UInt32}
"""

# The served facts of the namespace-wide scope that can go stale with a document: those
# graded `cited`, and the definitions whose source is the address of a document row of
# the namespace. A definition whose source is a gap id or a query group is no part of
# the scan. The document rows are looked up by the sources the namespace's definitions
# name, a set of keys of the documents' sort key, so the read grows with the
# namespace's facts and not with its documents; any version of a definition names a
# key, which only widens the lookup. No value and no `evidence` is read under FINAL.
_CITING_ROWS_SQL = (
    "SELECT toString(memory_id) AS id, version, grounding, memory_type, source_resource_id "
    f"{_LIVE} AND user_id = '-' AND session_id = '-' "
    "AND (grounding = 'cited' OR (memory_type = 'definition' AND source_resource_id != '' "
    "AND source_resource_id IN (SELECT source_uri FROM loom.documents "
    "WHERE org = {org:String} AND /*key*/ "
    "AND source_uri IN (SELECT source_resource_id FROM loom.memory "
    "WHERE org = {org:String} AND /*key*/ "
    "AND memory_type = 'definition' AND source_resource_id != '')))) "
    "ORDER BY version DESC, memory_id LIMIT {lim:UInt32}"
)

# The references a `cited` row stores that a document head can be compared with: of kind
# `document`, holding the document row's hash, to a document of the row's own namespace
# (a reference that names no namespace names the row's). Each as its key and that hash,
# in stored order; no other field of a reference leaves the statement. The column is
# read as untrusted text: a value over the bound a writer keeps (`MAX_STORED_BYTES`) or
# of another shape gives no reference. The rows are named by id and version and read
# without FINAL, as `_SHOWN_CHARS_SQL` reads its rows.
_CITED_EVIDENCE_SQL = """
    WITH arrayFilter(
             r -> r.kind = 'document' AND r.doc_sha256 != ''
                  AND r.namespace IN ('', {ns:String}),
             JSONExtract(
                 if(length(evidence) <= {max_bytes:UInt32}, evidence, ''),
                 'citations',
                 'Array(Tuple(kind String, namespace String, key String, doc_sha256 String))'
             )
         ) AS judged
    SELECT toString(memory_id) AS id,
           arrayMap(r -> r.key, judged) AS keys,
           arrayMap(r -> r.doc_sha256, judged) AS hashes
    FROM loom.memory
    WHERE org = {org:String} AND /*key*/
      AND (memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))}
    LIMIT 1 BY memory_id, version
    LIMIT {lim:UInt32}
"""

# The table holds one row for a memory, an agent label and a day. A caller chooses its
# agent label, so the days are counted over the memory alone. The sort key bounds the
# read to the namespace, and the month partitions to the window. The table holds no label
# column, so an id counts only for a live row of the namespace the request reads
# (`_read_rows`), looked up for the ids served on enough days alone, and only for one that
# is a candidate: not pinned, with a status of `statuses`.
_SERVED_ENOUGH = """(
        SELECT memory_id FROM loom.memory_served_daily
        WHERE org = {org:String} AND namespace = {ns:String} AND day > {since:Date}
        GROUP BY memory_id
        HAVING uniqExact(day) >= {min_days:UInt32})"""
_SERVED_DAYS_SQL = (
    """
    SELECT toString(memory_id) AS id, uniqExact(day) AS days
    FROM loom.memory_served_daily
    WHERE org = {org:String} AND namespace = {ns:String}
      AND day > {since:Date}
      AND (namespace, memory_id) IN """
    + _read_rows(
        "namespace = {ns:String} AND pinned = 0 AND status IN {statuses:Array(String)}"
        " AND memory_id IN " + _SERVED_ENOUGH
    )
    + """
    GROUP BY memory_id
    HAVING days >= {min_days:UInt32}
    ORDER BY days DESC, memory_id
    LIMIT {lim:UInt32}
"""
    + _BY_ID_FINAL
)

# The days of the rows named by (namespace, memory id), each under the name it is stored
# in, which a served day is recorded under, and counted for each pair apart: one id can be
# live under both names (a person's kept version beside the shared one), and the other
# copy's days are not this row's. A range of the sort key (org, namespace, memory_id,
# agent, day) for each pair, with the cutoff `_SERVED_DAYS_SQL` binds. The pairs are rows a
# read under the request's label condition returned (`unpinned_ids`), so the table, which
# holds no label column, is read by them alone.
_SERVED_DAYS_OF_SQL = """
    SELECT namespace, toString(memory_id) AS id, uniqExact(day) AS days
    FROM loom.memory_served_daily
    WHERE org = {org:String} AND (namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))}
      AND day > {since:Date}
    GROUP BY namespace, memory_id
    LIMIT {lim:UInt32}
"""

# The days of each memory id over the pairs that name it, for pairs no read under the label
# condition returned, such as the lines of an instruction file: a pair counts only when the
# request's label condition admits the row's newest version under that name, a deleted one
# included, so a removed line keeps the days its row was served, and a row the caller's
# labels hide counts none, as a row never written.
_SERVED_DAYS_READABLE_SQL = (
    """
    SELECT toString(memory_id) AS id, uniqExact(day) AS days
    FROM loom.memory_served_daily
    WHERE org = {org:String} AND (namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))}
      AND day > {since:Date}
      AND (namespace, memory_id) IN (
          SELECT namespace, memory_id FROM loom.memory FINAL
          WHERE org = {org:String} AND /*label*/
            AND (namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))})
    GROUP BY memory_id
    LIMIT {lim:UInt32}
"""
    + _BY_ID_FINAL
)

# Whether a live row the request reads has a `used` label under the name it is stored in,
# as `_HARMED_SQL` counts a report. The totals hold one row a memory, so the rows read are
# bounded by the labelled names and ids through the memory_id skip index; with no label,
# no row of `loom.memory` is read.
_USAGE_LABELLED_SQL = (
    """
    SELECT 1 AS labelled
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/ AND tombstoned_at IS NULL
      AND (namespace, memory_id) IN """
    + _totals_with("used_count")
    + """
    LIMIT 1
"""
    + _BY_ID_FINAL
)

# The `used` labels of the pins the request read (`pinned_rows`), each under the name the
# pin is stored in: a labelled memory's are recorded under the namespace's derived shadow.
# A range of the sort key (org, namespace, memory_id, ts) for each pair; the time bound
# keeps the read from the whole history of a pin, inside what a usage retention keeps (at
# least 31 days). A retracted label subtracts its count.
_USED_SQL = """
    SELECT namespace, toString(memory_id) AS id, sum(event_count) AS used
    FROM loom.memory_usage_events
    WHERE org = {org:String} AND (namespace, memory_id) IN {pins:Array(Tuple(String, UUID))}
      AND ts >= now() - toIntervalDay({days:UInt32})
      AND event_type = 'used'
    GROUP BY namespace, memory_id
    HAVING used > 0
    LIMIT {lim:UInt32}
"""


async def proposal_queue(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The namespace's pending proposals: how many (`pending`) and the whole days the
    oldest has waited (`oldest_days`, 0 when none)."""
    params: dict[str, Any] = {"org": org}
    sql = await label_scope.filled(
        _PENDING_SQL, params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    row = await (ch or _default_client()).query_one(sql, params=params)
    return {k: int((row or {}).get(k) or 0) for k in ("pending", "oldest_days")}


async def proposals_filed(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """Facts first written as a proposal in the last 7 days, decided since or not."""
    params: dict[str, Any] = {"org": org}
    sql = await label_scope.filled(_FILED_SQL, params, org=org, targets=[namespace])
    row = await (ch or _default_client()).query_one(sql, params=params)
    return int((row or {}).get("filed") or 0)


async def proposal_decisions(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, int] | None:
    """The proposal decisions the audit log holds for the namespace that stand: those
    accepted and those rejected in the last 7 days (`accepted_7d`, `rejected_7d`) and in
    the last 30 (`accepted_30d`, `rejected_30d`). A rejection a reopen undid is in none.
    A decision counts only when the request is served its audit row, as `audit.list`
    serves it (`audit_label.served_labels`): one on a proposal stored with a label counts
    for a reader whose label scope admits the label. None when the decisions carry more
    than `DECISION_LABELS_BOUND` labels: they are not counted, and no label is judged."""
    groups = await (ch or _default_client()).query_all(
        _DECISIONS_SQL, params={"org": org, "ns": namespace, "lim": DECISION_LABELS_BOUND + 1}
    )
    if len(groups) > DECISION_LABELS_BOUND:
        return None
    shown = await audit_label.served_labels(org, (str(g["labels"]) for g in groups))
    counted = [g for g in groups if str(g["labels"]) in shown]
    return {
        k: sum(int(g[k] or 0) for g in counted)
        for k in ("accepted_7d", "rejected_7d", "accepted_30d", "rejected_30d")
    }


async def decisions_by_people(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    since_s: int,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The decisions of the last 30 days, none before `since_s` (epoch seconds), that a
    person made on the proposals `ids`, and the reopens of those days on them, whoever
    sent them: each with its `event_type`, the millisecond it was made (`decided_ms`),
    the proposal's `id`, the `content_sha256` the decision recorded and the `labels` its
    audit row carries (`audit_label.LABELS_SQL`), which the caller judges once it knows
    the read was not cut. An acceptance or a rejection whose actor does not begin with
    the person prefix is not read.
    The ids are bound a slice at a time, and the read stops once it holds more than
    `limit` rows: an answer of more than `limit` was cut."""
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for part in chunks(sorted(set(ids))):
        rows += await client.query_all(
            _DECISIONS_BY_PEOPLE_SQL,
            params={
                "org": org,
                "ns": namespace,
                "since_ms": int(since_s) * 1000,
                "person": HUMAN_PREFIX,
                "ids": part,
                "lim": int(limit) + 1 - len(rows),
            },
        )
        if len(rows) > limit:
            break
    return [
        {
            "event_type": str(r["event_type"]),
            "decided_ms": int(r["decided_ms"]),
            "id": str(r["id"]),
            "content_sha256": str(r["content_sha256"]),
            "labels": str(r["labels"]),
        }
        for r in rows
    ]


async def harmed(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory ids with a harm report left after
    retractions, most reports first, of the live rows the request reads: each with its `id`
    and `harm` count."""
    params: dict[str, Any] = {"org": org, "nss": key_names(namespace), "lim": int(limit)}
    sql = await label_scope.filled(
        _HARMED_SQL, params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    return await (ch or _default_client()).query_all(sql, params=params)


async def failed_keys(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` of the keys the namespace's runs graded `fail` relied on, the key of
    the most runs first: each with its `memory_key` and `fails`, the number of those runs."""
    return await (ch or _default_client()).query_all(
        _FAILED_KEYS_SQL, params={"org": org, "ns": namespace, "lim": int(limit)}
    )


async def rows_by_key(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's live rows under `keys` whose status is one of `statuses`, every
    identity holding one: each with its `id` and `memory_key`. A key is held once by each
    agent, user and session that wrote it, so the read stops at `limit` rows for each
    slice of `keys` it sends. The rows are those the request reads as `pinned_rows` reads
    them: its own rows of a set it reads on those alone, and no requested version."""
    if not keys:
        return []
    params: dict[str, Any] = {
        "org": org,
        "statuses": list(statuses),
        "keys": sorted(set(keys)),
        "lim": int(limit),
    }
    sql = await label_scope.filled(
        f"SELECT {_ROW} {_LIVE} AND memory_key IN {{keys:Array(String)}} LIMIT {{lim:UInt32}}",
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    return await query_all_sliced(ch or _default_client(), sql, params, "keys")


async def rows_by_identity(
    org: str,
    namespace: str,
    identities: Sequence[tuple[str, str, str, str]],
    *,
    statuses: Sequence[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's live rows at `identities`, each an exact `(agent, user_id,
    session_id, memory_key)`, whose status is one of `statuses`: each with its `id` and
    the four columns that name it. An identity with no such row is absent, and another
    holder of its key is never returned. The identities are bound a slice at a time."""
    named = sorted(set(identities))
    if not named:
        return []
    params: dict[str, Any] = {
        "org": org,
        "statuses": list(statuses),
        "identities": named,
        "lim": len(named),
    }
    sql = await label_scope.filled(
        f"SELECT {_ROW}, agent, user_id, session_id {_LIVE} "
        "AND (agent, user_id, session_id, memory_key) "
        "IN {identities:Array(Tuple(String, String, String, String))} LIMIT {lim:UInt32}",
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    return await query_all_sliced(ch or _default_client(), sql, params, "identities")


async def rows_tagged(
    org: str,
    namespace: str,
    tag: str,
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's live rows carrying `tag` whose status is one of
    `statuses`, the last written first: each with its `id` and `memory_key`."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "tag": tag, "lim": int(limit)}
    sql = await label_scope.filled(
        f"SELECT {_ROW} {_LIVE} AND has(tags, {{tag:String}}) "
        "ORDER BY version DESC, memory_key LIMIT {lim:UInt32}",
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    return await (ch or _default_client()).query_all(sql, params=params)


async def pinned_rows(
    org: str,
    namespace: str,
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's live pinned rows whose status is one of
    `statuses`, in key order: each with its `id`, the `version` that is live and the
    `namespace` it is stored in, the derived shadow for a labelled row. The condition is
    rendered for `loom.memory`, so a pin of a set the request reads on its own rows alone
    is one when the request wrote it, and no version an open publication request lets in
    is one: the report counts the rows any reader of them reads. Their `used` labels are
    read by these names (`used_since`)."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "lim": int(limit)}
    sql = await label_scope.filled(
        f"SELECT toString(memory_id) AS id, version, namespace {_LIVE} AND pinned = 1 "
        "ORDER BY memory_key, memory_id LIMIT {lim:UInt32}",
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    return await (ch or _default_client()).query_all(sql, params=params)


async def shown_chars(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, int], int]:
    """The characters of each row's value as the startup context prints it, by
    (namespace, id, version). `rows` name a version each (`namespace`, `id`, `version`), as
    `pinned_rows` lists them, under the names that read takes: a person's kept version
    keeps the shared row's id, so the two are told apart by name. A version the table no
    longer holds has no entry."""
    versions = sorted({(str(r["namespace"]), str(r["id"]), int(r["version"])) for r in rows})
    if not versions:
        return {}
    params: dict[str, Any] = {"org": org, "versions": versions, "lim": len(versions)}
    sql = await label_scope.filled(
        _SHOWN_CHARS_SQL,
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    found = await query_all_sliced(ch or _default_client(), sql, params, "versions")
    return {(str(r["namespace"]), str(r["id"]), int(r["version"])): int(r["chars"]) for r in found}


async def citing_rows(
    org: str,
    namespace: str,
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace-wide live rows, with a status of `statuses`, that
    are graded `cited` or are a definition whose source is the address of a document
    row of the namespace, the last written first:
    each with its `id`, live `version`, `grounding`, `memory_type` and
    `source_resource_id`."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "lim": int(limit)}
    sql = await label_scope.filled(
        _CITING_ROWS_SQL, params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    return await (ch or _default_client()).query_all(sql, params=params)


async def cited_evidence(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """The documents of the namespace each row cites with a document hash, by id: each
    as (key, hash), in stored order. `rows` name a version each (`id`, `version`), as
    `citing_rows` lists them; a version the table no longer holds has no entry, and a
    stored value longer than `MAX_STORED_BYTES` holds no citation."""
    pairs = sorted({(str(r["id"]), int(r["version"])) for r in rows})
    if not pairs:
        return {}
    # `ns` is the namespace a reference names, compared in the stored JSON.
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "pairs": pairs,
        "max_bytes": MAX_STORED_BYTES,
        "lim": len(pairs),
    }
    sql = await label_scope.filled(
        _CITED_EVIDENCE_SQL,
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    found = await query_all_sliced(ch or _default_client(), sql, params, "pairs")
    return {
        str(r["id"]): list(zip(map(str, r["keys"]), map(str, r["hashes"]), strict=True))
        for r in found
    }


async def unpinned_ids(
    org: str,
    namespace: str,
    rows: Sequence[tuple[str, str]],
    *,
    statuses: Sequence[str],
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """Those of `rows`, each a (name, memory id) of `namespace` or its derived shadow,
    that are live rows the request reads, not pinned, with a status of `statuses`, as
    `served_days` keeps its candidates: the request's own rows of a set it reads on those
    alone included, and no version an open publication request lets in. Each pair is
    judged apart, so an id live under both names is one candidate for each pair that
    names it. A row's served days are read under its name (`served_days_of`)."""
    if not rows:
        return set()
    pairs = sorted(set(rows))
    params: dict[str, Any] = {
        "org": org,
        "statuses": list(statuses),
        "pairs": pairs,
        "lim": len(pairs),
    }
    sql = await label_scope.filled(
        f"SELECT namespace, toString(memory_id) AS id {_LIVE} AND pinned = 0 "
        "AND (namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))} LIMIT {lim:UInt32}",
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    found = await query_all_sliced(ch or _default_client(), sql, params, "pairs")
    return {(str(r["namespace"]), str(r["id"])) for r in found}


async def served_days(
    org: str,
    namespace: str,
    *,
    window_days: int,
    min_days: int,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory ids served on at least `min_days` of the
    last `window_days` days, today among them, the id of the most days first: each with
    its `id` and `days`. Only the ids of live rows the request reads that are not pinned
    and have a status of `statuses`: any other row is neither listed nor counted toward
    the caller's bound."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "since": _served_since(window_days),
        "min_days": int(min_days),
        "statuses": list(statuses),
        "lim": int(limit),
    }
    sql = await label_scope.filled(
        _SERVED_DAYS_SQL, params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    return await (ch or _default_client()).query_all(sql, params=params)


def _served_since(window_days: int) -> date:
    """The date before the first of the last `window_days` days, today among them.
    `day` is the UTC date a served row is written with; the cutoff is bound in it too."""
    return naive_utc_now().date() - timedelta(days=window_days)


async def served_days_of(
    org: str,
    rows: Sequence[tuple[str, str]],
    *,
    window_days: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], int]:
    """The days of the last `window_days`, today among them, each of `rows`, the
    (namespace, memory id) of a row the request read (`unpinned_ids`), was served on under
    that name, by pair: a pair served on none has no entry, and an id named under both
    names counts each name's days apart."""
    if not rows:
        return {}
    pairs = sorted(set(rows))
    found = await query_all_sliced(
        ch or _default_client(),
        _SERVED_DAYS_OF_SQL,
        {"org": org, "pairs": pairs, "since": _served_since(window_days), "lim": len(pairs)},
        "pairs",
    )
    return {(str(r["namespace"]), str(r["id"])): int(r["days"]) for r in found}


async def served_days_readable(
    org: str,
    rows: Sequence[tuple[str, str]],
    *,
    window_days: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The days of the last `window_days`, today among them, of `rows` no read under the
    request's label condition returned, each the (namespace, memory id) of a row under a
    name it was stored in, by id: an id's days are those of every pair that names it the
    condition admits. A row whose newest version under that name, a deleted one included,
    the condition leaves out counts none. The condition is that of each name's target,
    the namespace a derived shadow is of (`naming.target_of`)."""
    if not rows:
        return {}
    pairs = sorted(set(rows), key=lambda pair: (pair[1], pair[0]))
    params: dict[str, Any] = {
        "org": org,
        "pairs": pairs,
        "since": _served_since(window_days),
        "lim": len(pairs),
    }
    sql = await label_scope.filled(
        _SERVED_DAYS_READABLE_SQL,
        params,
        org=org,
        targets=sorted({target_of(name) for name, _ in pairs}),
        table="loom.memory",
        requested=False,
    )
    # Every pair of one id is bound in one slice, so the id's days are one row: a day
    # served under both names counts once, and no name's days are lost to another
    # slice's row of the id.
    of_id = [list(same) for _, same in groupby(pairs, key=lambda pair: pair[1])]
    found: list[dict[str, Any]] = []
    for part in chunks_multi(of_id, widths=lambda same: (sum(map(rendered_width, same)),)):
        bound = params | {"pairs": [pair for same in part for pair in same]}
        found += await (ch or _default_client()).query_all(sql, bound)
    return {str(r["id"]): int(r["days"]) for r in found}


async def usage_labelled(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether any live memory of the namespace the request reads has a `used` label: false
    where no caller labels what it used."""
    params: dict[str, Any] = {"org": org, "nss": key_names(namespace)}
    sql = await label_scope.filled(
        _USAGE_LABELLED_SQL,
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    row = await (ch or _default_client()).query_one(sql, params=params)
    return row is not None


async def used_since(
    org: str,
    pins: Sequence[tuple[str, str]],
    *,
    days: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], int]:
    """The `used` labels of each of `pins`, the (namespace, memory id) of a pinned row the
    request read (`pinned_rows`), in the last `days` days, retractions subtracted, by that
    pair: a label counts for the pin stored under the name it was recorded under, and a
    pin with none left has no entry."""
    if not pins:
        return {}
    pairs = sorted(set(pins))
    params: dict[str, Any] = {"org": org, "pins": pairs, "days": int(days), "lim": len(pairs)}
    rows = await query_all_sliced(ch or _default_client(), _USED_SQL, params, "pins")
    return {(str(r["namespace"]), str(r["id"])): int(r["used"]) for r in rows}


# ---- the scheduled pass ---------------------------------------------------------------

# A namespace a scheduled pass may read: active, of kind `memory`, with a mode that is
# set and not `off`. Both the ClickHouse statements and the Postgres head reads use it, so
# it stays valid in both dialects.
_OPTED_IN = "active AND kind = 'memory' AND curator_mode NOT IN ('', 'off')"

_PASS_MODE_SQL = f"""
    SELECT toString(curator_mode) AS mode
    FROM loom.namespaces FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_OPTED_IN}
    LIMIT 1
"""


async def opted_in(
    *,
    limit: int,
    refused: Collection[str],
    findings_only: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """Up to `limit` of the namespaces a scheduled pass may read, in every org, by org
    and name: each with its `org`, its `namespace` and the `mode` its registry row
    holds. It is the worker's selection, the one statement here that names no org. The
    `refused` orgs' namespaces wait and take no slot, nor under Postgres a deleted org's."""
    eligible = _OPTED_IN + (" AND curator_mode = 'findings'" if findings_only else "")
    if pg.enabled():
        rows = await pg_registry.select(
            ("org", "namespace", "curator_mode"),
            f"{eligible} AND {org_registry.pg_refused_sql('namespaces.org', 1)}",
            sorted(refused),
            order=("org", "namespace"),
            limit=limit,
        )
        return [
            {"org": str(r["org"]), "namespace": str(r["namespace"]), "mode": str(r["curator_mode"])}
            for r in rows
        ]
    params: dict[str, Any] = {"lim": limit}
    left_out = org_registry.ch_refused_sql("org", refused, params)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT org, namespace, toString(curator_mode) AS mode
        FROM loom.namespaces FINAL
        WHERE {eligible}{left_out}
        ORDER BY org, namespace
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [{k: str(r[k]) for k in ("org", "namespace", "mode")} for r in rows]


async def pass_mode(org: str, namespace: str, *, ch: _CHClient | None = None) -> str:
    """The mode a scheduled pass may read (org, namespace) under: the word its registry
    row holds, or `off` for a namespace that set none, is not active or is not of kind
    `memory`."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("curator_mode",), f"org = $1 AND namespace = $2 AND {_OPTED_IN}", org, namespace
        )
        return str(rows[0]["curator_mode"]) if rows else MODE_OFF
    row = await (ch or _default_client()).query_one(
        _PASS_MODE_SQL, params={"org": org, "ns": namespace}
    )
    return str(row["mode"]) if row else MODE_OFF


# ---- the model step of an `assist` pass -----------------------------------------------

# What a model may be asked about: a pending proposal of the namespace's shared scope
# that is not marked high. The status is not in the sort key, so the statement names no
# value column: under FINAL it would be read for every row scanned. `created_at` holds
# whole seconds, so the version, the nanosecond of the row's last write, orders the
# proposals of one second, and the id those of one version.
_OPINION_ROWS = """
    SELECT toString(memory_id) AS id, memory_key, version, content_sha256
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/
      AND tombstoned_at IS NULL AND status = 'proposed'
      AND user_id = '-' AND session_id = '-'
      AND sensitivity != 'high'"""
_OPINION_ROWS_ORDER = """
    ORDER BY created_at DESC, version DESC, memory_id
    LIMIT {lim:UInt32}
"""
_OPINION_ROWS_SQL = _OPINION_ROWS + _OPINION_ROWS_ORDER
# The same rows among the ids named: an id of a row that is decided, marked high, filed
# under a user or a session, or of another namespace answers nothing.
_OPINION_ROWS_BY_ID_SQL = (
    _OPINION_ROWS + "\n      AND memory_id IN {ids:Array(UUID)}" + _OPINION_ROWS_ORDER
)

# The text of the rows named, as the startup context prints a value, cut in the
# statement so a long value is never read into the server. The rows are named by id and
# version and read without FINAL, as `_SHOWN_CHARS_SQL` reads them. The predicates of
# `_OPINION_ROWS_SQL` are repeated: a row named here that is marked high, redacted or
# outside the shared scope answers nothing.
_OPINION_TEXTS_SQL = """
    SELECT toString(memory_id) AS id,
           substringUTF8(
               if(JSONType(value) = 'String', JSONExtractString(value), value),
               1, {chars:UInt32}
           ) AS text
    FROM loom.memory
    WHERE org = {org:String} AND /*key*/
      AND (memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))}
      AND user_id = '-' AND session_id = '-'
      AND sensitivity != 'high' AND redacted_at IS NULL
    LIMIT 1 BY memory_id, version
    LIMIT {lim:UInt32}
"""


# The pending proposals of the namespace among the ids named, whatever their mark and
# scope, each with both as a flag: a request for opinions says why it passes one over.
# No value column is named, as in `_OPINION_ROWS`.
_CHOSEN_ROWS_SQL = """
    SELECT toString(memory_id) AS id, memory_key, version, content_sha256,
           sensitivity = 'high' AS high,
           (user_id != '-' OR session_id != '-') AS scoped
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/
      AND memory_id IN {ids:Array(UUID)}
      AND tombstoned_at IS NULL AND status = 'proposed'
    LIMIT {lim:UInt32}
"""


async def chosen_rows(
    org: str, namespace: str, ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's pending proposals among `ids`, each a UUID: each with its `id`,
    `memory_key`, live `version`, the stored `content_sha256` as text, whether it is
    marked `high` and whether it is `scoped`, filed under a user or a session. An id of
    a decided or deleted row, or of another namespace, answers nothing. No value is
    read."""
    if not ids:
        return []
    params: dict[str, Any] = {"org": org, "ids": list(ids), "lim": len(ids)}
    sql = await label_scope.filled(
        _CHOSEN_ROWS_SQL, params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [
        {
            "id": str(r["id"]),
            "memory_key": str(r["memory_key"]),
            "version": int(r["version"]),
            "content_sha256": hash_text(r["content_sha256"]),
            "high": bool(r["high"]),
            "scoped": bool(r["scoped"]),
        }
        for r in rows
    ]


# How many of the ids a request for opinions names hold a row the request's label
# condition admits: an id's newest version under a name the condition reads, a decided or
# deleted one included. An id no such row holds counts none, so a proposal the caller's
# labels hide counts as one no row holds. By memory id through its skip index under FINAL
# (`_BY_ID_FINAL`), for at most 20 ids, which the bloom filter passes in about a quarter
# of the rows of the namespace and its shadow.
_READABLE_IDS_SQL = (
    """
    SELECT uniqExact(memory_id) AS readable
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/
      AND memory_id IN {ids:Array(UUID)}
"""
    + _BY_ID_FINAL
)


async def readable_ids(
    org: str, namespace: str, ids: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """How many of `ids`, at least one, distinct, each a UUID, name a row of the namespace
    the request's label condition admits (`_READABLE_IDS_SQL`). The statement runs as
    private work under the op's name (`private_work`, `op_named`): what it reads follows
    rows the caller may not read, so no part of `Server-Timing` or of the request's ledger
    row counts it. It is a decision statement (`decision_reads`): its count decides whether
    the figures are served, so no cached condition may answer it. The condition is
    rendered before, as the request's own read of its scope."""
    params: dict[str, Any] = {"org": org, "ids": list(ids)}
    sql = await label_scope.filled(
        _READABLE_IDS_SQL,
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    with private_work(), op_named(), decision_reads():
        row = await (ch or _default_client()).query_one(sql, params=params)
    return int(row["readable"]) if row else 0


async def publication_keys(
    org: str,
    namespace: str,
    *,
    prefix: str,
    tags: list[str],
    limit: int,
    offset: int,
    ch: _CHClient | None = None,
) -> tuple[dict[str, int], int]:
    """Return each first key's reservation in the page and the next group offset."""
    params: dict[str, Any] = {
        "org": org,
        "prefix": prefix,
        "tags": tags,
        "lim": limit,
        "offset": offset,
    }
    sql = await label_scope.filled(
        """
        SELECT min(memory_key) AS first_key, count() AS members
        FROM loom.memory FINAL
        WHERE org = {org:String} AND /*label*/
          AND tombstoned_at IS NULL AND status = 'proposed'
          AND agent = '-' AND user_id = '-' AND session_id = '-'
          AND sensitivity = '' AND redacted_at IS NULL
          AND startsWith(memory_key, {prefix:String}) AND hasAll(tags, {tags:Array(String)})
        GROUP BY content_sha256
        HAVING count() <= {lim:UInt32}
        ORDER BY max(created_at) DESC, first_key DESC, content_sha256
        LIMIT {lim:UInt32} + 1 OFFSET {offset:UInt64}
        """,
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    rows = await (ch or _default_client()).query_all(sql, params=params)
    page: dict[str, int] = {}
    remaining = limit
    for index, row in enumerate(rows):
        size = int(row["members"])
        if size > remaining:
            return page, offset + index
        remaining -= size
        page[str(row["first_key"])] = size
    return page, 0


async def opinion_rows(
    org: str,
    namespace: str,
    *,
    limit: int,
    ids: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's pending proposals a model may be asked about,
    the newest first and, of those created in one second, the last written first: each
    with its `id`, `memory_key`, live `version` and the stored `content_sha256` as text.
    With `ids`, only those among the ids named. No value is read."""
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    sql = _OPINION_ROWS_SQL
    if ids is not None:
        sql, params["ids"] = _OPINION_ROWS_BY_ID_SQL, list(ids)
    sql = await label_scope.filled(
        sql, params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [
        {
            "id": str(r["id"]),
            "memory_key": str(r["memory_key"]),
            "version": int(r["version"]),
            "content_sha256": hash_text(r["content_sha256"]),
        }
        for r in rows
    ]


async def opinion_texts(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    chars: int,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """The first `chars` characters of the value of each of `rows`, by id. `rows` name a
    version each (`id`, `version`), as `opinion_rows` lists them; a version the table no
    longer holds, or one no model may be sent, has no entry."""
    pairs = sorted({(str(r["id"]), int(r["version"])) for r in rows})
    if not pairs:
        return {}
    params: dict[str, Any] = {"org": org, "pairs": pairs, "chars": int(chars), "lim": len(pairs)}
    sql = await label_scope.filled(
        _OPINION_TEXTS_SQL,
        params,
        org=org,
        targets=[namespace],
        table="loom.memory",
        requested=False,
    )
    found = await query_all_sliced(ch or _default_client(), sql, params, "pairs")
    return {str(r["id"]): str(r["text"]) for r in found}
