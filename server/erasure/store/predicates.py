"""The scope predicates the erasure steps and the residue census share.

A step and the census count of the same table read one predicate here, so the
census can never count rows the step's scope did not reach. The user scope
reaches tables without a user_id column through the subject's memory keys,
tombstoned rows included: the memory step runs first and these must follow it,
not escape it.

A predicate that holds a subquery is for reads only: ClickHouse refuses a mutation
with a subquery on a replicated table. Its step reads the subquery
(`scope_reads`) and mutates by the bound form beside it.
"""

from __future__ import annotations

import functools
import json
import re
import sys
from collections.abc import Iterable, Sequence
from typing import Any

from server.core.ch_params import folded_names, spelled
from server.core.label_scope import WRITER_IDENTITY_PATTERN
from server.core.naming import SHADOW_SUFFIX, target_sql
from server.core.pg_registry import folded
from server.core.principals import HUMAN_PREFIX, PROCESS_PREFIX, SERVICE_ACCOUNT, UNMAPPED, USER
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.erasure.domain.scopes import (
    ERASED,
    MEMORY_ACTS,
    PERSON_COLUMNS,
    SESSION_NAMESPACE_COLUMNS,
    SESSION_SHADOW_ONLY_TABLES,
    SESSION_SHADOW_TABLES,
    session_columns,
)
from server.knowledge.domain.addresses import key, person_address
from server.knowledge.domain.item_links import person_asserter
from server.memory.domain.curator import REPORT_SOURCE_PREFIX
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.domain.delete_marks import MOVE_MARK, PROVEN_TRACE
from server.memory.domain.entity_kinds import PERSON_KEYS_SQL, USER_RECORD_SQL
from server.memory.domain.memory_types import PROVEN_QUERY
from server.memory.domain.run_reads import BEGIN, INCOMPLETE, ITEM, ITEM_INCOMPLETE, PARENT
from server.memory.domain.set_chunk_session import CAPTURE_SOURCE
from server.memory.domain.trust import ACTOR_SUBJECT, PRINCIPAL_KINDS, fold_principal, names_user
from server.tasks.domain.questions import KEPT_FOR, PRIVATE_ANSWER, QUESTION_KIND
from server.tasks.domain.reminders import REMINDER_KIND

NS_EQ = "namespace = {ns:String}"
NS_IN = "namespace IN {ns:Array(String)}"
# A label's item of a mirror namespace (`loom.label_item_sets`): the namespace is the
# item's mirror. A namespace list rewrites it to `IN` as NS_EQ (`ns_list_predicate`).
MIRROR_NS_EQ = "mirror = {ns:String}"
MIRROR_NS_IN = "mirror IN {ns:Array(String)}"
# The clusters of a derived shadow the scope names, which its target holds as its
# centroids of the scope `derived` (`vector_ivf_maintenance.drop_shadow_clusters`). Any
# other name is its own target, whose rows NS_EQ holds already. A namespace list
# rewrites it to `IN` as NS_EQ (`ns_list_predicate`).
SHADOW_CLUSTERS_EQ = f"scope = '{DERIVED_SCOPE}' AND namespace = {target_sql('{ns:String}')}"
SHADOW_CLUSTERS_IN = (
    f"scope = '{DERIVED_SCOPE}' AND namespace IN "
    f"arrayMap(n -> {target_sql('n')}, {{ns:Array(String)}})"
)
# The scope's rows of `loom.vector_centroids`: its namespaces' and its shadows' clusters.
CENTROIDS_NS_EQ = f"({NS_EQ} OR {SHADOW_CLUSTERS_EQ})"


def table_session_pred(table: str) -> str:
    """One session's rows of `table`: those that name the session in one of the columns
    `scopes.session_columns` names, in the namespace `scopes.SESSION_NAMESPACE_COLUMNS`
    names, in its derived shadow too for a table of `scopes.SESSION_SHADOW_TABLES`, and
    in the shadow alone for one of `scopes.SESSION_SHADOW_ONLY_TABLES`, a capture's
    raw-turn chunks there: a long value's chunks carry its key's session and source."""
    columns = session_columns(table)
    named = " OR ".join(f"{column} = {{sid:String}}" for column in columns)
    match = named if len(columns) == 1 else f"({named})"
    ns_column = SESSION_NAMESPACE_COLUMNS.get(table, "namespace")
    shadow = f"concat({{ns:String}}, '{SHADOW_SUFFIX}')"
    if table in SESSION_SHADOW_TABLES:
        where = f"{ns_column} IN ({{ns:String}}, {shadow})"
    elif table in SESSION_SHADOW_ONLY_TABLES:
        where = f"{ns_column} = {shadow} AND startsWith(source_url, '{CAPTURE_SOURCE}')"
    else:
        where = f"{ns_column} = {{ns:String}}"
    return f"{where} AND {match}"


# One session's turns in a conversation graph table or its staging table: an index row of
# a turn holds no session column, and its key leads with the turn's thread id, the
# session's, as the upper-case hex of its bytes (`classes.item_key`).
SESSION_TURN_COPIES = (
    f"{NS_EQ} AND base = 'conversation_embeddings' "
    "AND startsWith(item_key, concat(hex({sid:String}), '.'))"
)

ORG_NS = "org = {org:String} AND namespace = {ns:String}"
# Every row a user wrote in the org, whatever the namespace (the knowledge plane).
ORG_UID = "org = {org:String} AND user_id = {uid:String}"


# A user's memory keys, namespace-qualified. The extractor mints generic keys
# — `user_employer`, `user_city` — so the same key names different users'
# facts in different namespaces; matching on `memory_key` alone would erase
# another tenant's link rows in every namespace that shares the key. Every
# link table carries the namespace, so the pair is the identity.
USER_KEYS_SUBQ = (
    "(SELECT namespace, memory_key FROM loom.memory "
    "WHERE org = {org:String} AND user_id = {uid:String})"
)
USER_PARENT_KEYS = f"(namespace, memory_key) IN {USER_KEYS_SUBQ}"
PARENT_KEYS_IN = "(namespace, memory_key) IN {keys:Array(Tuple(String, String))}"
# The same pairs under their names' targets: a labelled row is stored in its target's
# derived shadow, so a key is the user's under the target whichever of the two names holds
# the user's row. `TARGET_KEYS_PARAM` binds what this reads (`scope_reads.under_targets`).
USER_TARGET_KEYS_SUBQ = (
    f"(SELECT {target_sql()}, memory_key FROM loom.memory "
    "WHERE org = {org:String} AND user_id = {uid:String})"
)
TARGET_KEYS_PARAM = "{target_keys:Array(Tuple(String, String))}"


def _under_target(key_column: str, keys: str) -> str:
    """A row whose `(namespace, key_column)` pair, its name taken to its target, is in
    `keys`, pairs under their targets (`USER_TARGET_KEYS_SUBQ`, `TARGET_KEYS_PARAM`): a
    chunk or link of a derived shadow can name a key whose row its target holds, and one of
    the target a key whose row is stored in the shadow."""
    return f"({target_sql()}, {key_column}) IN {keys}"


# A user-bound restore can carry links to keys the target has never held.
def chunk_source_user(keys: str) -> str:
    """The chunk links of a user: those a restore bound to the user, and an unbound one of
    a key in `keys`, the user's `(namespace, memory_key)` pairs under their targets
    (`_under_target`)."""
    parents = _under_target("memory_key", keys)
    return f"(import_user_id = {{uid:String}} OR (import_user_id = '' AND {parents}))"


# loom.memory_chunks names its parent `parent_memory_key`; same pair, same
# reason. A chunk carries its writer's `user_id`, which reaches the chunks no
# parent key names (a conversation's transcript chunks). Users of one namespace
# share extractor keys, so the pair reaches only the chunks stamped with no user
# ('-'): a legacy chunk of the user's memory can carry '-', and the write path
# retires those as the writer's own too (`set_chunks._key_chunks`). Another
# user's chunks of the key stay. The pair is matched under its target
# (`_under_target`): a no-user chunk stored in a derived shadow (an import's or a
# capture's under a label) names a key whose row its target can hold, and one of
# the target a key whose row a label stored in the shadow.
USER_CHUNKS = (
    "(user_id = {uid:String} OR (user_id = '-' AND "
    f"{_under_target('parent_memory_key', USER_TARGET_KEYS_SUBQ)}))"
)
CHUNK_KEYS_IN = (
    "(user_id = {uid:String} OR (user_id = '-' AND "
    f"{_under_target('parent_memory_key', TARGET_KEYS_PARAM)}))"
)
USER_RECORDS_SUBQ = (
    "(SELECT record_id FROM loom.memory_records "
    "WHERE org = {org:String} AND user_id = {uid:String})"
)
USER_RECORD_IDS = f"record_id IN {USER_RECORDS_SUBQ}"
RECORD_IDS_IN = "record_id IN {ids:Array(UUID)}"
# memory_record_conflicts has no record_id: it pairs a prior and an incoming
# record. A conflict belongs to the user when either side
# does. The table has no `record_id` column to filter on.
USER_CONFLICT_RECORD_IDS = (
    f"(prior_record_id IN {USER_RECORDS_SUBQ} OR incoming_record_id IN {USER_RECORDS_SUBQ})"
)
CONFLICT_RECORD_IDS_IN = (
    "(prior_record_id IN {ids:Array(UUID)} OR incoming_record_id IN {ids:Array(UUID)})"
)


# The user scope reaches the derived tables that carry no user_id
# column through a parent-key predicate, as for the graph links. A cached
# answer or a precedent quotes the memories of its window; `window_keys`
# names them. The subject's keys are read from loom.memory with
# tombstoned rows included — memory.tombstone runs first and these steps
# must follow it, not escape it. The match is by key within the org, not by
# (namespace, key): an ask under `all_mine` renders memories from several
# namespaces into one row whose `namespace` is the request's, and deleting a
# cached answer or a precedent that shares a key spelling with the subject's
# costs one provider call, never a row of anyone's memory — the key-only match
# refused for link rows is the safe direction here.
# ---------------------------------------------------------------------------
USER_KEY_LIST = (
    "(SELECT groupUniqArray(memory_key) FROM loom.memory "
    "WHERE org = {org:String} AND user_id = {uid:String})"
)
# A summary built from the user's rows, under any identity: tagged `src:<key>` with a key
# the user wrote in the summary's own namespace (a copy into another namespace keeps the
# tags and is not the user's there), on each version. `hasAny(tags, src)` is there for
# the skip index; the pairs decide. `USER_SUMMARIES` is the read form.
CONSOLIDATED_IN = (
    "has(tags, 'consolidated') AND hasAny(tags, {src:Array(String)}) "
    "AND hasAny(arrayMap(t -> (namespace, t), tags), {pairs:Array(Tuple(String, String))})"
)
_USER_SRC_PAIRS = (
    "(SELECT groupUniqArray((toString(namespace), concat('src:', memory_key))) "
    "FROM loom.memory WHERE org = {org:String} AND user_id = {uid:String})"
)
USER_SUMMARIES = (
    "has(tags, 'consolidated') AND "
    f"hasAny(arrayMap(t -> (toString(namespace), t), tags), {_USER_SRC_PAIRS})"
)
# The summaries built from the user's memories, from the current rows and the history: a
# summary rebuilt without the user keeps under its key what its old text gave it, and
# only the history names it, whether or not `loom.memory` has merged its old version away.
_SUMMARY_COLUMNS = "namespace, agent, user_id, session_id, memory_key, memory_id, tags"
SUMMARY_ROWS_FROM = (
    f"FROM (SELECT {_SUMMARY_COLUMNS} FROM loom.memory FINAL WHERE org = {{org:String}} "
    f"UNION ALL SELECT {_SUMMARY_COLUMNS} FROM loom.memory_versions "
    f"WHERE org = {{org:String}}) WHERE {USER_SUMMARIES}"
)
# A cached answer or a precedent that quoted such a summary quoted the user; the cache
# steps run while the history still names a rebuilt one.
USER_SUMMARY_KEY_LIST = f"(SELECT groupUniqArray(memory_key) {SUMMARY_ROWS_FROM})"
USER_QUOTED_KEY_LIST = f"arrayConcat({USER_KEY_LIST}, {USER_SUMMARY_KEY_LIST})"
# A window lists a current-state observation of a memory under `observation:<key>`: a
# cached answer or a precedent that lists that form of a quoted key quoted the user too.
USER_LISTED_KEY_LIST = (
    f"arrayFlatten(arrayMap(k -> [k, concat('observation:', k)], {USER_QUOTED_KEY_LIST}))"
)
# What was derived from a summary is the user's too: chunks and entity vectors by its
# agent, user and key (neither carries the memory's session), row links by (namespace,
# id), key links by (namespace, key) through `PARENT_KEYS_IN`.
_USER_SUMMARY_KEYS_SUBQ = f"(SELECT toString(namespace), memory_key {SUMMARY_ROWS_FROM})"
_USER_SUMMARY_IDENTITIES = (
    f"(SELECT toString(namespace), agent, user_id, memory_key {SUMMARY_ROWS_FROM})"
)
_IDENTITIES = "{rows:Array(Tuple(String, String, String, String))}"
# a legacy '-' chunk at a summary's key is the summary's too, as for the user's own keys
USER_SUMMARY_CHUNKS = (
    "(namespace, agent, user_id, parent_memory_key) IN "
    f"(SELECT toString(namespace), agent, arrayJoin([user_id, '-']), memory_key "
    f"{SUMMARY_ROWS_FROM})"
)
SUMMARY_CHUNKS_IN = f"(namespace, agent, user_id, parent_memory_key) IN {_IDENTITIES}"
USER_SUMMARY_VECTORS = f"(namespace, agent, user_id, memory_key) IN {_USER_SUMMARY_IDENTITIES}"
SUMMARY_VECTORS_IN = f"(namespace, agent, user_id, memory_key) IN {_IDENTITIES}"
USER_SUMMARY_IDS = (
    f"(namespace, memory_id) IN (SELECT toString(namespace), memory_id {SUMMARY_ROWS_FROM})"
)
SUMMARY_IDS_IN = "(namespace, memory_id) IN {ids:Array(Tuple(String, UUID))}"
USER_GRAPH_KEYS = (
    f"((namespace, memory_key) IN {USER_KEYS_SUBQ} "
    f"OR (namespace, memory_key) IN {_USER_SUMMARY_KEYS_SUBQ})"
)
USER_WINDOW_KEYS = f"hasAny(window_keys, {USER_LISTED_KEY_LIST})"
USER_PRECEDENT_KEYS = f"hasAny(arrayConcat(window_keys, cited_keys), {USER_LISTED_KEY_LIST})"
WINDOW_KEYS_IN = "hasAny(window_keys, {keys:Array(String)})"
PRECEDENT_KEYS_IN = "hasAny(arrayConcat(window_keys, cited_keys), {keys:Array(String)})"
# A cached response that lists no key names no user: the step deletes every one of
# the org, after those it deletes by key.
NO_WINDOW_KEYS = "empty(window_keys)"
# What a census counts of them: the ones stored up to the second the erasure was
# recorded in, as for `CODE_CALLER_UP_TO`. The step deletes every one it finds; other
# callers store more behind it, and those must not fail the census.
NO_WINDOW_KEYS_UP_TO = f"({NO_WINDOW_KEYS} AND created_at <= {{recorded_at:DateTime}})"
USER_CACHE_ROWS = f"({USER_WINDOW_KEYS} OR {NO_WINDOW_KEYS_UP_TO})"
# A cached code.ask answer names the memory it quoted (`memory_namespace`, `memory_keys`);
# MEMORY_NS_EQ contains NS_EQ, so a namespace list rewrites it to `IN` the same way.
MEMORY_NS_EQ = "memory_namespace = {ns:String}"
# A cached code.ask answer belongs to an erased namespace when it was asked in it (its
# text quotes that repository's code) or when it quoted that namespace's memories.
ANSWER_NS_EQ = f"({NS_EQ} OR {MEMORY_NS_EQ})"
# A copy rule belongs to an erased namespace when it is stored in it or reads from it: a
# rule left behind would name a source that is gone. FROM_NS_EQ contains NS_EQ, so a
# namespace list rewrites it to `IN` the same way.
FROM_NS_EQ = "from_namespace = {ns:String}"
COPY_RULE_NS_EQ = f"({NS_EQ} OR {FROM_NS_EQ})"
# A lineage edge of a mined decision holds document text: its quotes, check flags and
# section, and the speaker of its outcome quote with the speaker's person keys
# (loom.decision_sources).
EDGE_TEXT = (
    "(quotes != '[]' OR check_flags != '[]' OR section != ''"
    " OR speaker != '' OR notEmpty(speaker_keys))"
)
# An edge belongs to an erased namespace when its decision is there, or when it holds text
# of the namespace's documents. EDGE_NS_EQ contains NS_EQ, so a namespace list rewrites it
# to `IN` the same way.
EDGE_NS_EQ = f"({NS_EQ} OR (doc_namespace = {{ns:String}} AND {EDGE_TEXT}))"
USER_DOCS_SUBQ = (
    "(SELECT namespace, source_uri FROM loom.documents "
    "WHERE org = {org:String} AND user_id = {uid:String})"
)
# An edge holds a user's words when it quotes a document the user wrote. `doc_user_id`
# finds it after the documents step deleted the user's documents; USER_DOCS_SUBQ reads
# every version (no FINAL) while they exist, so a document the user wrote and another
# writer replaced, or an edge written before `doc_user_id` was known, still counts.
USER_DOC_EDGE_MATCH = (
    f"(doc_user_id = {{uid:String}} OR (doc_namespace, source_uri) IN {USER_DOCS_SUBQ})"
)
USER_DOC_EDGES = f"({EDGE_TEXT} AND {USER_DOC_EDGE_MATCH})"
# A decision proposal belongs to an erased namespace when its decision is there or it
# quotes the namespace's documents, and to an erased user when it quotes a document the
# user wrote (USER_DOC_EDGE_MATCH). PROPOSAL_NS_EQ contains NS_EQ, so a namespace list
# rewrites it to `IN` the same way.
PROPOSAL_NS_EQ = f"({NS_EQ} OR doc_namespace = {{ns:String}})"
USER_MEMORY_KEYS = f"hasAny(memory_keys, {USER_QUOTED_KEY_LIST})"
MEMORY_KEYS_IN = "hasAny(memory_keys, {keys:Array(String)})"
# A community row names an entity (and a label — the highest-degree member of
# its community, another entity name). The entity belongs to the user when
# every memory linking it in the co-occurrence graph is the user's (or a summary of
# theirs) and at least one is — the exclusive-ownership rule, read from the edge link
# table before the links go. A row whose LABEL is such an entity goes too: the label
# text is the residue, and the communities worker relabels on its next pass from the
# edges that remain.
USER_COMMUNITY_ENTITIES = (
    "(SELECT namespace, entity FROM ("
    "SELECT namespace, entity_a AS entity, memory_key FROM loom.entity_edge_memories FINAL "
    "WHERE org = {org:String} "
    "UNION ALL "
    "SELECT namespace, entity_b AS entity, memory_key FROM loom.entity_edge_memories FINAL "
    "WHERE org = {org:String}) "
    "GROUP BY namespace, entity "
    f"HAVING countIf({USER_GRAPH_KEYS}) > 0 AND countIf(NOT {USER_GRAPH_KEYS}) = 0)"
)
USER_COMMUNITY_ROWS = (
    f"((namespace, entity) IN {USER_COMMUNITY_ENTITIES} "
    f"OR (namespace, label) IN {USER_COMMUNITY_ENTITIES})"
)
# The entities by `cityHash64(namespace, entity)`: a stored name can outgrow a form field.
COMMUNITY_ROWS_IN = (
    "(cityHash64(namespace, entity) IN {entities:Array(UInt64)} "
    "OR cityHash64(namespace, label) IN {entities:Array(UInt64)})"
)


# The user-scope predicate of a table with a user_id column.
UID = "user_id = {uid:String}"
# By the user step that deletes them, the rows a window lists under a key of their own:
# (table, key, predicate). The key is the one a window lists a row of the table under,
# as its leg builds it; the predicate is the one the census counts the table with.
USER_HIT_KEYS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "memory_chunks.tombstone": (
        (
            "loom.memory_chunks",
            "concat('chunk:', session_id, ':', toString(chunk_index))",
            f"({USER_CHUNKS} OR {USER_SUMMARY_CHUNKS})",
        ),
    ),
    "summaries.tombstone": (
        ("loom.session_summaries", "concat('summary:', session_id)", UID),
        ("loom.entity_summaries", "concat('entity_summary:', entity)", UID),
    ),
    # a record with a memory is listed under the memory's key
    "records.tombstone": (
        (
            "loom.memory_records",
            "if(memory_key = '', concat('record:', if(schema_name = '', 'record', "
            "toString(schema_name)), ':', toString(record_id)), memory_key)",
            UID,
        ),
    ),
}
# Under the Postgres authority, the message keys a user erasure took from the heads
# (`steps_pg.erased_messages`): the rows of the keys the user saved or claimed, whatever
# user they name; their embeddings, keyed without the agent; and the unowned rows of the
# keys the user released, up to each release, which the removing unsave had deleted.
_MESSAGE_KEY = "(namespace, thread_id, agent, msg_id)"
ERASED_SAVED = f"{_MESSAGE_KEY} IN {{saved:Array(Tuple(String, String, String, String))}}"
ERASED_SAVED_EMBEDDINGS = (
    "(namespace, thread_id, msg_id) IN {saved3:Array(Tuple(String, String, String))}"
)
_RELEASED = "{released:Array(Tuple(String, String, String, String))}"
ERASED_RELEASED = (
    f"{_MESSAGE_KEY} IN {_RELEASED} AND user_id IN ('-', '') "
    "AND ts <= arrayElement({released_ts:Array(DateTime64(3, 'UTC'))}, "
    f"indexOf({_RELEASED}, {_MESSAGE_KEY}))"
)
# The namespaces where a search row of the user is still live at its latest version: their
# spelling roll-up (`loom.memory_spelling_freq`, no user axis) may still count it.
# `memory.retire` rebuilds them after the user's search rows are deleted, and owns both such
# a row and these counts, so a census that finds one reruns that step alone.
USER_LIVE_SEARCH_NAMESPACES = (
    "namespace IN (SELECT namespace FROM loom.memory_embeddings FINAL "
    f"WHERE org = {{org:String}} AND {UID} AND tombstoned_at IS NULL)"
)
# A shared row promoted from one of the user's memories: an entry of
# `promoted_from` (`org/namespace/agent/user_id/session_id/memory_key`) whose
# fourth segment is the user.
PROMOTED_FROM_USER = "arrayExists(x -> splitByChar('/', x)[4] = {uid:String}, promoted_from)"
# A shared row promoted from a summary built from the user's memories: an entry of
# `promoted_from` that is the summary's whole source, which names the summary's identity
# and not the user. The read form of the sources a step binds
# (`scope_reads.user_summary_rows`).
PROMOTED_FROM_USER_SUMMARY = (
    "hasAny(promoted_from, (SELECT groupUniqArray(concat({org:String}, '/', "
    "toString(namespace), '/', agent, '/', user_id, '/', session_id, '/', memory_key)) "
    f"{SUMMARY_ROWS_FROM}))"
)
# A shared copy of the user: promoted from one of their memories or from a summary of them.
USER_PROMOTED = f"({PROMOTED_FROM_USER} OR {PROMOTED_FROM_USER_SUMMARY})"
# The search rows of those copies, by the copy's (namespace, key): the read form of what
# `delete_shared_embeddings_by_user` binds.
USER_SHARED_COPY_ROWS = (
    "(scope = 'shared' AND (namespace, memory_key) IN (SELECT namespace, memory_key "
    f"FROM loom.shared FINAL WHERE org = {{org:String}} AND {USER_PROMOTED}))"
)
# A version of a shared copy that a re-verify of a completed erasure counts and deletes
# from the history of shared copies: one stamped before the second the census finished in
# (`verified_at`). The census found no row in the scope, so a copy stamped from that
# second on was promoted from a row written after the erasure.
SHARED_VERSION_BEFORE = "version < toUInt64(toUnixTimestamp({verified_at:DateTime})) * 1000000000"
# The org identity source's membership rows (namespace '', `org-identity` and
# `org-identity-direct`, `server.knowledge.domain.org_identity`) that name any of the
# user's spellings (`spellings`, lower-cased, as the members are stored).
ORG_IDENTITY_MEMBERS = (
    "namespace = '' AND source_id IN ('org-identity', 'org-identity-direct') "
    "AND hasAny(members, {spellings:Array(String)})"
)
# A copy a person erasure left outside its reach (`loom.speaker_outside_rows`) of one of
# the user's decisions or memories: a decision's `row_key` is the JSON list `[namespace,
# agent, user, session, key]`, a memory's or shadow row's the same after its kind, and a
# document's names no user.
OUTSIDE_ROW_USER = (
    "(kind != 'document'"
    " AND JSONExtractString(row_key, if(kind = 'decision', 3, 4)) = {uid:String})"
)
# A miss the user asked, as its asker or as the end user it was filed under, under any
# of the user's spellings (`spellings`, the user id among them, lower-cased). `asker` is
# stored lower-cased; `user_id` keeps the case the token gave it, so it is folded here
# with lowerUTF8, as the spellings are (`spelled`).
MISS_ASKER = f"(has({{spellings:Array(String)}}, asker) OR {spelled('user_id')})"
# A knowledge report the user filed, as its reporter or under their user id, under any of
# the user's spellings, compared as MISS_ASKER compares them.
REPORT_FILED = f"({spelled('reporter')} OR {spelled('user_id')})"
# A knowledge report the user maintained: took it, wrote a version (`written_by`, the person
# its token stood for, folded as the reporter is: a service account's `actor` names the
# account, not its creator) or gave its reason or the worded resolution of a report with
# no target (`reason_by`); a reference is an address, no one's words. The report stays its
# reporter's.
REPORT_TAKEN = spelled("assignee")
REPORT_REASON_BY = spelled("reason_by")
REPORT_WRITER = spelled("written_by")
REPORT_MAINTAINED = f"({REPORT_TAKEN} OR {REPORT_REASON_BY} OR {REPORT_WRITER})"
REPORT_PERSON = f"({REPORT_FILED} OR {REPORT_MAINTAINED})"
# A correction that rests on the user: one of the persons in `people` (the opener's person
# and a report's filer, folded; the user of a memory row among its inputs, as stored) or
# the row's own user, under any of the user's spellings, compared as MISS_ASKER compares
# them.
CORRECTION_PEOPLE = f"(arrayExists(p -> {spelled('p')}, people) OR {spelled('user_id')})"
# The corrections a step read and deletes whole, each by its namespace and id. A stage
# adds people to the version that stores it, so the names on one version do not say
# whether the correction rests on a user, and a mutation takes no subquery.
CORRECTION_IDS = "(namespace, correction_id) IN {pairs:Array(Tuple(String, String))}"
# A correction the user decided: cancelled, accepted or rejected. `decided_by` holds that
# person folded, as `people` holds the opener's, never an `actor`, which names a service
# account and not the person behind it. The correction stays its opener's.
CORRECTION_DECIDED = spelled("decided_by")
CORRECTION_PERSON = f"({CORRECTION_PEOPLE} OR {CORRECTION_DECIDED})"

# A consent that names the namespace, written around `namespace = {ns:String}` so a list
# scope's rewrite (`ns_list_predicate`) applies to it too.
CONSENT_NS = f"arrayExists(namespace -> {NS_EQ}, arrayMap(pair -> pair.1, ns_roles))"

# A version of a shared proven-query record (`server.live.domain.proven`) that carries the
# live plane's reserved trace and names the user as its writer, under one of their
# spellings: the version the live plane wrote for the user, and a version of the user's
# that keeps the record's text and trace, as a `memory.update` that keeps the text and a
# pin that restates the record do. No request may name the trace, and a version that
# holds another text drops it. `has` of the folded spellings (`folded_names`), which the bloom
# index on `ACTOR_SUBJECT` serves.
PROVEN_QUERY_ACTOR = (
    f"(memory_type = '{PROVEN_QUERY}' AND agent = '-' AND user_id = '-' AND session_id = '-'"
    f" AND startsWith(source_trace, '{PROVEN_TRACE}')"
    f" AND has({folded_names('spellings')}, {ACTOR_SUBJECT}))"
)


# What a consent column puts before the user's spelling, beyond `names_user`'s kinds. The
# person, who approves their own consent or opts out of a group consent, is stored as a
# sign-in names them, bare or as the `user:` principal, as is the org admin who set a group
# consent; the revoker after `admin:` from the admin routes (a bot's disable revokes its
# consents), where the operator's subject may itself be `user:<id>`, or after `human:` or
# `process:` from an op (`principals.actor_for`).
CONSENT_PREFIXES = f"^(admin:)?({USER})?"
# A consent the user gave a bot, set for a group, opted out of or revoked, under any of
# their spellings, as `names_user` compares them.
CONSENT_PERSON = (
    "("
    + " OR ".join(
        names_user(f"replaceRegexpOne({c}, '{CONSENT_PREFIXES}', '')")
        for c in ("person_id", "granted_by", "revoked_by")
    )
    + ")"
)


# A suggestion naming a row of the user at either end.
SUGGESTION_PERSON = "(user_id = {uid:String} OR target_user_id = {uid:String})"
# A suggestion the user decided or whose capture they wrote, under any of their spellings: on
# a team row (a plugin capture names no user) no other column names them.
SUGGESTION_ACTOR = f"({names_user('decided_by')} OR arrayExists(o -> {names_user('o')}, owners))"
SUGGESTION_ERASED = f"({SUGGESTION_PERSON} OR {SUGGESTION_ACTOR})"
# A label set that holds a person entry, plain, kept or in a bot's form, whose person
# (`label_scope.person_of`: `<P>` of `user:<P>`, `user:<P>#kept` and `user:<P>/<bot>`,
# lower-cased, without the `#0` an older build's write appends) is one of the user's
# lower-cased spellings; a kept entry whose person is spelled like a writer identity is
# that writer identity's, never a person's. A change request's ask whose label holds one
# is matched by it too: its label columns are a label set's.
LABEL_SET_USER = (
    f"arrayExists(e -> startsWith(lowerUTF8(e), 'user:') AND has({folded_names('spellings')},"
    " splitByChar('/', replaceRegexpOne(substring(lowerUTF8(e), 6), '#(0|kept)$', ''))[1])"
    " AND NOT (endsWith(lowerUTF8(e), '#kept')"
    f" AND match(substring(lowerUTF8(e), 6), '{WRITER_IDENTITY_PATTERN}')),"
    " input_namespaces)"
)
# A change request on the user's memory, that they made, or whose asker's label holds
# their person entry (a bot read for them), under any of their spellings.
CHANGE_REQUEST_PERSON = (
    f"(user_id = {{uid:String}} OR {names_user('asked_by')} OR {LABEL_SET_USER})"
)
# A decision of the user's on a request about another's memory.
CHANGE_REQUEST_DECIDED = names_user("decided_by")
# Every version of the suggestions a step read, by namespace and fingerprint: a mutation
# takes no subquery.
SUGGESTION_FPS = "(namespace, fingerprint) IN {pairs:Array(Tuple(String, FixedString(64)))}"
# A suggestion job of the user's capture: filed under their user id, or replaying their
# principal (`owner`, `enqueued_by`).
JOB_PERSON = f"({UID} OR {names_user('owner')} OR {names_user('enqueued_by')})"
# A document draft the user wrote (as the end user it was filed under or as its actor's
# subject), decided, or authorized (the creator of its author's token), under any of the
# user's spellings.
DRAFT_PERSON = (
    f"({spelled('user_id')} OR {names_user('actor')} OR {names_user('decided_by')}"
    f" OR {spelled('token_creator')})"
)
# A document naming the user in one of `PERSON_COLUMNS`, under any of their spellings.
DOCUMENT_PERSON = "(" + " OR ".join(names_user(c) for c in PERSON_COLUMNS) + ")"


def memory_act(column: str, *, before: bool = False) -> str:
    """A memory version naming the user as the principal of the act `column` (`MEMORY_ACTS`),
    under any of their spellings: a check by a person or by a token of their spelling, a
    lock. With `before`, made before the time bound as `{cut}`."""
    named = names_user(column)
    return f"({named} AND {MEMORY_ACTS[column]} < {{cut:DateTime}})" if before else named


def pg_names_user(principal: str, param: str) -> str:
    """In Postgres, the principal `principal` (SQL text, `kind:subject`) naming the user under
    one of their spellings (`param`, as `pg_spellings` widens them), as `names_user`: folded
    under "C", whatever the database's locale."""
    subject = f"regexp_replace({principal}, '{PRINCIPAL_KINDS}', '')"
    return f"{folded(subject)} = ANY({param}::text[])"


def pg_proven_query_actor(row: str, actor: str, param: str) -> str:
    """In Postgres, `PROVEN_QUERY_ACTOR` over a table holding the identity columns, whose
    memory row is `row` (SQL text, JSON) and its writer `actor`, the user's spellings
    bound as `param`."""
    return (
        f"(agent = '-' AND user_id = '-' AND session_id = '-'"
        f" AND {row}->>'memory_type' = '{PROVEN_QUERY}'"
        f" AND starts_with({row}->>'source_trace', '{PROVEN_TRACE}')"
        f" AND {pg_names_user(actor, param)})"
    )


# A character ClickHouse's and Postgres's regular expressions both read as itself once a
# backslash precedes it: ASCII punctuation.
_PUNCTUATION = re.compile(r"([!-/:-@\[-`{-~])")


# The simple case folds Python's str methods cannot show, which RE2 follows: CaseFolding.txt
# lists each with status `S`, the character's full fold is longer than one character, and
# its lower case is itself. They pair ΐ, ΰ and the ligature ﬆ with another spelling of each.
_SIMPLE_ONLY = {"\u1fd3": "\u0390", "\u1fe3": "\u03b0", "\ufb05": "\ufb06"}


def _simple_fold(c: str) -> str:
    """The character `c` folds to under Unicode's simple case folding, by which RE2 reads
    `(?i)`: its fold in `_SIMPLE_ONLY`, else its case fold when that is one character, else
    its lower case when that is (`ẞ` folds to `ß`), else `c` itself (`İ`)."""
    if c in _SIMPLE_ONLY:
        return _SIMPLE_ONLY[c]
    for case in (c.casefold(), c.lower()):
        if len(case) == 1:
            return case
    return c


@functools.cache
def _case_classes() -> dict[str, str]:
    """Each character of a case class that holds a character beyond ASCII, with the
    bracket of every character that folds as it does (`_simple_fold`): `É` and `é` both
    give `[Éé]`, and `K`, `k` and the Kelvin sign each give the bracket of the three. Read
    once, over every code point."""
    classes: dict[str, set[str]] = {}
    for point in range(sys.maxunicode + 1):
        c = chr(point)
        if (fold := _simple_fold(c)) != c:
            classes.setdefault(fold, {fold}).add(c)
    return {
        c: "[" + "".join(sorted(members)) + "]"
        for members in classes.values()
        if not "".join(members).isascii()
        for c in members
    }


def _any_case(spelling: str) -> str:
    """`spelling` as ClickHouse and Postgres read it alike under `(?i)`: ASCII punctuation
    escaped, and each character whose case class holds one beyond ASCII, the ASCII `k` and
    `s` too, written as the bracket of that class (`_case_classes`). RE2 reads such a
    bracket as it reads the character alone, and Postgres, which folds ASCII letters alone
    under "C", then finds every other case of it too. A spelling of ASCII alone is written
    as before, so a marker that spells its `k` or `s` with the Kelvin sign or the long s is
    found by RE2 alone."""
    escaped = _PUNCTUATION.sub(r"\\\1", spelling)
    if escaped.isascii():
        return escaped
    classes = _case_classes()
    return "".join(classes.get(c, c) for c in escaped)


# What ends a `resolve:` marker: the ` | ` before the next one (`conflicts.settle`), the
# marker of a later move (`MOVE_MARK`) or the end of the trace. A line of its reason does not.
_MARKER_END = "|".join((r" \| ", MOVE_MARK.replace("\n", r"\n"), "$"))


def resolver_pattern(spellings: Iterable[str]) -> str:
    """A regular expression ClickHouse and Postgres both read, which finds in a trace each
    `resolve:` marker (`scopes.RESOLVER`) whose `<by>` names the user under one of
    `spellings` (lower-cased), in any case: group 1 is the marker up to the name, and group 2
    what ends the marker (`_MARKER_END`). `<by>` is the marker's last segment, after a
    reason that may hold colons and lines, with or without a kind (`human:`, `human:user:`,
    `process:`): `conflicts.resolve` stores it as the request typed it. A service account
    whose name is a spelling (`process:sa:<name>`) is not the user, so the segment before
    the name is never `sa`: the expression checks the characters it consumes, as RE2 has no
    lookbehind. A reason is free text: a spelling in it right before what ends a marker ends
    the match there, so that name is rewritten and the marker's own `<by>`, with no
    `resolve:` left ahead of it, waits for the step's next run. Each spelling is written
    so that Postgres, reading the trace under "C" (`pg_registry.c_collated`), finds a
    capital beyond ASCII as RE2 does (`_any_case`). `spellings` holds at least one."""
    names = "|".join(_any_case(s) for s in sorted(set(spellings)))
    if not names:
        raise ValueError("a resolver pattern names a spelling")
    kinds = f"(?:{HUMAN_PREFIX}(?:{USER})?|{PROCESS_PREFIX})?"
    # Anything but `:sa` ends the text before the colon ahead of `<by>`.
    not_sa = "(?:[^a]|[^s]a|[^:]sa)"
    return f"(?is)(resolve:.*?{not_sa}:{kinds})(?:{names})({_MARKER_END})"


# The marker `resolver_pattern` matched with `<erased>` in place of the name.
RESOLVER_ERASED = f"\\1{ERASED}\\2"
# A memory version whose trace names the user as who settled a conflict, with
# `resolver_pattern` bound as `{resolver}`, and the trace with each such name rewritten.
RESOLVED_BY_USER = "match(source_trace, {resolver:String})"
RESOLVER_SCRUB = "replaceRegexpAll(source_trace, {resolver:String}, {resolver_erased:String})"
# The audience principal `user:<s>` of each of the user's spellings (`spellings`, as for
# `MISS_ASKER`), folded with lowerUTF8 (`folded_names`).
_USER_AUDIENCES = f"arrayMap(s -> concat('{USER}', s), {folded_names('spellings')})"
# A receipt naming the user: as the end user the read ran as, the token's subject, the
# person the read was made for, or a `user:` member of its audience, under any of the
# user's spellings. The columns keep the case the token gave them, so each is folded with
# lowerUTF8, as the spellings are (`spelled`), the expressions the `*_lc_bloom_idx`
# indexes hold.
RECEIPT_READER = (
    f"({spelled('user_id')} OR {spelled('actor')} OR {spelled('person')}"
    f" OR hasAny(arrayMap(a -> lowerUTF8(a), audience), {_USER_AUDIENCES}))"
)
# What a census counts of them: the reads stamped up to the second the erasure was
# recorded in (`mutations.recorded_at`). That second counts: `ts` holds whole seconds, and
# a read answered earlier in it came before the erasure. The saga's step deletes every one
# it finds; a user who is still reading writes more behind it, and those are not the
# erasure's to delete, so a re-verify of the completed erasure runs the step up to that
# second.
RECEIPT_READER_UP_TO = f"({RECEIPT_READER} AND ts <= {{recorded_at:DateTime}})"
# A citation credit the user made: as the end user the call ran as, or as its writer
# (`actor`, a `kind:subject` principal), under any of the user's spellings.
CREDIT_CITER = f"({spelled('user_id')} OR {names_user('actor')})"
# What a census counts of them: the credits stamped up to the second the erasure was
# recorded in, as for `RECEIPT_READER_UP_TO`.
CREDIT_CITER_UP_TO = f"({CREDIT_CITER} AND ts <= {{recorded_at:DateTime}})"


def _with_user_principals(names: str) -> str:
    """The names of the array `names` (SQL), and each as the principal `user:<s>` names it:
    folded with lowerUTF8 (`folded_names`) where they are compared with a column folded so,
    as bound where the column holds names the server lowered in Python."""
    return f"arrayConcat({names}, arrayMap(s -> concat('{USER}', s), {names}))"


_USER_ACTORS = _with_user_principals(folded_names("spellings"))
# An exposure breadth rollup row naming the user: as their end-user token (`user:<s>`)
# or as the address a trusted caller acted for (`<s>`), under any of their spellings.
# Exclude the scrub marker (`ERASED`) so a user_id erasure for `<erased>` does not
# select other users' surviving rows whose `actor` a prior person erasure scrubbed.
EXPOSURE_BREADTH_READER = f"(actor != '{ERASED}' AND has({_USER_ACTORS}, lowerUTF8(actor)))"
# What a census counts of them: rollup rows whose watermark is at or before the second
# the erasure was recorded in (`ts_hwm` holds milliseconds, cut to its second).
EXPOSURE_BREADTH_READER_UP_TO = (
    f"({EXPOSURE_BREADTH_READER} AND toDateTime(ts_hwm) <= {{recorded_at:DateTime}})"
)
# An exposure ledger row naming the user: filed under `user_id` or read by an `actor`
# naming any of the user's spellings (so the breadth refresh cannot re-ingest it).
EXPOSURE_USER = f"({UID} OR {EXPOSURE_BREADTH_READER})"
# What a census counts of them: rows stamped up to the second the erasure was recorded in.
EXPOSURE_USER_UP_TO = f"({EXPOSURE_USER} AND ts <= {{recorded_at:DateTime}})"
# A search trace row whose reader (`actor`, a `kind:subject` principal) names the user
# under any of their spellings.
SEARCH_TRACE_READER = names_user("actor")
# What a census counts of them: the traces stamped up to the second the erasure was
# recorded in, as for `CREDIT_CITER_UP_TO` and `CODE_CALLER_UP_TO`.
SEARCH_TRACE_READER_UP_TO = f"({SEARCH_TRACE_READER} AND ts <= {{recorded_at:DateTime}})"
# A run read by the user: as end user, token subject, run family or one of the request's
# principals, each stamped lower-cased into `subjects` when the row is written, so
# `user_bloom` serves the step and the census.
RUN_READ_READER = "hasAny(subjects, {spellings:Array(String)})"
# What a census counts of them: the reads recorded up to the second the erasure was
# recorded in, as for `RECEIPT_READER_UP_TO`; the column holds milliseconds, so it is cut to
# its second.
_READ_BY_THEN = "toStartOfSecond(first_read_at) <= {recorded_at:DateTime}"
RUN_READ_READER_UP_TO = f"({RUN_READ_READER} AND {_READ_BY_THEN})"
# The same of a namespace's and of a session's, whose readers may go on asking: a read
# after the step records a row again, also where it finds nothing. Every item row of a
# namespace counts: it holds an address, and no read serves an item once the documents and
# mirrors went.
RUN_READ_NS_UP_TO = f"({NS_EQ} AND (kind = '{ITEM}' OR {_READ_BY_THEN}))"
RUN_READ_SESSION_UP_TO = f"({table_session_pred('loom.run_reads')} AND {_READ_BY_THEN})"
# What a census counts of a namespace's latency readings (`loom.events`): those of the
# requests answered up to that second. A slow read of an erased namespace records one more,
# which names the namespace, the op, the agent, the client and the request, no content.
EVENT_NS_UP_TO = f"({NS_EQ} AND toStartOfSecond(ts) <= {{recorded_at:DateTime}})"
# A ledger row whose answer reached the user: its `audience` is `user:<s>` for one of the
# user's spellings. A read records a person audience under their login handle,
# whichever spelling the request sent.
EVENT_AUDIENCE_USER = f"has({_USER_AUDIENCES}, lowerUTF8(audience))"


# Each spelling that names the user and nobody else (`naming`, lower-cased) as an `args`
# entry holds a user: alone, and as the principal `user:<s>`, folded with lowerUTF8 as
# the entry it is compared with is. An entry holds what its caller typed, so it is matched
# by a list of its own, not by `spellings`.
EVENT_USER_FORMS = _with_user_principals(folded_names("naming"))
# A ledger row of a call made with a token whose `subject` is one of `naming`, or carried
# for them: its `subject` is a spelling that names the user and nobody else (`naming`),
# in any letter case. An end user's subject, `user:<id>`, is matched apart, by the id:
# no subject that starts with `user:` is matched by the list. The newest-call row of
# such a subject is matched by the same term.
EVENT_SUBJECT_USER = f"(NOT startsWith(subject, '{USER}') AND {spelled('subject', 'naming')})"
# A ledger row of a call a token of the user's carried for another subject:
# `impersonated_by` is such a spelling. The row of another end user (`user:<id>`)
# holds the issuer of its token there, which is no principal: that row is not
# matched. The user's own end-user row is selected by its `subject`, and loses an
# `impersonated_by` that is such a spelling with what else it loses.
EVENT_CARRIED_BY_USER = (
    f"((subject = {{p:String}} OR NOT startsWith(subject, '{USER}')) "
    f"AND {spelled('impersonated_by', 'naming')})"
)


# The person's spellings (`sp`), and each as a principal names the person (`user:<s>`):
# an audience entry, and an end-user token's subject (`AuthInfo.subject`), which a row
# stores as its `actor` or `subject`, compared with the column folded with lowerUTF8 and
# so folded alike. Matched with `has`, which a bloom index on the column serves, as `IN`
# of this expression is not.
_SP = folded_names("sp")
SPEAKER_NAMES = _with_user_principals(_SP)
# The same as a run's read stores them in `subjects`: lower-cased in Python, as `sp` is,
# so bound as they are.
_SPEAKER_SUBJECTS = _with_user_principals("{sp:Array(String)}")


def _other_principal(column: str) -> str:
    """`column` names someone other than the person, and no bot, unmapped id or nobody: a
    Loom user id, which only a user erasure removes. `sp` holds the person's spellings
    that name no Loom principal, lower-cased; the person's end-user principal
    (`user:<s>`) names the person too (`SPEAKER_NAMES`)."""
    return (
        f"({column} NOT IN ('', '-') AND NOT startsWith({column}, '{SERVICE_ACCOUNT}')"
        f" AND NOT startsWith({column}, '{UNMAPPED}')"
        f" AND NOT has({SPEAKER_NAMES}, lowerUTF8({column})))"
    )


def _user_named(entry: str) -> str:
    """The id an audience entry names after its `user:` prefix, lower-cased (`substring`
    counts from 1)."""
    return f"substring(lowerUTF8({entry}), {len(USER) + 1})"


def principal_subject(column: str) -> str:
    """The subject a principal column (`kind:subject`) names: its kind stripped, as
    `names_user` strips it."""
    return f"replaceRegexpOne({column}, '{PRINCIPAL_KINDS}', '')"


def _names_other_user(column: str) -> str:
    """A `user:` audience entry in `column` that names someone other than the person."""
    return f"(startsWith(lowerUTF8({column}), '{USER}') AND NOT has({_SP}, {_user_named(column)}))"


# A receipt a person erasure deletes: it names the person by an identifier that is no Loom
# user id (`sp`) as the person read for or in its audience, and names no Loom user id in
# any role. The person read for is `person`, the end user the read ran as (`user_id`, as
# in the ledger), or `actor` when a trusted caller acted for them or their end-user token
# read (`user:<s>`): an address that called as itself is a Loom principal's and never in
# `sp`, as for a ledger row's `subject`. The four matching terms use
# `person_lc_bloom_idx`, `user_id_lc_bloom_idx`, `actor_lc_bloom_idx` and
# `audience_lc_bloom_idx`; the others only drop rows from the granules those select. An
# unmapped person is recorded only for a trusted caller acting as itself, whose subject
# (`actor`) is that deployment integration, never a Loom user id: such a row skips the
# `actor` term.
SPEAKER_RECEIPT_SQL = " AND ".join(
    [
        f"({spelled('person', 'sp')} OR {spelled('user_id', 'sp')}"
        f" OR has({SPEAKER_NAMES}, lowerUTF8(actor))"
        f" OR hasAny(arrayMap(a -> lowerUTF8(a), audience), {SPEAKER_NAMES}))",
        f"(startsWith(person, '{UNMAPPED}') OR NOT {_other_principal('actor')})",
        f"NOT {_other_principal('user_id')}",
        f"NOT {_other_principal('person')}",
        f"NOT arrayExists(a -> startsWith(lowerUTF8(a), '{USER}')"
        f" AND NOT has({_SP}, {_user_named('a')}), audience)",
    ]
)
# The same rule over a ledger row (`loom.agent_events`), which names the person read for
# in any of three columns: `user_id`, the end user the call named or the unmapped person;
# `subject`, the effective caller, which is the person a trusted caller acted for or the
# person's end-user token (`user:<s>`), on the request's row and on a row deferred from it
# such as a consistency verdict (an address that called as itself is a Loom principal's
# and never in `sp`); and `audience`, the principal the answer reached. A row that also
# names a Loom user id in one of them stays. An unmapped person's row skips `subject`, the
# trusted caller, as a receipt skips `actor`.
SPEAKER_EVENT_SQL = " AND ".join(
    [
        f"({spelled('user_id', 'sp')}"
        f" OR has({SPEAKER_NAMES}, lowerUTF8(subject))"
        f" OR has({SPEAKER_NAMES}, lowerUTF8(audience)))",
        f"(startsWith(user_id, '{UNMAPPED}') OR NOT {_other_principal('subject')})",
        f"NOT {_other_principal('user_id')}",
        f"NOT {_names_other_user('audience')}",
    ]
)
# The subject a citation credit's `actor` (`kind:subject`) names.
CREDIT_SUBJECT = principal_subject("actor")
# The same rule over a citation credit, which names the person in `user_id`, the end user
# the citing call ran as, or in `actor`, as the subject a trusted caller acted for. A
# credit that also names a Loom user id in either stays, and an unmapped end user's credit
# skips `actor`, the trusted caller, as a ledger row skips `subject`.
SPEAKER_CREDIT_SQL = " AND ".join(
    [
        f"({spelled('user_id', 'sp')} OR {spelled(CREDIT_SUBJECT, 'sp')})",
        f"(startsWith(user_id, '{UNMAPPED}') OR NOT {_other_principal(CREDIT_SUBJECT)})",
        f"NOT {_other_principal('user_id')}",
    ]
)
# A namespace's receipts that a re-verify of its completed erasure counts and deletes:
# those stamped before the second the census finished in (`verified_at`). That second
# counts as later, as for an orphan row link: keeping one receipt is safer than deleting
# a reused namespace's.
RECEIPT_NS_BEFORE = f"({NS_EQ} AND ts < {{verified_at:DateTime}})"
# An answer-feedback row that names the user: their label (`labeler` or `user_id`), the
# answer they asked (`user_id` or `actor`), or an answer whose audience is the user alone.
# Compared as MISS_ASKER compares them. `labeler` holds a person's folded key, which
# `names_user` leaves as it is, or the principal of automation, whose kind it strips.
# Every term compares a derived value, so no skip index serves it.
FEEDBACK_PERSON = (
    f"({spelled('user_id')}"
    f" OR {names_user('labeler')} OR {names_user('actor')}"
    f" OR {EVENT_AUDIENCE_USER})"
)
# What a census counts of them: the rows stamped up to the second the erasure was recorded
# in, as for `RECEIPT_READER_UP_TO`; `ts` holds milliseconds, so it is cut to its second.
FEEDBACK_PERSON_UP_TO = f"({FEEDBACK_PERSON} AND toStartOfSecond(ts) <= {{recorded_at:DateTime}})"
# The namespaces an answer read (`namespaces_read`, home first). A namespace list rewrites
# `has` of one to `hasAny` of the list (`ns_list_predicate`).
READ_NS_HAS = "has(namespaces_read, {ns:String})"
READ_NS_HAS_ANY = "hasAny(namespaces_read, {ns:Array(String)})"
# An answer-feedback row belongs to an erased namespace when its answer was asked there or
# read it: the answer row's `namespaces_read` and `citations` name that namespace and its
# items, and every label row copies `namespaces_read`.
FEEDBACK_NS_EQ = f"({NS_EQ} OR {READ_NS_HAS})"
FEEDBACK_NS_IN = f"({NS_IN} OR {READ_NS_HAS_ANY})"
# A precedent belongs to an erased namespace when it was asked there or lists a row of it
# in `window_namespaces`: a memory row of its window (a window row of another plane is
# listed under `#<plane>`) or a ranked row its window leaves out.
# A namespace list rewrites `has` of one to `hasAny` of the list (`ns_list_predicate`).
WINDOW_NS_HAS = "has(window_namespaces, {ns:String})"
WINDOW_NS_HAS_ANY = "hasAny(window_namespaces, {ns:Array(String)})"
PRECEDENT_NS_EQ = f"({NS_EQ} OR {WINDOW_NS_HAS})"


# The other read records a person erasure takes beside the receipts and the ledger
# (`speaker.receipts`), by the rule of `SPEAKER_RECEIPT_SQL`: the row names the person by
# an identifier that is no Loom user id (`sp`) in a role that names the person read for,
# and names no Loom user id in any such role. An unmapped person's row skips the trusted
# caller acting as itself, its `actor`, as a receipt does.
#
# An exposure row: the token's subject (`actor`), the person a trusted caller acted for or
# the person's end-user token (`user:<s>`), and the end user the read named (`user_id`).
SPEAKER_EXPOSURE_SQL = " AND ".join(
    [
        f"(has({SPEAKER_NAMES}, lowerUTF8(actor)) OR {spelled('user_id', 'sp')})",
        f"(startsWith(user_id, '{UNMAPPED}') OR NOT {_other_principal('actor')})",
        f"NOT {_other_principal('user_id')}",
    ]
)
# Surviving exposure rows of another Loom user whose `actor` names the erased person:
# the other user's exposure record stays, with `actor` replaced by `ERASED` so the
# breadth refresh cannot repopulate the erased person's actor in the rollup.
SPEAKER_EXPOSURE_ACTOR_SCRUB_SQL = (
    f"has({SPEAKER_NAMES}, lowerUTF8(actor)) AND {_other_principal('user_id')}"
)
# An exposure breadth rollup row naming the person in `actor` (bare or `user:<s>`).
# `sp` holds no Loom principal, so any match names only the person.
SPEAKER_EXPOSURE_BREADTH_SQL = f"has({SPEAKER_NAMES}, lowerUTF8(actor))"
# A search's trace row: its reader (`actor`, `kind:subject`), the token's subject and the
# person a trusted caller acted for, its one identity column.
SPEAKER_TRACE_SQL = spelled(principal_subject("actor"), "sp")
# A miss: the person the token stands for (`asker`) and the end user (`user_id`).
SPEAKER_MISS_SQL = " AND ".join(
    [
        f"({spelled('asker', 'sp')} OR {spelled('user_id', 'sp')})",
        f"NOT {_other_principal('asker')}",
        f"NOT {_other_principal('user_id')}",
    ]
)
# An answer-feedback row: the asker or the person a label is for (`user_id`), the labeler,
# the credential's principal (`actor`), and the answer's audience. A judge row's labeler
# and actor are the server's and its `user_id` the answer's asker, so only that is read.
_FEEDBACK_SERVER = f"(kind = 'judge' OR startsWith(user_id, '{UNMAPPED}'))"
SPEAKER_FEEDBACK_SQL = " AND ".join(
    [
        f"({spelled('user_id', 'sp')}"
        f" OR {spelled(principal_subject('labeler'), 'sp')}"
        f" OR {spelled(principal_subject('actor'), 'sp')}"
        f" OR has({SPEAKER_NAMES}, lowerUTF8(audience)))",
        f"NOT {_other_principal('user_id')}",
        f"({_FEEDBACK_SERVER} OR NOT {_other_principal(principal_subject('labeler'))})",
        f"({_FEEDBACK_SERVER} OR NOT {_other_principal(principal_subject('actor'))})",
        f"NOT {_names_other_user('audience')}",
    ]
)
# The kinds of a run's row that name no namespace read: its begin row and its markers of
# lost reads hold '', its link to the run it continues that run's key.
RUN_ROW_KINDS = (BEGIN, PARENT, INCOMPLETE, ITEM_INCOMPLETE)
# A run's rows in the namespaces `ns` a person erasure is scoped to: a read of one of them
# (an item's under its mirror), and a row of `RUN_ROW_KINDS` the request that named one of
# them as its own wrote (`session_namespace`), as a session erasure finds its rows.
RUN_READ_NS_IN = (
    f"({NS_IN} OR (kind IN ({', '.join(repr(k) for k in RUN_ROW_KINDS)})"
    " AND session_namespace IN {ns:Array(String)}))"
)
# A run's read: `subjects` holds every principal of the row lower-cased, an end-user
# token's subject as `user:<s>` (`user_bloom` serves it); the roles read are the end user,
# the token's subject (`actor`), the person an item was read as and the one it was read
# for, and the audience. The run's family and principal set also hold the trusted caller
# and a bot, never read.
SPEAKER_RUN_READ_SQL = " AND ".join(
    [
        f"hasAny(subjects, {_SPEAKER_SUBJECTS})",
        f"(startsWith(user_id, '{UNMAPPED}') OR NOT {_other_principal('actor')})",
        f"(startsWith(user_id, '{UNMAPPED}') OR NOT {_other_principal('reader_person')})",
        f"NOT {_other_principal('user_id')}",
        f"NOT {_other_principal('delegator')}",
        f"NOT {_names_other_user('audience')}",
    ]
)
# A decision stratum row that names the user: their claim, label or adjudication
# (`labeller`, the folded person), a row written under their user (`user_id`), or one they
# wrote (`actor`). Compared as FEEDBACK_PERSON compares them.
STRATA_PERSON = f"({spelled('labeller')} OR {spelled('user_id')} OR {names_user('actor')})"
# A presenter row of the user (`loom.knowledge_source_presenters`): the person who
# presented, as their login handle, which `user_id` repeats.
PRESENTER_PERSON = f"({spelled('person')} OR {spelled('user_id')})"
# A listing row of the user (`loom.knowledge_presenter_listing`): an item their own
# account listed, under their login handle, which `user_id` repeats.
LISTING_PRESENTER = f"({spelled('presenter')} OR {spelled('user_id')})"
# A presenter set that names the user (`loom.knowledge_presenter_sets`): one of its
# members, the sorted person subjects whose listing held an item.
PRESENTER_SET_MEMBER = (
    f"hasAny(arrayMap(p -> lowerUTF8(p), presenters), {folded_names('spellings')})"
)
# What a census counts of them: the rows stamped up to the second the erasure was recorded
# in, as for `FEEDBACK_PERSON_UP_TO`: a person who is still labelling keeps adding rows.
STRATA_PERSON_UP_TO = f"({STRATA_PERSON} AND toStartOfSecond(ts) <= {{recorded_at:DateTime}})"
# A decision stratum row belongs to an erased namespace when its task is the namespace's
# or its item is stored there (a mirror's item of a collection's task). A namespace list
# rewrites both columns (`ns_list_predicate`).
STRATA_NS_EQ = f"({NS_EQ} OR item_{NS_EQ})"
# A document's mining state belongs to an erased namespace when its source is there or
# the document is stored there. A namespace list rewrites both columns.
MINING_NS_EQ = f"({NS_EQ} OR doc_{NS_EQ})"
# A usage label the user posted: its principal (`actor`, stamped case-folded) is one of
# `label_actors(spellings)`. An exact match, so `actor_bloom_idx` serves it.
LABEL_ACTOR = "actor IN {label_actors:Array(String)}"
# An identity decision the user revoked: its revoker, stamped case-folded as `actor` is.
DECISION_REVOKER = "revoked_by IN {label_actors:Array(String)}"
# What a census counts of the identity decisions in a user scope: those the user made or
# revoked, and any whose erased principal kept its words. A user erasure rewrites both
# principals and empties both reasons, so all of them count 0 after it.
DECISION_PERSON = (
    f"({LABEL_ACTOR} OR {DECISION_REVOKER} OR (actor = '{ERASED}' AND reason != '')"
    f" OR (revoked_by = '{ERASED}' AND revoke_reason != ''))"
)
# An entity record of the user: one holding a person key of one of their verified emails
# (`saga_steps.verified_contact_keys`), or written under their user id. Every version
# counts: an older version that held the email is theirs too. No one skip index serves the
# OR of the two columns, so the census counts each branch apart (`Substrate.user_branches`).
ENTITY_PERSON_BRANCHES = (PERSON_KEYS_SQL, USER_RECORD_SQL)
ENTITY_PERSON = f"({' OR '.join(ENTITY_PERSON_BRANCHES)})"
# An entity pair of the user: one naming a record of theirs (a pair copies its records'
# person keys), or one the user decided or revoked.
ENTITY_PAIR_PERSON = f"({PERSON_KEYS_SQL} OR {DECISION_PERSON})"
# A code call the user made: its row is filed under the user id the request named, or
# stamped with the principal of the token that made it (`actor`, as a usage label's is).
CODE_CALLER = f"({UID} OR {LABEL_ACTOR})"
# What a census counts of them: the calls stamped up to the second the erasure was
# recorded in, as for `RECEIPT_READER_UP_TO`. The step deletes every one it finds; a user
# who keeps making code calls writes more behind it, and those must not fail the census.
CODE_CALLER_UP_TO = f"({CODE_CALLER} AND ts <= {{recorded_at:DateTime}})"
# The pages of the live results the user's calls cut, up to the second the erasure was
# recorded in, as for `CODE_CALLER_UP_TO`: a user who keeps calling stores more behind it.
HANDLE_CALLER_UP_TO = f"({CODE_CALLER} AND created_at <= {{recorded_at:DateTime}})"
# A task or run line kept for the user: its holder (`kept_person`, a person stored
# lower-cased) is one of their spellings. Its holder alone reads its text, so the line goes
# with the holder's user erasure, as a memory kept for them does: the step that owns the
# table blanks the line's texts and its holder (`steps_ledgers.scrub_kept_lines`), and the
# row stays, with its state and every other text.
KEPT_LINE = "has({spellings:Array(String)}, kept_person)"
# A run row the user's runs wrote, or one that holds a line kept for them.
_RUN_PERSON = f"({CODE_CALLER} OR {KEPT_LINE})"
# A run's live state of that kind, up to the second the erasure was recorded in, as for
# `CODE_CALLER_UP_TO`: a person who keeps running agents writes more behind it.
RUN_STATE_CALLER_UP_TO = f"({_RUN_PERSON} AND updated_at <= {{recorded_at:DateTime}})"
# The rows the user's runs recorded beside their live state (their links), by when the
# server stored each one, up to the second the erasure was recorded in.
RUN_ROW_CALLER_UP_TO = f"({CODE_CALLER} AND recorded_at <= {{recorded_at:DateTime}})"
# The same for a run's checks, which may also hold a line kept for the user.
RUN_CHECK_CALLER_UP_TO = f"({_RUN_PERSON} AND recorded_at <= {{recorded_at:DateTime}})"
# The same for a run's intents, by when each key was first reported: a row written after
# the step is a new key or a key the step deleted, written again.
RUN_INTENT_CALLER_UP_TO = f"({_RUN_PERSON} AND first_seen <= {{recorded_at:DateTime}})"
# The same for a code hook's events, by when the server stored each one: an event's `ts` is
# the hook's clock, and a hook posts events it judged before the erasure after it.
HOOK_CALLER_UP_TO = f"({CODE_CALLER} AND ingested_at <= {{recorded_at:DateTime}})"
# A stewardship row that names the user: as the steward (an account's subject, stored
# lower-cased, as `spellings` are bound) or as the principal that assigned or reviewed
# (`actor`, stamped as a usage label's is). No `user:` arm: an end user is never a steward.
STEWARD_OR_ACTOR = f"(has({{spellings:Array(String)}}, steward) OR {LABEL_ACTOR})"
# A reminder task whose brief names the user: `brief.accounts` lists the accounts that
# should act, stored lower-cased, as `spellings` are bound. The kind is reserved and its
# brief is never edited, so every row version of a reminder holds the one brief it was
# posted with.
REMINDER_ACCOUNTS = (
    f"(kind = '{REMINDER_KIND}' AND hasAny(JSONExtract(brief, 'accounts', 'Array(String)'), "
    "{spellings:Array(String)}))"
)
# A question task that names the user: addressed to one of their principals
# (`q_addressed_to`, computed from the brief, stamped case-folded as `label_actor` stamps
# it), posted by their token (`from_subject`, under any case), or kept for them
# (`readers`, which names a kept question's person lower-cased, as `spellings` are
# bound, even when their personal agent's token asked it). The kind is reserved and its
# brief, poster and readers are never edited (server.tasks.domain.questions), so every
# row version of a question matches alike.
QUESTION_PEOPLE = (
    f"(kind = '{QUESTION_KIND}' AND (has({{label_actors:Array(String)}}, q_addressed_to)"
    f" OR {spelled('from_subject')}"
    " OR hasAny(readers, {spellings:Array(String)})))"
)
# The tasks a user erasure deletes: the reminders and the questions that name the user.
PERSON_TASKS = f"({REMINDER_ACCOUNTS} OR {QUESTION_PEOPLE})"
# A line kept for the user on a task row version, a task event or a run's row, up to the
# second the erasure was recorded in, as for `RUN_STATE_CALLER_UP_TO`: a person who keeps
# closing tasks and runs stores more behind it. A run's row is timed by its close, or by
# its start while it is open: a later version that carries its line on keeps both.
TASK_KEPT_LINE_UP_TO = f"({KEPT_LINE} AND updated_at <= {{recorded_at:DateTime}})"
EVENT_KEPT_LINE_UP_TO = f"({KEPT_LINE} AND toStartOfSecond(ts) <= {{recorded_at:DateTime}})"
RUN_KEPT_LINE_UP_TO = (
    f"({KEPT_LINE} AND toStartOfSecond(ifNull(completed_at, started_at))"
    " <= {recorded_at:DateTime})"
)
# A question whose answer is kept for the user: its answered version names them in the
# outcome's `kept_for`, lower-cased as `spellings` are bound, beside their answer. The
# step blanks that answer in place (`ERASED_ANSWER`), and the question, another's, stays
# answered. Its census counts them up to the second the erasure was recorded in, as kept
# lines.
_KEPT_FOR = f"JSONExtractString(outcome, '{KEPT_FOR}')"
QUESTION_KEPT_FOR = f"(kind = '{QUESTION_KIND}' AND {spelled(_KEPT_FOR)})"
# The outcome an answer kept for an erased user is blanked to: answered privately, with no
# choice, text, note, time or identity, as every reader but its answerer read it before.
ERASED_ANSWER = json.dumps(dict(PRIVATE_ANSWER))
QUESTION_KEPT_FOR_UP_TO = f"({QUESTION_KEPT_FOR} AND updated_at <= {{recorded_at:DateTime}})"
# What a user census counts of `loom.tasks`: those tasks, and the row versions that hold
# an answer or a line kept for the user, which the same step blanks.
PERSON_TASK_ROWS = f"({PERSON_TASKS} OR {QUESTION_KEPT_FOR_UP_TO} OR {TASK_KEPT_LINE_UP_TO})"
# The task events a user erasure deletes: those the user's calls logged (`user_id`), and
# every event of a question kept for them, each of which carries the question's `readers`.
TASK_EVENT_PEOPLE = f"({UID} OR hasAny(readers, {{spellings:Array(String)}}))"
# What a user census counts of `loom.task_events`: those events, and those that hold a
# line kept for the user, which the same step blanks.
PERSON_EVENT_ROWS = f"({TASK_EVENT_PEOPLE} OR {EVENT_KEPT_LINE_UP_TO})"
# The same of `loom.agent_runs`: the rows filed under the user id, which the step deletes,
# and those that hold a line kept for the user, which it blanks.
UID_OR_KEPT_RUN_LINE = f"({UID} OR {RUN_KEPT_LINE_UP_TO})"


def label_actors(spellings: Iterable[str]) -> list[str]:
    """The principals a label the user posted carries: each of the user's spellings, as a
    person (`human:<spelling>`), as an end user (`human:user:<id>`), and as a
    service-account token under that spelling (`process:<spelling>`), such as a trusted
    caller acting for the user (`X-Loom-On-Behalf-Of` replaces only the subject, so the
    bearer's kind stays) or a `loom mint-token --subject <spelling>` token; case-folded as
    `label_actor` stamps them (`fold_principal`). Sorted: a mutation's tag hashes the
    values bound, so a rerun whose spellings came in another order finds its own pending
    mutation."""
    kinds = (HUMAN_PREFIX, f"{HUMAN_PREFIX}{USER}", PROCESS_PREFIX)
    return sorted({fold_principal(f"{kind}{s}") for kind in kinds for s in spellings})


def user_params(
    org: str, uid: object, spellings: Sequence[str], contact_keys: Sequence[str]
) -> dict[str, Any]:
    """What the user predicates of a user-scope census bind (`census.table_residue`,
    `census.document_residue`): the user id, the user's spellings lower-cased, the
    principals their labels carry, their person entity's ends and their entity person
    keys."""
    return {
        "uid": uid,
        "spellings": list(spellings),
        "label_actors": label_actors(spellings),
        **person_ends(org, spellings),
        "contact_keys": list(contact_keys),
    }


def person_ends(org: str, spellings: Sequence[str]) -> dict[str, list[Any]]:
    """The user's person entity under each spelling, as link ends name it: the address
    (`person_addresses`) and its key (`person_keys`); and the person asserter each of the
    user's principals stamps (`person_asserters`), as a confirmation does. Binds the user
    predicates of the link, facet and audit tables (census, steps and held discovery
    alike). A spelling the address or asserter rule refuses (a contact, a control
    character, an over-long one, an asserter ending in `:`, `/` or `@`) binds nothing: no
    row can hold what the rule refuses, so an odd spelling never fails an erasure; a
    blank one binds nothing either."""
    named = [s for s in spellings if s.strip()]
    keyed = dict(end for s in named if (end := _person_end(org, s)))
    asserters = {a for p in label_actors(named) if (a := _person_asserter(p))}
    return {
        "person_addresses": sorted(keyed),
        "person_keys": sorted(set(keyed.values())),
        "person_asserters": sorted(asserters),
    }


def _person_end(org: str, spelling: str) -> tuple[str, int] | None:
    """The person address of `spelling` and its key, or None for a spelling the address
    rule refuses."""
    try:
        address = person_address(spelling)
        return address, key(org, address)
    except ValueError:
        return None


def _person_asserter(principal: str) -> str | None:
    """The person asserter `principal` stamps, or None for one the asserter rule
    refuses."""
    try:
        return person_asserter(principal)
    except ValueError:
        return None


# A projection failure's writer: its payload's identity (a bulk write's, a replay's), or
# the identity of a retired row it owes the record of.
PAYLOAD_UID = (
    "(JSONExtractString(payload, 'user_id') = {uid:String}"
    " OR arrayExists(e -> JSONExtractString(e, 'user_id') = {uid:String},"
    " JSONExtractArrayRaw(payload, 'retired')))"
)

# Candidates any supporter row in the org names.
SUPPORTED_LEARNINGS = (
    "(SELECT candidate_id FROM loom.learnings_supporters WHERE org = {org:String})"
)
# Candidates that still hold their text and lost what they rest on, counted org-wide: a
# bot rule nobody supports, and a curator's draft that answers a missing-knowledge report
# the org no longer holds. The reports are read without FINAL: any held version means
# the report exists.
ORPHAN_LEARNINGS = (
    "proposed_value != '' AND ("
    f"(source_kind = 'assistant_turn' AND candidate_id NOT IN {SUPPORTED_LEARNINGS})"
    f" OR (source_kind = '{CURATOR_DRAFT_KIND}'"
    f" AND startsWith(source_resource_id, '{REPORT_SOURCE_PREFIX}')"
    " AND (namespace, source_resource_id) NOT IN ("
    f"SELECT namespace, concat('{REPORT_SOURCE_PREFIX}', report_id)"
    " FROM loom.knowledge_reports WHERE org = {org:String})))"
)
