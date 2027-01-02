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
only the rows the request is served (`audit_label.served_labels`). Once the failed-run
keys reach their limit they count a key only where the request is served a live row at it,
as the served days count an id only where the request is served the row of that id. Every
read of memory or its history here holds the request's store figures back where a row it
reads can be one the request is not served (`_held_scope`), and the reads of the
served-read log and the usage labels by id hold them back where the org may hold a
labelled row (`request_work.withhold_store_parts_in`), each before it looks at what it was
asked for."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from server.core import audit_label, label_scope, org_registry, pg, pg_registry, request_work
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.core.naming import key_names
from server.core.principals import HUMAN_PREFIX
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.citation_pointer import MAX_STORED_BYTES
from server.memory.domain.curator import MODE_OFF
from server.memory.store.integrity import PRESENT_SQL
from server.memory.store.rows import key_in_namespace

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


async def _held_scope(org: str, namespace: str) -> label_scope.LabelScope:
    """The request's label scope over `namespace` with no version an open publication
    request lets in, the request's store figures held back by that scope first
    (`request_work.scope_and_withhold`): a read of `loom.memory` or its history here, by
    `_read_rows`, the usage label probe, a key, an id or a scan of the names, prunes by the
    names and ids alone and judges the rows after, so the rows and bytes it reads grow with
    a row the caller is not served. A read calls it before it looks at what it was asked
    for, since the keys and ids a read is given can come from such rows, or from its
    caller."""
    scope = await request_work.scope_and_withhold(org, [namespace])
    return label_scope.without_requested(scope)


async def _filled_and_held(sql: str, params: dict[str, Any], *, org: str, namespace: str) -> str:
    """`sql` under the condition of `_held_scope` over `namespace` for `loom.memory`."""
    return label_scope.fill(sql, await _held_scope(org, namespace), params, table="loom.memory")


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

# `_FAILED_KEYS_SQL`, counting a key only where the request's label scope admits a live row
# at it with a status the caller lists: a run names the key it relied on whatever became of
# the row since, deleted, given another status, kept by a person in a set the caller does
# not read or carrying a removal it does not hold. The served keys are kept at the outer
# level, so no WHERE names the alias `key`. The rows are looked up by the keys the
# namespace's failed runs name: any version of a run names a key, which only widens the
# lookup. The key is the last column of the sort key, so the lookup reads the namespace's
# rows, and the statement skips the key's n-gram index (`memory_key_ngram`): testing
# thousands of keys against it, granule by granule, takes longer than reading the rows.
_SERVED_FAILED_KEYS_SQL = """
    SELECT memory_key, fails
    FROM (
        SELECT key AS memory_key, count() AS fails
        FROM loom.agent_runs FINAL
        ARRAY JOIN arrayFilter(k -> k != '', arrayDistinct(memories_used)) AS key
        WHERE org = {org:String} AND namespace = {ns:String}
          AND grade = 'fail'
        GROUP BY key)
    WHERE memory_key IN (
        SELECT memory_key FROM loom.memory FINAL
        WHERE org = {org:String} AND /*label*/ AND tombstoned_at IS NULL
          AND status IN {statuses:Array(String)}
          AND memory_key IN (
              SELECT arrayJoin(memories_used) FROM loom.agent_runs
              WHERE org = {org:String} AND namespace = {ns:String} AND grade = 'fail'))
    ORDER BY fails DESC, memory_key
    LIMIT {lim:UInt32}
    SETTINGS ignore_data_skipping_indices = 'memory_key_ngram'
"""

# `AS id`, not `AS memory_id`: a same-name alias shadows the column in every clause.
_ROW = "toString(memory_id) AS id, memory_key, agent, user_id, session_id"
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
# characters. A restore can repeat an id and version at another key. Name the full
# revision that passed the label check and read without FINAL, so the value
# column is read for the granules that hold them and not for the namespace; a version
# two parts hold is one row.
_SHOWN_CHARS_SQL = """
    SELECT toString(memory_id) AS id, version, namespace, agent, user_id, session_id, memory_key,
           lengthUTF8(if(JSONType(value) = 'String', JSONExtractString(value), value)) AS chars
    FROM loom.memory
    WHERE org = {org:String} AND /*key*/
      AND (memory_id, version, namespace, agent, user_id, session_id, memory_key)
          IN {pairs:Array(Tuple(UUID, UInt64, String, String, String, String, String))}
    LIMIT 1 BY memory_id, version, namespace, agent, user_id, session_id, memory_key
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
    f"SELECT {_ROW}, namespace, version, grounding, memory_type, source_resource_id "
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
# of another shape gives no reference. A restore can repeat the id and version
# at another key, so the read also names the full key that passed the label check.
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
    SELECT toString(memory_id) AS id, version, namespace, agent, user_id, session_id, memory_key,
           arrayMap(r -> r.key, judged) AS keys,
           arrayMap(r -> r.doc_sha256, judged) AS hashes
    FROM loom.memory
    WHERE org = {org:String} AND /*key*/
      AND (memory_id, version, namespace, agent, user_id, session_id, memory_key)
          IN {pairs:Array(Tuple(UUID, UInt64, String, String, String, String, String))}
    LIMIT 1 BY memory_id, version, namespace, agent, user_id, session_id, memory_key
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

# The days of the rows the request read (`unpinned_ids`), each under the name it is stored
# in, which a served day is recorded under: one id can be live under both names (a
# person's kept version beside the shared one), and the other copy's days are not this
# row's. A range of the sort key (org, namespace, memory_id, agent, day) for each pair,
# with the cutoff `_SERVED_DAYS_SQL` binds.
_SERVED_DAYS_OF_SQL = """
    SELECT toString(memory_id) AS id, uniqExact(day) AS days
    FROM loom.memory_served_daily
    WHERE org = {org:String} AND (namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))}
      AND day > {since:Date}
    GROUP BY memory_id
    LIMIT {lim:UInt32}
"""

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
    oldest has waited (`oldest_days`, 0 when none). The request's store figures are held
    back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org}
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(_PENDING_SQL, scope, params, table="loom.memory")
    row = await (ch or _default_client()).query_one(sql, params=params)
    return {k: int((row or {}).get(k) or 0) for k in ("pending", "oldest_days")}


async def proposals_filed(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """Facts first written as a proposal in the last 7 days, decided since or not. The
    history judges each version on its own row, so its rows grow with versions the caller
    is not served too: the request's store figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org}
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(_FILED_SQL, scope, params, table="loom.memory_versions")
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
    sql = await _filled_and_held(_HARMED_SQL, params, org=org, namespace=namespace)
    return await (ch or _default_client()).query_all(sql, params=params)


async def failed_keys(
    org: str,
    namespace: str,
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the keys the namespace's runs graded `fail` relied on, the key of
    the most runs first: each with its `memory_key` and `fails`, the number of those runs.
    When the runs name `limit` keys, the read is sent again counting a key only where a
    live row the caller is served holds it with a status of `statuses`
    (`_SERVED_FAILED_KEYS_SQL`), so the list reaches `limit` only with such keys. Below
    `limit` it can name a key no such row holds, which the caller's read of the rows under
    the keys (`rows_by_key`) passes over. Whether the second statement is sent follows the
    keys of rows the caller is not served, so the request's store figures are held back
    first (`_held_scope`), and its time is what such a key still moves."""
    scope = await _held_scope(org, namespace)
    client = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    named = await client.query_all(_FAILED_KEYS_SQL, params=params)
    if len(named) < limit:
        return named
    served: dict[str, Any] = {**params, "statuses": list(statuses)}
    sql = label_scope.fill(_SERVED_FAILED_KEYS_SQL, scope, served, table="loom.memory")
    return await client.query_all(sql, params=served)


async def rows_by_key(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    statuses: Sequence[str],
    limit: int,
    present: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's live rows under `keys` whose status is one of `statuses`, every
    identity holding one: each with its `id` and full key. A person's kept version holds
    the shared row's id and identity under the shadow: the two are one row here, and one
    toward `limit`. A key is held once by each agent, user and session that wrote it, so
    `limit` is for the whole read: each slice of `keys` is asked for what is left of it,
    and no slice is sent once it is reached. As in
    `pinned_rows`, a set the caller reads only on their own rows yields only those rows.
    The read excludes requested versions. With `present`, it also excludes expired rows
    before the limit unless expiry only demotes them (`integrity.PRESENT_SQL`). The
    request's store figures are held back (`_held_scope`)."""
    scope = await _held_scope(org, namespace)
    if not keys:
        return []
    params: dict[str, Any] = {
        "org": org,
        "statuses": list(statuses),
        "keys": sorted(set(keys)),
        "lim": int(limit),
    }
    sql = label_scope.fill(
        f"SELECT DISTINCT {_ROW} {_LIVE} AND memory_key IN {{keys:Array(String)}}"
        f"{f' AND {PRESENT_SQL}' if present else ''} LIMIT {{lim:UInt32}}",
        scope,
        params,
        table="loom.memory",
    )
    client = ch or _default_client()
    found: list[dict[str, Any]] = []
    for part in chunks(params["keys"]):
        if len(found) >= limit:
            break
        left = int(limit) - len(found)
        found += await client.query_all(sql, params=params | {"keys": part, "lim": left})
    return found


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
    holder of its key is never returned. The identities are bound a slice at a time. The
    request's store figures are held back (`_held_scope`)."""
    scope = await _held_scope(org, namespace)
    named = sorted(set(identities))
    if not named:
        return []
    params: dict[str, Any] = {
        "org": org,
        "statuses": list(statuses),
        "identities": named,
        "lim": len(named),
    }
    sql = label_scope.fill(
        f"SELECT {_ROW} {_LIVE} "
        "AND (agent, user_id, session_id, memory_key) "
        "IN {identities:Array(Tuple(String, String, String, String))} LIMIT {lim:UInt32}",
        scope,
        params,
        table="loom.memory",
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
    `statuses`, the last written first: each with its `id`, version and full key. A person's
    kept version beside the shared row is one row, the newer of the two. The
    request's store figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "tag": tag, "lim": int(limit)}
    sql = await _filled_and_held(
        f"SELECT {_ROW}, namespace, version {_LIVE} AND has(tags, {{tag:String}}) "
        "ORDER BY version DESC, memory_key, agent, user_id, session_id, created_at DESC, "
        "namespace, memory_id "
        # A person's kept version holds the shared row's id and identity: one toward `limit`.
        "LIMIT 1 BY memory_id, agent, user_id, session_id, memory_key "
        "LIMIT {lim:UInt32}",
        params,
        org=org,
        namespace=namespace,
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
    `statuses`, in key order, each with its id, live version, full key and the `namespace`
    it is stored in, the derived shadow for a labelled row. The condition is rendered for
    `loom.memory`, so a pin of a set the request reads on its own rows alone is one when
    the request wrote it, and no version an open publication request lets in is one: the
    report counts the rows any reader of them reads. Their `used` labels are read by these
    names (`used_since`). The request's store figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "lim": int(limit)}
    sql = await _filled_and_held(
        f"SELECT {_ROW}, namespace, version {_LIVE} AND pinned = 1 "
        "ORDER BY memory_key, memory_id, namespace, agent, user_id, session_id LIMIT {lim:UInt32}",
        params,
        org=org,
        namespace=namespace,
    )
    return await (ch or _default_client()).query_all(sql, params=params)


async def shown_chars(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[CitationKey, int]:
    """Characters printed at startup for each pin, by stored revision.
    Omit a pin whose listed version has gone. The request's store figures are held back
    (`_held_scope`)."""
    scope = await _held_scope(org, namespace)
    pairs = sorted({citation_key(r) for r in rows})
    if not pairs:
        return {}
    params: dict[str, Any] = {"org": org, "pairs": pairs, "lim": len(pairs)}
    sql = label_scope.fill(_SHOWN_CHARS_SQL, scope, params, table="loom.memory")
    found = await query_all_sliced(ch or _default_client(), sql, params, "pairs")
    return {citation_key(r): int(r["chars"]) for r in found}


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
    `source_resource_id`. The request's store figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "lim": int(limit)}
    sql = await _filled_and_held(_CITING_ROWS_SQL, params, org=org, namespace=namespace)
    return await (ch or _default_client()).query_all(sql, params=params)


CitationKey = tuple[str, int, str, str, str, str, str]


def citation_key(row: Mapping[str, Any]) -> CitationKey:
    """The stored revision whose text or citations a finding measures."""
    return (str(row["id"]), int(row["version"]), str(row["namespace"]), *key_in_namespace(row))


async def cited_evidence(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[CitationKey, list[tuple[str, str]]]:
    """The documents each row cites with a document hash, by stored revision: each
    as (key, hash), in stored order. `rows` name the id, version and full key, as
    `citing_rows` lists them; a version the table no longer holds has no entry, and a
    stored value longer than `MAX_STORED_BYTES` holds no citation. The request's store
    figures are held back (`_held_scope`)."""
    scope = await _held_scope(org, namespace)
    pairs = sorted({citation_key(r) for r in rows})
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
    sql = label_scope.fill(_CITED_EVIDENCE_SQL, scope, params, table="loom.memory")
    found = await query_all_sliced(ch or _default_client(), sql, params, "pairs")
    return {
        citation_key(r): list(zip(map(str, r["keys"]), map(str, r["hashes"]), strict=True))
        for r in found
    }


async def unpinned_ids(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    statuses: Sequence[str],
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """The (namespace, id) of those of `ids` that are live rows of the namespace the
    request reads, not pinned, with a status of `statuses`, as `served_days` keeps its
    candidates: the derived shadow for a labelled row, the request's own rows of a set it
    reads on those alone included, and no version an open publication request lets in.
    A row's served days are read under its name (`served_days_of`). The request's store
    figures are held back (`_held_scope`)."""
    scope = await _held_scope(org, namespace)
    if not ids:
        return set()
    params: dict[str, Any] = {
        "org": org,
        "statuses": list(statuses),
        "ids": sorted(set(ids)),
        "lim": len(ids),
    }
    sql = label_scope.fill(
        f"SELECT namespace, toString(memory_id) AS id {_LIVE} AND pinned = 0 "
        "AND memory_id IN {ids:Array(UUID)} LIMIT {lim:UInt32}",
        scope,
        params,
        table="loom.memory",
    )
    rows = await query_all_sliced(ch or _default_client(), sql, params, "ids")
    return {(str(r["namespace"]), str(r["id"])) for r in rows}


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
    sql = await _filled_and_held(_SERVED_DAYS_SQL, params, org=org, namespace=namespace)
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
) -> dict[str, int]:
    """The days of the last `window_days`, today among them, each of `rows`, the
    (namespace, memory id) of a row the request read (`unpinned_ids`), was served on under
    that name, by id: an id served on none has no entry. The log names no label, and a
    granule at the edge of a name's range of it can hold the rows of a neighbouring name
    sorted beside it, so the read takes rows whatever its caller reads and holds the
    request's store figures back where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`), before it looks at `rows`."""
    await request_work.withhold_store_parts_in(org)
    if not rows:
        return {}
    pairs = sorted(set(rows))
    found = await query_all_sliced(
        ch or _default_client(),
        _SERVED_DAYS_OF_SQL,
        {"org": org, "pairs": pairs, "since": _served_since(window_days), "lim": len(pairs)},
        "pairs",
    )
    return {str(r["id"]): int(r["days"]) for r in found}


async def usage_labelled(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether any live memory of the namespace the request reads has a `used` label: false
    where no caller labels what it used."""
    params: dict[str, Any] = {"org": org, "nss": key_names(namespace)}
    sql = await _filled_and_held(_USAGE_LABELLED_SQL, params, org=org, namespace=namespace)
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
    pin with none left has no entry. The events name no label, so the read holds the
    request's store figures back where the org may hold a labelled row, before it looks at
    `pins`, as `served_days_of` does."""
    await request_work.withhold_store_parts_in(org)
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
# proposals of one second, and the id those of one version. One id can name copies at
# several keys, as a namespace restored into itself under another agent holds it, and
# each copy is a row. The name each row is stored under is read with it: a caller's
# label scope can read rows of the derived shadow, which the pass, under the plain
# filter, never reads (`curator_opinions.current_opinions`).
_OPINION_ROWS = """
    SELECT toString(memory_id) AS id, memory_key, version, content_sha256, namespace
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/
      AND tombstoned_at IS NULL AND status = 'proposed'
      AND user_id = '-' AND session_id = '-'
      AND sensitivity != 'high'"""
# The newest proposal first: what "the newest row of an id" means to every read here.
_OPINION_ROWS_SORT = """
    ORDER BY created_at DESC, version DESC, memory_id"""
_OPINION_ROWS_SQL = _OPINION_ROWS + _OPINION_ROWS_SORT + "\n    LIMIT {lim:UInt32}\n"
# The same rows among the ids named, every copy of each id: an id of a row that is
# decided, marked high, filed under a user or a session, or of another namespace answers
# nothing. A request names the copy it asks about by the hash prefix of its content,
# which the server alone can compute, so the copies are told apart after the read. No
# `LIMIT 1 BY` cuts them in the statement: ClickHouse then reads every selected column
# of each row before the cut, where a plain `LIMIT` reads the sort columns first.
_OPINION_ROWS_BY_ID_SQL = (
    _OPINION_ROWS
    + "\n      AND memory_id IN {ids:Array(UUID)}"
    + _OPINION_ROWS_SORT
    + "\n    LIMIT {lim:UInt32}\n"
)

# The text of the rows named, as the startup context prints a value, cut in the
# statement so a long value is never read into the server. The rows are named by id and
# version and read without FINAL, as `_SHOWN_CHARS_SQL` reads them. The predicates of
# `_OPINION_ROWS_SQL` are repeated: a row named here that is marked high, redacted or
# outside the shared scope answers nothing.
_OPINION_TEXTS_SQL = """
    SELECT toString(memory_id) AS id, version,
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
# No value column is named, as in `_OPINION_ROWS`. Every row of an id is answered, newest
# first as the worker's read takes them: one id can name a row under each name and copies
# at several keys, so a cut at as many rows as ids could drop another id's row. At most 20
# ids are named.
_CHOSEN_ROWS_SQL = (
    """
    SELECT toString(memory_id) AS id, memory_key, version, content_sha256,
           sensitivity = 'high' AS high,
           (user_id != '-' OR session_id != '-') AS scoped,
           namespace, input_namespaces, label_set_id, reach_removed
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/
      AND memory_id IN {ids:Array(UUID)}
      AND tombstoned_at IS NULL AND status = 'proposed'"""
    + _OPINION_ROWS_SORT
    + "\n"
)


async def chosen_rows(
    org: str, namespace: str, ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's pending proposals among `ids`, each a UUID: each with its `id`,
    `memory_key`, live `version`, the stored `content_sha256` as text, whether it is
    marked `high` and whether it is `scoped`, filed under a user or a session, and the
    `namespace` it is stored under with its label columns: the plan passes over a row
    of the shadow, and the audit row of a filed request carries the removals of the
    others (`audit_label.subject_field`). Every row of an id is answered, the newest
    first (`_OPINION_ROWS_SORT`). An id of a decided or deleted row, of another
    namespace, or of a row the caller's label scope leaves out, answers nothing. No
    value is read. The ids are the caller's, so the request's store figures are held
    back (`_held_scope`) before an empty list too."""
    scope = await _held_scope(org, namespace)
    if not ids:
        return []
    params: dict[str, Any] = {"org": org, "ids": list(ids)}
    sql = label_scope.fill(_CHOSEN_ROWS_SQL, scope, params, table="loom.memory")
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [
        {
            "id": str(r["id"]),
            "memory_key": str(r["memory_key"]),
            "version": int(r["version"]),
            "content_sha256": hash_text(r["content_sha256"]),
            "high": bool(r["high"]),
            "scoped": bool(r["scoped"]),
            "namespace": str(r["namespace"]),
            "input_namespaces": list(r["input_namespaces"]),
            "label_set_id": int(r["label_set_id"]),
            "reach_removed": list(r["reach_removed"]),
        }
        for r in rows
    ]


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
    """Return each first key's reservation in the page and the next group offset. The
    request's store figures are held back (`_held_scope`); the scheduled pass, its one
    caller, has none to hold."""
    params: dict[str, Any] = {
        "org": org,
        "prefix": prefix,
        "tags": tags,
        "lim": limit,
        "offset": offset,
    }
    sql = await _filled_and_held(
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
        namespace=namespace,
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
    """Up to `limit` of the pending proposals a model may be asked about, the newest
    first and, of those created in one second, the last written first: the rows of the
    namespace and of its derived shadow that the read's label scope admits, each copy of
    an id a row (`_OPINION_ROWS`). Each with its `id`, `memory_key`, live `version`, the
    stored `content_sha256` as text and the `namespace` it is stored under. With `ids`,
    only those among the ids named, every copy of each. No value is read. The request's
    store figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    sql = _OPINION_ROWS_SQL
    if ids is not None:
        sql, params["ids"] = _OPINION_ROWS_BY_ID_SQL, list(ids)
    sql = await _filled_and_held(sql, params, org=org, namespace=namespace)
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [
        {
            "id": str(r["id"]),
            "memory_key": str(r["memory_key"]),
            "version": int(r["version"]),
            "content_sha256": hash_text(r["content_sha256"]),
            "namespace": str(r["namespace"]),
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
) -> dict[tuple[str, int], str]:
    """The first `chars` characters of the value of each of `rows`, by its id and
    version. `rows` name a version each (`id`, `version`), as `opinion_rows` lists them,
    so each copy of an id is answered its own text; a version the table no longer holds,
    or one no model may be sent, has no entry. The request's store figures are held back
    (`_held_scope`) before an empty list too."""
    scope = await _held_scope(org, namespace)
    pairs = sorted({(str(r["id"]), int(r["version"])) for r in rows})
    if not pairs:
        return {}
    params: dict[str, Any] = {"org": org, "pairs": pairs, "chars": int(chars), "lim": len(pairs)}
    sql = label_scope.fill(_OPINION_TEXTS_SQL, scope, params, table="loom.memory")
    found = await query_all_sliced(ch or _default_client(), sql, params, "pairs")
    return {(str(r["id"]), int(r["version"])): str(r["text"]) for r in found}
