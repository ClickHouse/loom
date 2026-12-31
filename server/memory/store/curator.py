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
only the rows the request is served (`audit_label.served_labels`). A usage credit counts
only on a row of its id the request is served (`_HARMED_SQL`), and the failed-run keys
and the served days count only a key or an id a live row the request is served holds.
Every read of memory or its history here, and the read of the served-read log by id,
holds the request's store figures back where a row it reads can be one the request is not
served (`_held_scope`)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from server.core import audit_label, label_scope, org_registry, pg, pg_registry, request_work
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.core.principals import HUMAN_PREFIX
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.citation_pointer import MAX_STORED_BYTES
from server.memory.domain.curator import MODE_OFF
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

# A usage credit counts where the request's label scope admits, after `FINAL`, a row of
# its id stored under the name it was recorded under, of any status. Every writer records
# a credit under the name its row is stored in, and a person's kept version holds the
# shared row's id under the shadow, so a credit counts for the row of its id under its
# name alone, and only for a caller that row's label set admits; a credit recorded under
# the target's name for a row only the shadow holds, or for an id with no row, counts for
# nothing. No version an open publication request alone lets in is read, and no value.
# `_USAGE_LABELLED_SQL` and `_USED_SQL` take this rule too.
#
# `AS id`, not `AS memory_id`: a same-name alias shadows the column the GROUP BY reads.
# Every recall, use and evidence event writes a total with no harm, which cannot change
# the sum: only the totals that hold a report or a retraction are grouped. The totals are
# read under the names the request reads (`/*key*/`), and the rows are looked up by the
# ids those totals hold, so neither the list, its order nor the scan cap moves with a row
# the caller is not served.
_HARMED_SQL = """
    SELECT toString(memory_id) AS id, sum(harm_count) AS harm
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND /*key*/
      AND harm_count != 0
      AND (namespace, memory_id) IN (
          SELECT namespace, memory_id FROM loom.memory FINAL
          WHERE org = {org:String} AND /*label*/
            AND memory_id IN (
                SELECT memory_id FROM loom.memory_usage_totals
                WHERE org = {org:String} AND /*key*/ AND harm_count != 0))
    GROUP BY memory_id
    HAVING harm > 0
    ORDER BY harm DESC, memory_id
    LIMIT {lim:UInt32}
"""

# A run counts once for each key it relied on, as `memory.proposals` counts graded runs.
# The empty key is dropped where the keys are unrolled, and the served keys are kept at the
# outer level, so no WHERE names the alias `key`. A key counts where the request's label
# scope admits a live row at it, so neither the list nor the scan cap moves with a key that
# only rows the caller is not served hold. The rows are looked up by the keys the
# namespace's failed runs name: any version of a run names a key, which only widens the
# lookup. The key is the last column of the sort key, so the lookup reads the namespace's
# rows, and the statement skips the key's n-gram index (`memory_key_ngram`): testing
# thousands of keys against it, granule by granule, takes longer than reading the rows.
_FAILED_KEYS_SQL = """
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
# read to the namespace, and the month partitions to the window. An id counts where the
# request's label scope admits a live row of it, so neither the list, its order nor the
# scan cap moves with a fact the caller is not served (`_HARMED_SQL`). The rows are looked
# up by the ids the window's rows hold, so the set the statement builds holds those ids
# alone, not every id of the namespace.
_SERVED_DAYS_SQL = """
    SELECT toString(memory_id) AS id, uniqExact(day) AS days
    FROM loom.memory_served_daily
    WHERE org = {org:String} AND namespace = {ns:String}
      AND day > {since:Date}
      AND memory_id IN (
          SELECT memory_id FROM loom.memory FINAL
          WHERE org = {org:String} AND /*label*/ AND tombstoned_at IS NULL
            AND memory_id IN (
                SELECT memory_id FROM loom.memory_served_daily
                WHERE org = {org:String} AND namespace = {ns:String} AND day > {since:Date}))
    GROUP BY memory_id
    HAVING days >= {min_days:UInt32}
    ORDER BY days DESC, memory_id
    LIMIT {lim:UInt32}
"""

# A range of the sort key (org, namespace, memory_id, agent, day) for each id, with the
# cutoff `_SERVED_DAYS_SQL` binds.
_SERVED_DAYS_OF_SQL = """
    SELECT toString(memory_id) AS id, uniqExact(day) AS days
    FROM loom.memory_served_daily
    WHERE org = {org:String} AND namespace = {ns:String}
      AND memory_id IN {ids:Array(UUID)}
      AND day > {since:Date}
    GROUP BY memory_id
    LIMIT {lim:UInt32}
"""

# A `used` label counts as a harm report does (`_HARMED_SQL`). The totals hold one row a
# memory and name, so the set of labelled memories grows with the namespace's memories and
# not with its events, and the read of the rows stops at the first labelled one it admits.
_USAGE_LABELLED_SQL = """
    SELECT 1 AS labelled
    FROM loom.memory FINAL
    WHERE org = {org:String} AND /*label*/
      AND (namespace, memory_id) IN (
          SELECT namespace, memory_id FROM loom.memory_usage_totals
          WHERE org = {org:String} AND /*key*/ AND used_count != 0)
    LIMIT 1
"""

# A range of the sort key (org, namespace, memory_id, ts) for each name the request reads and
# each id; the time bound keeps the read from the whole history of a pin, inside what a
# usage retention keeps (at least 31 days). A retracted label subtracts its count. A label
# counts as a harm report does (`_HARMED_SQL`).
_USED_SQL = """
    SELECT toString(memory_id) AS id, sum(event_count) AS used
    FROM loom.memory_usage_events
    WHERE org = {org:String} AND /*key*/
      AND memory_id IN {ids:Array(UUID)}
      AND (namespace, memory_id) IN (
          SELECT namespace, memory_id FROM loom.memory FINAL
          WHERE org = {org:String} AND /*label*/ AND memory_id IN {ids:Array(UUID)})
      AND ts >= now() - toIntervalDay({days:UInt32})
      AND event_type = 'used'
    GROUP BY memory_id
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


async def _held_scope(org: str, namespace: str) -> label_scope.LabelScope:
    """The request's label scope of `namespace` with no requested version, with the
    request's store figures held back by it (`request_work.withhold_store_parts_under`):
    the rows a read of `loom.memory` or its history here takes grow with rows the caller
    is not served. A read calls it before it looks at what it was asked for, since the
    keys and ids a read is given can come from such rows, or from its caller."""
    scope = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, scope)
    return scope


async def harmed(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory ids with a harm report left after
    retractions, most reports first: each with its `id` and `harm` count (`_HARMED_SQL`)."""
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(_HARMED_SQL, scope, params, table="loom.memory")
    return await (ch or _default_client()).query_all(sql, params=params)


async def failed_keys(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` of the keys the namespace's runs graded `fail` relied on, the key of
    the most runs first: each with its `memory_key` and `fails`, the number of those runs.
    A key no live row the caller is served holds is not returned (`_FAILED_KEYS_SQL`)."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(_FAILED_KEYS_SQL, scope, params, table="loom.memory")
    return await (ch or _default_client()).query_all(sql, params=params)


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
    identity holding one: each with its `id` and full key. A key is held once by each
    agent, user and session that wrote it, so the read stops at `limit` rows for each
    slice of `keys` it sends. The request's store figures are held back (`_held_scope`)."""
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
        f"SELECT {_ROW} {_LIVE} AND memory_key IN {{keys:Array(String)}} LIMIT {{lim:UInt32}}",
        scope,
        params,
        table="loom.memory",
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
    `statuses`, the last written first: each with its `id`, version and full key. The
    request's store figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "tag": tag, "lim": int(limit)}
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(
        f"SELECT {_ROW}, namespace, version {_LIVE} AND has(tags, {{tag:String}}) "
        "ORDER BY version DESC, memory_key LIMIT {lim:UInt32}",
        scope,
        params,
        table="loom.memory",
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
    `statuses`, in key order, each with its id, live version and full key. The request's
    store figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org, "statuses": list(statuses), "lim": int(limit)}
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(
        f"SELECT {_ROW}, namespace, version {_LIVE} AND pinned = 1 "
        "ORDER BY memory_key, memory_id, namespace, agent, user_id, session_id LIMIT {lim:UInt32}",
        scope,
        params,
        table="loom.memory",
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
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(_CITING_ROWS_SQL, scope, params, table="loom.memory")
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
) -> set[str]:
    """Those of `ids` that are live rows of the namespace, not pinned, with a status of
    `statuses`. The request's store figures are held back (`_held_scope`)."""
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
        f"SELECT toString(memory_id) AS id {_LIVE} AND pinned = 0 "
        "AND memory_id IN {ids:Array(UUID)} LIMIT {lim:UInt32}",
        scope,
        params,
        table="loom.memory",
    )
    rows = await query_all_sliced(ch or _default_client(), sql, params, "ids")
    return {str(r["id"]) for r in rows}


async def served_days(
    org: str,
    namespace: str,
    *,
    window_days: int,
    min_days: int,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory ids served on at least `min_days` of the
    last `window_days` days, today among them, the id of the most days first: each with
    its `id` and `days`. An id no live row the caller is served holds is not returned
    (`_SERVED_DAYS_SQL`); the caller keeps the candidates among the rest."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "since": _served_since(window_days),
        "min_days": int(min_days),
        "lim": int(limit),
    }
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(_SERVED_DAYS_SQL, scope, params, table="loom.memory")
    return await (ch or _default_client()).query_all(sql, params=params)


def _served_since(window_days: int) -> date:
    """The date before the first of the last `window_days` days, today among them.
    `day` is the UTC date a served row is written with; the cutoff is bound in it too."""
    return naive_utc_now().date() - timedelta(days=window_days)


async def served_days_of(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    window_days: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The days of the last `window_days`, today among them, each of `ids` was served
    on: an id served on none has no entry. The log names no label, and a granule at the
    edge of the namespace's range of it can hold the rows of a derived shadow sorted
    beside it, so the read takes rows whatever its caller reads and holds the request's
    store figures back where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`), before it looks at `ids`."""
    await request_work.withhold_store_parts_in(org)
    if not ids:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        _SERVED_DAYS_OF_SQL,
        {
            "org": org,
            "ns": namespace,
            "ids": sorted(set(ids)),
            "since": _served_since(window_days),
            "lim": len(ids),
        },
        "ids",
    )
    return {str(r["id"]): int(r["days"]) for r in rows}


async def usage_labelled(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether a memory of the namespace the caller is served has a `used` label
    (`_HARMED_SQL`): false where no caller labels what it used."""
    params: dict[str, Any] = {"org": org}
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(_USAGE_LABELLED_SQL, scope, params, table="loom.memory")
    row = await (ch or _default_client()).query_one(sql, params=params)
    return row is not None


async def used_since(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    days: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The `used` labels each of `ids` got in the last `days` days, retractions
    subtracted: an id with none left has no entry (`_HARMED_SQL`)."""
    scope = await _held_scope(org, namespace)
    if not ids:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "ids": sorted(set(ids)),
        "days": int(days),
        "lim": len(ids),
    }
    sql = label_scope.fill(_USED_SQL, scope, params, table="loom.memory")
    rows = await query_all_sliced(ch or _default_client(), sql, params, "ids")
    return {str(r["id"]): int(r["used"]) for r in rows}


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
    read. The ids are the caller's, so the request's store figures are held back
    (`_held_scope`) before an empty list too."""
    scope = await _held_scope(org, namespace)
    if not ids:
        return []
    params: dict[str, Any] = {"org": org, "ids": list(ids), "lim": len(ids)}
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
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(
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
        scope,
        params,
        table="loom.memory",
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
    With `ids`, only those among the ids named. No value is read. The request's store
    figures are held back (`_held_scope`)."""
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    sql = _OPINION_ROWS_SQL
    if ids is not None:
        sql, params["ids"] = _OPINION_ROWS_BY_ID_SQL, list(ids)
    scope = await _held_scope(org, namespace)
    sql = label_scope.fill(sql, scope, params, table="loom.memory")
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
    longer holds, or one no model may be sent, has no entry. The request's store figures
    are held back (`_held_scope`) before an empty list too."""
    scope = await _held_scope(org, namespace)
    pairs = sorted({(str(r["id"]), int(r["version"])) for r in rows})
    if not pairs:
        return {}
    params: dict[str, Any] = {"org": org, "pairs": pairs, "chars": int(chars), "lim": len(pairs)}
    sql = label_scope.fill(_OPINION_TEXTS_SQL, scope, params, table="loom.memory")
    found = await query_all_sliced(ch or _default_client(), sql, params, "pairs")
    return {str(r["id"]): str(r["text"]) for r in found}
