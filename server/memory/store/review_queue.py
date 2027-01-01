"""Every statement of decision.review_queue: the narrow key page of the decisions that wait
for a reviewer (S-Q1) and of the decisions whose mark stands (S-Q2). One row per decision,
with the counts over every page in the same statement; the handler reads the page's wide
columns by key afterwards (server/memory/app/review_queue.py).

S-Q1 lists each decision once with every review kind it holds (`review_state.REVIEW_KINDS`):
the mined decisions no person stands behind (`unconfirmed`, the CTEs `n`, `e`, `m`, `k`),
and the decisions with a pending proposed revision, an active version a narrowing stated
again from the collection's sources that no person confirmed since, an owner or decision
maker no person confirmed, an open decision whose owner left and whose sensitivity is not
`high`, or a per-item decision whose owner its item's list does not admit (`x`, `xe`, `xm`,
`xk`). Each kind's arm applies its own window: an unconfirmed decision by its item's time, a
proposed revision by when it was said, a people lead by its record's time, and a version
stated again and an owner who left or is not admitted at every date.
A mined decision with no live edge of a listed origin is left out; any other decision with
none is listed as `recorded`. The kinds are grouped by decision (`g`), which takes its edge,
origin and time from its first kind, and whether it is the caller's: they took part in its
item (the item's recorded emails hold one of their spellings, or its participants' person
keys or its edge's speaker keys one of their person keys), own or decided it (its row's
people tags name one of their person keys), or confirmed it.

S-Q1 names `decision_sources` three times for the unconfirmed kind: twice in the narrow CTE
`n` (three key columns, no FINAL), which only restricts the reads of `loom.memory` and
`loom.discussion_turns` to its keys and documents, and once in `e` (FINAL, one live edge
per key), which ClickHouse evaluates again at each reference and so is referenced once.
`x` reads the other kinds' FINAL arms once, into a scalar array that its three references
unnest; `xe` is referenced twice (`xk`, `mine`), over the few keys of the other kinds.

The live edge `e` and `xe` take for a key is its newest one that names no proposal as its
version, else a proposal's (`decision_filters.not_proposal_sql`, a read of the proposals'
key columns). A proposal's edge supports a change waiting for a reviewer and never speaks
for the decision, so the page selects and counts a decision a later source proposes to
change by the source that speaks for it, the one the handler serves it by.

No statement aliases anything `AS memory_id`: the alias would shadow the UUID column in
WHERE, ORDER BY and LIMIT BY. The id is served as `mid`.

S-Q1 reads the decision rows of `loom.memory` and the records of `loom.memory_records` under
the request's namespace condition (`label_scope`), after the merge: a row the request may
not read waits for no one there, and a row of the namespace's derived shadow it reads is
listed, as the worklist counts it. The active records the `returned` and `people_lead` kinds
are read from are judged by their writer's memory row at the key too (`writer_hidden`), as
the handler's read of the active records judges them (`records.active_decision_records`): a
record pairs with each row of its writer's identity, under either name, so the shadow's row
would otherwise wait by a record whose writer's row in the namespace the request does not
read. That term reads every memory row under the request's names, and only while its scope
leaves rows of the namespace out. The record fields that name a lead only select records
among those, and the edge, proposal, review and turn tables hold no label column. A review
record counts for a decision row stored under the record's own name, the name
decision.review records it under (the namespace or its derived shadow), as every other
reader of the records takes it; the records are read under the request's names alone
(`label_scope.key_sql`), and one of the derived shadow only where made on a version of its
row the request's namespace condition reads in `loom.memory_versions` (`_counted`), as
`decision_reviews.records_of` reads them, so no filter or count rests on a record of a
version the request may not read. S-Q2 lists a decision only while the request's namespace
condition keeps its row, so its count names no row the request may not read: its rejected
row under the ClickHouse authority, and under the Postgres authority its row whatever status
`loom.memory` holds, since that table is a copy that can lag the Postgres head, which the
handler reads and which decides `rejected`.

S-Q1 ignores `loom.memory`'s `memory_key_ngram` index: `m` reads its rows by key prefix,
which the index never narrows, while checking each key of `n` against each granule's
ngram filter cost seconds for tens of thousands of keys.

Both statements apply the request's label condition after they read, so the rows and bytes
they read grow with a row the request is not served: each holds the request's store figures
back under its scope before it is sent, S-Q1 through `request_work.decided_scope`, whose
scope its writer term reads, and S-Q2 through `request_work.decided_terms`.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import label_scope, pg, request_work
from server.core.naming import shadow_of
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.domain.decision_filters import not_proposal_sql
from server.memory.domain.decision_people import UNCONFIRMED_BASES
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.record_writers import writer_hidden
from server.memory.domain.review_state import REVIEW_KINDS
from server.memory.store import decision_rederivations
from server.memory.store.decision_owners import SAID_AT, open_owned_sql
from server.memory.store.sql import SHARED_ROW_SQL, attested_sql

# The extractor's rows of one namespace's identity: after the org and the namespace, the
# rest of both tables' sort-key prefix.
_EXTRACTOR: Final = f"agent = '{EXTRACTOR_AGENT}' AND user_id = '-' AND session_id = '-'"
# The extractor's decisions of one namespace: a prefix of both tables' sort keys.
_PREFIX: Final = f"org = {{org:String}} AND namespace = {{ns:String}} AND {_EXTRACTOR}"
# A live edge of a listed origin; a live edge carrying a privacy cause marks a decision the
# next cascade pass purges: never offered for review.
_LIVE: Final = (
    f"{_PREFIX} AND state = 'live' AND cause NOT IN {{privacy:Array(String)}}"
    " AND origin IN {origins:Array(String)}"
)
# ... inside the window; an edge with no item time is judged by its row's time in `k`.
_LIVE_EDGES: Final = (
    f"{_LIVE}"
    " AND ({all:UInt8} OR item_time IS NULL OR item_time >= {since:DateTime64(3, 'UTC')})"
)
_URI: Final = " AND source_uri = {source_uri:String}"
_KEY: Final = " AND memory_key = {memory_key:String}"
# Leaves out a decision its remaining sources are stating again after a privacy removal:
# no review action runs on it until that ends, so no view or count but one by its
# `memory_key` lists it.
_SETTLED: Final = (
    " AND (agent, user_id, session_id, memory_key)"
    f" NOT IN ({decision_rederivations.PENDING_KEYS_SQL})"
)
# Where an arm of `x` takes `_KEY`.
_KEY_AT: Final = "/*memory_key*/"
# Whether a time is inside the window.
_WINDOW: Final = "({{all:UInt8}} OR {at} >= {{since:DateTime64(3, 'UTC')}})"
_SOURCE: Final = " AND doc_namespace = {ns:String} AND source_name = {source:String}"
# Where the request's names alone go: a read of the review records (`label_scope.key_sql`).
_KEY_NAMES: Final = "/*key_names*/"
# Where a read of the active records takes the term that judges a record by its writer's
# memory row at the key (`writer_hidden`), when the request's scope renders one.
_WRITER_HIDDEN: Final = "/*writer_hidden*/"


def _counted(where: str, narrow: str) -> str:
    """The condition on `loom.decision_reviews` of the records `where` names that a page counts:
    under the request's names alone (`_KEY_NAMES`), any of the namespace's own name, and one of
    its derived shadow (`{shadow:String}`) only where made on a version of its own row (its key
    and id) the request's namespace condition reads (`/*names*/` over `loom.memory_versions`,
    which holds the head the page lists too), as `decision_reviews.records_of` reads them.
    `narrow`, a condition each such record meets, keys that history read by the records' row
    keys and ids. Version 0, which a build before migration 535 stores, names no version."""
    shadow = (
        "FROM loom.decision_reviews"
        f" WHERE org = {{org:String}} AND namespace = {{shadow:String}} AND {narrow}"
    )
    return f"""org = {{org:String}} AND {_KEY_NAMES} AND {where}
            AND (namespace != {{shadow:String}}
                OR (agent, user_id, session_id, memory_key, memory_id, reviewed_version) IN (
                SELECT agent, user_id, session_id, memory_key, memory_id, version
                FROM loom.memory_versions FINAL
                WHERE org = {{org:String}} AND namespace = {{shadow:String}} AND /*names*/
                  AND (agent, user_id, session_id, memory_key)
                      IN (SELECT agent, user_id, session_id, memory_key {shadow})
                  AND memory_id IN (SELECT memory_id {shadow})))"""


def _recorded(where: str, narrow: str) -> str:
    """Whether a row of `u` holds a review record `where` keeps under its own name that the
    page counts (`_counted`)."""
    return (
        "(row_namespace, mid) IN (SELECT namespace, toString(memory_id)"
        f" FROM loom.decision_reviews WHERE {_counted(where, narrow)})"
    )


# The decisions with a steward's request for evidence on record.
_NEEDS_EVIDENCE: Final = "action = 'needs_evidence'"
_EVIDENCE: Final = _recorded(_NEEDS_EVIDENCE, _NEEDS_EVIDENCE)
# A decision row whose people tags name the caller as its owner or decision maker, a
# `high` one too: the tags bound are those of the caller's own identity, never a value of
# the call, so the mark tells a caller only that a decision names them.
_TAGGED: Final = "hasAny(tags, {people_tags:Array(String)}) AS tagged"
# An edge whose outcome quote the caller said.
_SPOKE: Final = "hasAny(speaker_keys, {person_keys:Array(String)}) AS spoke"
# The decisions the caller confirmed or corrected and did not withdraw since: a superset,
# as a confirmation of an earlier text still counts here. The caller's records are counted
# once (`_counted`), each decision's confirmations against its withdraws.
_MINE: Final = "actor = {caller:String} AND action IN ('confirm', 'correct', 'withdraw')"
_CONFIRMED: Final = f"""(row_namespace, mid) IN (
              SELECT namespace, toString(memory_id) FROM (
                  SELECT namespace, memory_id,
                         groupArrayIf(review_id, action IN ('confirm', 'correct')) AS confirms,
                         groupArrayIf(withdraws, action = 'withdraw') AS taken
                  FROM loom.decision_reviews WHERE {_counted(_MINE, _MINE)}
                  GROUP BY namespace, memory_id)
              WHERE arrayExists(c -> NOT has(taken, c), confirms))"""
_AFTER: Final = (
    " AND (item_time < {ct:DateTime64(3, 'UTC')}"
    " OR (item_time = {ct:DateTime64(3, 'UTC')} AND (memory_key > {ck:String}"
    " OR (memory_key = {ck:String} AND mid > {cm:String}))))"
)
# `m` is a primary-key read: the ngram filter skips nothing and costs a check per key. An
# unmatched edge of `xk`'s outer join reads as empty columns.
_SETTINGS: Final = "SETTINGS ignore_data_skipping_indices = 'memory_key_ngram', join_use_nulls = 0"
_MARKED_AFTER: Final = (
    " AND (marked_at < {ct:DateTime64(3, 'UTC')}"
    " OR (marked_at = {ct:DateTime64(3, 'UTC')} AND mid > {ck:String}))"
)
# The people fields whose basis makes a lead (`review_state.LEAD_FIELDS`).
_LEAD_BASES: Final = ("decision_maker_basis", "owner_basis")
# The order that picks a key's live edge: one naming no proposal first, then the newest.
_EDGE_ORDER: Final = (
    f"memory_key, {not_proposal_sql('namespace = {ns:String}')} DESC,"
    " item_time DESC NULLS LAST, doc_namespace, source_uri"
)


def _strings(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _rank(column: str) -> str:
    """The place of the kind in `column` in REVIEW_KINDS, from 1."""
    return f"indexOf([{_strings(REVIEW_KINDS)[1:-1]}], {column})"


# Each kind of `x`: the identities of the decisions holding it in its window, and its
# time. A pending proposal by when it was said; a lead by its record's time; a version a
# narrowing stated again at every date, and so a departed owner's decision that is not
# `high`; a per-item decision whose owner its item's list does not admit, which the
# handler names by id (`unadmitted`), at every date. A kind read from a decision row names
# that row (`mid`), the one `xk` pairs it with, since the namespace and its derived shadow
# may each hold a live row of one identity; a kind read elsewhere names none ('') and
# pairs with each.
_X_ARMS: Final = {
    "proposed_revision": f"""SELECT agent, user_id, session_id, memory_key, '' AS mid,
           'proposed_revision' AS kind, max(said_at) AS at
    FROM loom.decision_proposals FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND state = 'pending'{_KEY_AT}
      AND {_WINDOW.format(at="said_at")}
    GROUP BY agent, user_id, session_id, memory_key""",
    "returned": f"""SELECT agent, user_id, session_id, memory_key, toString(memory_id) AS mid,
           'returned' AS kind, {SAID_AT} AS at
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND /*names*/{_KEY_AT}
      AND memory_type = 'decision' AND tombstoned_at IS NULL AND status = 'active'
      AND NOT (startsWith(verified_by, 'human:') AND {attested_sql()}) AND {SHARED_ROW_SQL}
      AND (agent, user_id, session_id, memory_key) IN (
          SELECT identity_agent, user_id, session_id, memory_key
          FROM loom.memory_records FINAL
          WHERE org = {{org:String}} AND /*names*/ AND schema_name = '{SCHEMA_NAME}'
            AND status = 'active' AND tombstoned_at IS NULL{_WRITER_HIDDEN}
            AND (identity_agent, user_id, session_id, memory_key, record_id)
                IN ({decision_rederivations.RETURNED_SQL})
      )""",
    "people_lead": f"""SELECT identity_agent AS agent, user_id, session_id, memory_key,
           '' AS mid, 'people_lead' AS kind, {SAID_AT} AS at
    FROM loom.memory_records FINAL
    WHERE org = {{org:String}} AND /*names*/ AND schema_name = '{SCHEMA_NAME}'{_KEY_AT}
      AND status = 'active' AND tombstoned_at IS NULL{_WRITER_HIDDEN}
      AND {_WINDOW.format(at=SAID_AT)}
      AND record_id IN (
          SELECT record_id FROM loom.memory_record_fields FINAL
          WHERE org = {{org:String}} AND namespace = {{ns:String}}
            AND schema_name = '{SCHEMA_NAME}' AND field_name IN {_strings(_LEAD_BASES)}
            AND value_string IN {_strings(UNCONFIRMED_BASES)} AND tombstoned_at IS NULL
      )""",
    "owner_inactive": f"""SELECT agent, user_id, session_id, memory_key,
           toString(memory_id) AS mid, 'owner_inactive' AS kind, {SAID_AT} AS at
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND /*names*/{_KEY_AT}
      AND /*owned*/""",
    "owner_unadmitted": f"""SELECT agent, user_id, session_id, memory_key,
           toString(memory_id) AS mid, 'owner_unadmitted' AS kind, {SAID_AT} AS at
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND /*names*/{_KEY_AT}
      AND memory_type = 'decision' AND tombstoned_at IS NULL AND status = 'active'
      AND {SHARED_ROW_SQL} AND toString(memory_id) IN {{unadmitted:Array(String)}}""",
}


@dataclass(frozen=True, slots=True)
class QueueFilters:
    """What S-Q1 selects. `kinds` are the review kinds listed; `origins` the decisions'
    origins, `recorded` among them for the decisions no document holds. `since` None
    lists every date; `needs_evidence` keeps only the decisions with a steward's request
    on record (a superset: the handler folds them)."""

    origins: tuple[str, ...]
    since: datetime | None
    kinds: tuple[str, ...]
    source: str = ""
    source_uri: str = ""
    memory_key: str = ""
    has_check_flags: bool | None = None
    needs_evidence: bool = False
    participant_mine: bool = False


class QueueKey(NamedTuple):
    """One decision of a page: its key, row id, the live edge the page names ('' for a
    recorded decision), the time it is ordered by (its first kind's), and its kinds in
    REVIEW_KINDS order."""

    memory_key: str
    memory_id: str
    doc_namespace: str
    source_uri: str
    origin: str
    item_time: datetime
    has_flags: bool
    # The caller took part in its item, its people tags name the caller, or the caller
    # confirmed it.
    caller_item: bool
    kinds: tuple[str, ...]
    agent: str  # the decision's writer


class KeyPage(NamedTuple):
    rows: list[QueueKey]  # at most limit + 1
    total: int
    participant_items: int


class MarkedKey(NamedTuple):
    memory_id: str
    marked_at: datetime  # its newest reject record's time


class MarkedPage(NamedTuple):
    rows: list[MarkedKey]  # at most limit + 1
    total: int


def _unconfirmed_ctes(f: QueueFilters, narrow: str) -> list[str]:
    """`n`, `e` and `m`: the live edges in the window, one per key (`_EDGE_ORDER`), and
    the unattested extractor rows they name, but a row its remaining sources are stating
    again (`_SETTLED`)."""
    key = _KEY if f.memory_key else _SETTLED
    return [
        f"""n AS (
    SELECT memory_key, doc_namespace, source_uri
    FROM loom.decision_sources
    WHERE {_LIVE_EDGES}{narrow}
)""",
        f"""e AS (
    SELECT memory_key, doc_namespace, source_uri, source_name, origin, item_time,
           check_flags != '[]' AS has_flags, {_SPOKE}
    FROM loom.decision_sources FINAL
    WHERE {_LIVE_EDGES}{narrow}
    ORDER BY {_EDGE_ORDER}
    LIMIT 1 BY memory_key
)""",
        f"""m AS (
    SELECT namespace, memory_key, toString(memory_id) AS mid,
           toDateTime64(ifNull(valid_at, created_at), 3, 'UTC') AS row_time, {_TAGGED}
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND /*names*/ AND {_EXTRACTOR}
      AND memory_key IN (SELECT memory_key FROM n){key}
      AND memory_type = 'decision' AND tombstoned_at IS NULL AND status = 'active'
      AND NOT (startsWith(verified_by, 'human:') AND {attested_sql()}) AND {SHARED_ROW_SQL}
)""",
    ]


def _other_ctes(f: QueueFilters, narrow: str, kinds: list[str]) -> list[str]:
    """`x`, `xe` and `xm`: the identities holding the other kinds, the live edge of each
    mined one (`_EDGE_ORDER`), and their decision rows. `x` reads its arms once, into one
    array: ClickHouse runs a WITH subquery again at each place that names it, and `xe`,
    `xm` and `xk` each name `x`, while it computes a scalar subquery once. A row its
    remaining sources are stating again is left out (`_SETTLED`)."""
    key = _KEY if f.memory_key else ""
    arms = "\n    UNION ALL\n    ".join(_X_ARMS[k].replace(_KEY_AT, key) for k in kinds)
    return [
        f"""x AS (
    SELECT t.1 AS agent, t.2 AS user_id, t.3 AS session_id, t.4 AS memory_key, t.5 AS mid,
           t.6 AS kind, t.7 AS at
    FROM (SELECT arrayJoin((
    SELECT groupArray((agent, user_id, session_id, memory_key, mid, kind, at)) FROM (
    {arms}
    )
    )) AS t)
)""",
        f"""xe AS (
    SELECT memory_key, doc_namespace, source_uri, source_name, origin,
           check_flags != '[]' AS has_flags, {_SPOKE}
    FROM loom.decision_sources FINAL
    WHERE {_LIVE}{narrow}
      AND memory_key IN (SELECT memory_key FROM x WHERE {_EXTRACTOR})
    ORDER BY {_EDGE_ORDER}
    LIMIT 1 BY memory_key
)""",
        f"""xm AS (
    SELECT namespace, memory_key, agent, user_id, session_id, toString(memory_id) AS mid,
           {_TAGGED}
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND /*names*/
      AND (agent, user_id, session_id, memory_key)
          IN (SELECT agent, user_id, session_id, memory_key FROM x){key or _SETTLED}
      AND memory_type = 'decision' AND tombstoned_at IS NULL AND status = 'active'
      AND {SHARED_ROW_SQL}
)""",
    ]


def _mine_cte(sources: list[str]) -> str:
    """`mine`: the documents of the namespace among `sources` whose recorded participant
    emails hold one of the caller's spellings, or whose participants' person keys one of
    their person keys."""
    uris = " UNION ALL ".join(
        f"SELECT source_uri FROM {s} WHERE doc_namespace = {{ns:String}}" for s in sources
    )
    return f"""mine AS (
    SELECT DISTINCT namespace, source_uri
    FROM loom.discussion_turns FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND source_uri IN ({uris})
      AND (hasAny(participant_emails, {{aliases:Array(String)}})
          OR hasAny(person_keys, {{person_keys:Array(String)}}))
)"""


_K: Final = f"""k AS (
    SELECT m.mid AS mid, m.namespace AS row_namespace, e.memory_key AS memory_key,
           '{EXTRACTOR_AGENT}' AS agent, e.doc_namespace AS doc_namespace,
           e.source_uri AS source_uri, e.source_name AS source_name, e.origin AS origin,
           ifNull(e.item_time, m.row_time) AS item_time, e.has_flags AS has_flags,
           ((e.doc_namespace, e.source_uri) IN (SELECT namespace, source_uri FROM mine)
               OR e.spoke OR m.tagged) AS caller_item,
           'unconfirmed' AS kind
    FROM e INNER JOIN m ON m.memory_key = e.memory_key
    WHERE ({{all:UInt8}} OR ifNull(e.item_time, m.row_time) >= {{since:DateTime64(3, 'UTC')}})
)"""
# A mined row of `x` takes its edge's origin and item, and one with no live edge of a
# listed origin is left out (its origin reads ''); any other is `recorded`, with no item.
_MINED_XM: Final = f"(xm.agent = '{EXTRACTOR_AGENT}' AND xm.user_id = '-' AND xm.session_id = '-')"
_XK: Final = f"""xk AS (
    SELECT xm.mid AS mid, xm.namespace AS row_namespace, xm.memory_key AS memory_key,
           xm.agent AS agent,
           if({_MINED_XM}, xe.doc_namespace, '') AS doc_namespace,
           if({_MINED_XM}, xe.source_uri, '') AS source_uri,
           if({_MINED_XM}, xe.source_name, '') AS source_name,
           if({_MINED_XM}, xe.origin, 'recorded') AS origin,
           x.at AS item_time, {_MINED_XM} AND xe.has_flags AS has_flags,
           ({_MINED_XM} AND ((xe.doc_namespace, xe.source_uri)
               IN (SELECT namespace, source_uri FROM mine) OR xe.spoke)
               OR xm.tagged) AS caller_item,
           x.kind AS kind
    FROM x
    INNER JOIN xm ON xm.memory_key = x.memory_key AND xm.agent = x.agent
        AND xm.user_id = x.user_id AND xm.session_id = x.session_id
    LEFT JOIN xe ON xe.memory_key = xm.memory_key
    WHERE (x.mid = '' OR x.mid = xm.mid)
      AND if({_MINED_XM}, xe.origin, 'recorded') IN {{origins:Array(String)}}
)"""


def _g(*, confirmed: bool, evidence: bool) -> str:
    """`g`: each decision once, its kinds in REVIEW_KINDS order and its first kind's row;
    with `confirmed`, a decision the caller confirmed counts as theirs, and with
    `evidence`, whether a steward asked for its evidence. Each record counts for the row
    stored under its name (`_recorded`)."""
    rank = _rank("kind")
    mine = f"max(caller_item) OR max({_CONFIRMED})" if confirmed else "max(caller_item)"
    asked = f",\n           max({_EVIDENCE}) AS evidence" if evidence else ""
    return f"""g AS (
    SELECT mid, memory_key, agent,
           argMin(doc_namespace, {rank}) AS doc_namespace,
           argMin(source_uri, {rank}) AS source_uri,
           argMin(source_name, {rank}) AS source_name,
           argMin(origin, {rank}) AS origin,
           argMin(item_time, {rank}) AS item_time,
           max(has_flags) AS has_flags,
           {mine} AS caller_item,
           arraySort(t -> {_rank("t")}, groupUniqArray(kind)) AS kinds{asked}
    FROM u
    GROUP BY mid, memory_key, agent
)"""


def queue_keys_sql(
    f: QueueFilters,
    names: str,
    key_names: str,
    *,
    after: bool,
    params: dict[str, Any] | None = None,
    owner_tags: Sequence[str] = (),
    writer_term: str = "",
) -> str:
    """S-Q1 for `f`, over the decision rows and records the namespace condition `names`
    keeps and the review records of the names `key_names` holds (`label_scope.key_sql`), each
    record counted for the row stored under its name, with the cursor condition when
    `after`, and for the `owner_inactive` kind the
    open decisions whose tags hold one of `owner_tags`, the departed owners' (none matches
    no decision), bound in `params`, none of them `high`: the kind tells its reader that
    a decision's owner left, and a review queue row serves no people of a `high`
    decision. The `owner_unadmitted` kind lists the decisions whose ids `params` binds as
    `unadmitted`. The decisions the caller confirmed are theirs when `params` names a
    caller. `writer_term`, the request's `writer_hidden` term ('' for none), leaves out of
    the `returned` and `people_lead` kinds an active record whose writer's memory row the
    request does not read."""
    params = {} if params is None else params
    narrow = (_URI if f.source_uri else "") + (_KEY if f.memory_key else "")
    flags = {None: "", True: " AND has_flags", False: " AND NOT has_flags"}
    wide = (
        (_SOURCE if f.source else "")
        + flags[f.has_check_flags]
        + (" AND evidence" if f.needs_evidence else "")
        + (" AND caller_item" if f.participant_mine else "")
    )
    unconfirmed = "unconfirmed" in f.kinds
    others = [k for k in REVIEW_KINDS if k in f.kinds and k != "unconfirmed"]
    ctes: list[str] = []
    sources: list[str] = []
    arms: list[str] = []
    if unconfirmed:
        ctes += _unconfirmed_ctes(f, narrow)
        sources.append("n")
    if others:
        ctes += _other_ctes(f, narrow, others)
        sources.append("xe")
    ctes.append(_mine_cte(sources))
    if unconfirmed:
        ctes.append(_K)
        arms.append("SELECT * FROM k")
    if others:
        ctes.append(_XK)
        arms.append("SELECT * FROM xk")
    ctes.append("u AS (\n    " + "\n    UNION ALL\n    ".join(arms) + "\n)")
    ctes.append(_g(confirmed="caller" in params, evidence=f.needs_evidence))
    if "owner_inactive" in others:
        owned = open_owned_sql(params, owner_tags, with_high=False)
        ctes = [c.replace("/*owned*/", owned) for c in ctes]
    columns = "memory_key, mid, agent, doc_namespace, source_uri, origin, item_time, has_flags"
    sql = f"""WITH {",\n".join(ctes)}
SELECT {columns}, caller_item, kinds,
       count() OVER () AS total, countIf(caller_item) OVER () AS participant_items
FROM g
WHERE 1{wide}
QUALIFY 1{_AFTER if after else ""}
ORDER BY item_time DESC, memory_key ASC, mid ASC
LIMIT {{limit_plus_one:UInt32}}
{_SETTINGS}"""
    hidden = f" AND {writer_term}" if writer_term else ""
    return (
        sql.replace(_WRITER_HIDDEN, hidden)
        .replace("/*names*/", names)
        .replace(_KEY_NAMES, key_names)
    )


def queue_keys_params(
    org: str,
    namespace: str,
    f: QueueFilters,
    *,
    aliases: tuple[str, ...],
    caller: str,
    after: tuple[datetime, str, str] | None,
    limit: int,
    person_keys: Collection[str] = (),
    people_tags: Sequence[str] = (),
) -> dict[str, Any]:
    """S-Q1's parameters but the departed owners' tags, which `queue_keys_sql` binds. With
    no aliases `[""]`, which no recorded email equals, and with no person keys or people
    tags `[""]`, which no participant, speaker or row carries; the caller, whose
    confirmations make a decision theirs, only when one is given."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "shadow": shadow_of(namespace),
        "privacy": list(PRIVACY_CAUSES),
        "origins": list(f.origins),
        "all": 1 if f.since is None else 0,
        "since": f.since or datetime(1970, 1, 1),
        "aliases": list(aliases) or [""],
        "person_keys": sorted(person_keys) or [""],
        "people_tags": list(people_tags) or [""],
        "limit_plus_one": limit + 1,
    }
    if caller:
        params["caller"] = caller
    if f.source_uri:
        params["source_uri"] = f.source_uri
    if f.memory_key:
        params["memory_key"] = f.memory_key
    if f.source:
        params["source"] = f.source
    if after is not None:
        params["ct"], params["ck"], params["cm"] = after
    return params


async def queue_keys(
    org: str,
    namespace: str,
    f: QueueFilters,
    *,
    aliases: tuple[str, ...],
    caller: str = "",
    after: tuple[datetime, str, str] | None,
    limit: int,
    owner_tags: tuple[str, ...] = (),
    person_keys: Collection[str] = (),
    people_tags: tuple[str, ...] = (),
    unadmitted: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> KeyPage:
    """One page of S-Q1, newest first, after the `(item_time, memory_key, memory_id)`
    position `after`; the counts cover every page. A page with no row counts nothing:
    rerun with no cursor and `limit` 0 for the counts alone. `aliases` and `person_keys`
    (whose items), `people_tags` (whose owned or decided decisions) and `caller` (whose
    confirmations, '' for no caller) are what `participant_mine` keeps; `owner_tags` the
    departed owners' tags the `owner_inactive` kind matches, and `unadmitted` the ids of
    the decisions the `owner_unadmitted` kind lists. The statement applies the request's
    label scope after it reads, so the request's store figures are held back under that
    scope before it (`request_work.decided_scope`)."""
    params = queue_keys_params(
        org,
        namespace,
        f,
        aliases=aliases,
        caller=caller,
        after=after,
        limit=limit,
        person_keys=person_keys,
        people_tags=people_tags,
    )
    if "owner_unadmitted" in f.kinds:
        params["unadmitted"] = list(unadmitted) or [""]
    scope = await request_work.decided_scope(org, [namespace])
    names = label_scope.namespaces_sql(scope, params)
    key_names = label_scope.key_sql(scope, params)
    # The writers' rows of the records the page reads, at its one key when it names one.
    at_key = ("memory_key = {memory_key:String}",) if f.memory_key else ()
    sql = queue_keys_sql(
        f,
        names,
        key_names,
        after=after is not None,
        params=params,
        owner_tags=owner_tags,
        writer_term=writer_hidden(scope, params, keyed=False, row_terms=at_key),
    )
    rows = await (ch or _default_client()).query_all(sql, params)
    keys = [
        QueueKey(
            memory_key=str(r["memory_key"]),
            memory_id=str(r["mid"]),
            doc_namespace=str(r["doc_namespace"]),
            source_uri=str(r["source_uri"]),
            origin=str(r["origin"]),
            item_time=r["item_time"],
            has_flags=bool(r["has_flags"]),
            caller_item=bool(r["caller_item"]),
            kinds=tuple(str(k) for k in r["kinds"]),
            agent=str(r["agent"]),
        )
        for r in rows
    ]
    first = rows[0] if rows else {}
    return KeyPage(keys, int(first.get("total") or 0), int(first.get("participant_items") or 0))


def marked_keys_sql(
    names: str, key_names: str, *, memory_key: bool, after: bool, mirrored: bool
) -> str:
    """S-Q2: the decisions with a reject record under the names `key_names` holds (the
    namespace and the derived shadow the request reads, `label_scope.key_sql`), one of the
    shadow only where made on a version of its row `names` reads (`_counted`), whose
    rejected shared row the namespace condition `names` keeps under the record's name and
    identity, newest mark first, but those whose remaining sources are stating a version
    again (`_SETTLED`) unless the `memory_key` filter names one. A record pairs with the
    row of its own name, identity and id, so no other row of that id (a person's kept
    version, which `SHARED_ROW_SQL` leaves out) lends it a mark. The rows are read by the
    names and identities the records name, a prefix of `loom.memory`'s sort key. With
    `mirrored`, `loom.memory` is a copy of the Postgres authority's heads that can lag
    them, so a record pairs with its row whatever status the copy holds, and the handler's
    read of the heads decides `rejected`. A superset: a withdrawn mark is dropped by the
    handler."""
    key = _KEY if memory_key else _SETTLED
    rejected = "" if mirrored else " AND status = 'rejected'"
    reject = "action = 'reject'"
    rejects = f"org = {{org:String}} AND {key_names} AND {reject}"
    counted = _counted(reject, reject).replace("/*names*/", names).replace(_KEY_NAMES, key_names)
    return f"""SELECT toString(memory_id) AS mid, max(at) AS marked_at,
       count() OVER () AS total
FROM loom.decision_reviews
WHERE {counted}{key}
  AND (namespace, memory_id, agent, user_id, session_id, memory_key) IN (
      SELECT namespace, memory_id, agent, user_id, session_id, memory_key
      FROM loom.memory FINAL
      WHERE org = {{org:String}} AND {names}
        AND (namespace, agent, user_id, session_id, memory_key)
            IN (SELECT namespace, agent, user_id, session_id, memory_key
                FROM loom.decision_reviews WHERE {rejects})
        AND memory_type = 'decision' AND tombstoned_at IS NULL{rejected}
        AND {SHARED_ROW_SQL}
  )
GROUP BY memory_id
QUALIFY 1{_MARKED_AFTER if after else ""}
ORDER BY marked_at DESC, mid ASC
LIMIT {{limit_plus_one:UInt32}}"""


async def marked_keys(
    org: str,
    namespace: str,
    *,
    memory_key: str,
    after: tuple[datetime, str] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> MarkedPage:
    """One page of S-Q2 after the `(marked_at, mid)` position `after`; `total` covers
    every page, and a page with no row counts nothing. Under the Postgres memory authority
    the statement reads no status of `loom.memory`, a copy that can lag the heads
    (`mirrored`). The request's store figures are held back under its label scope before
    the statement, as for S-Q1."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "shadow": shadow_of(namespace),
        "limit_plus_one": limit + 1,
    }
    if memory_key:
        params["memory_key"] = memory_key
    if after is not None:
        params["ct"], params["ck"] = after
    names, key_names = await request_work.decided_terms(params, org=org, targets=[namespace])
    sql = marked_keys_sql(
        names,
        key_names,
        memory_key=bool(memory_key),
        after=after is not None,
        mirrored=pg.enabled(),
    )
    rows = await (ch or _default_client()).query_all(sql, params)
    marked = [MarkedKey(str(r["mid"]), r["marked_at"]) for r in rows]
    return MarkedPage(marked, int(rows[0]["total"]) if rows else 0)


__all__ = [
    "KeyPage",
    "MarkedKey",
    "MarkedPage",
    "QueueFilters",
    "QueueKey",
    "marked_keys",
    "marked_keys_sql",
    "queue_keys",
    "queue_keys_params",
    "queue_keys_sql",
]
