"""The ClickHouse statements of the decision purge (`server/memory/app/decision_purge.py`):
every version and copy of the extractor's decisions, under every `memory_id` a key ever
held, removed when the document they were mined from is removed for privacy, and for a
provider's terms those of the rows any writer derived from such a decision.

Each statement names its group's identity (agent, user and session: the extractor's is
`lineage.EXTRACTOR_AGENT` with `'-'` and `'-'`), the group's literal keys, or every id the
purge read for them, so a repeat is a no-op and nothing of another writer's goes.
`loom.memory_versions`, `entity_edge_rows` and `entity_triple_rows` carry projections, so
they take a mutation (`ALTER TABLE ... DELETE`): sent only when the table holds a row of
the group and has no unfinished mutation, never waited for; `residue` says when they are
done. Every other table takes a lightweight delete waited for on every replica.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Literal

from server.core import ch_params
from server.core.ch import sequential_reads
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.vectors.index import state as index_state
from server.memory.domain.lineage import CASCADE_ACTOR, EXTRACTOR_AGENT
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store.rows import IdentityKey

# A writer's identity in a namespace: (agent, user_id, session_id).
Identity = tuple[str, str, str]
EXTRACTOR: Final[Identity] = (EXTRACTOR_AGENT, "-", "-")
# The promoted row at a key (`loom.shared`), whose vectors carry this identity.
SHARED: Final[Identity] = (SHARED_AGENT, "-", "-")

# Every table that holds an extractor decision's text, a copy of it, or what opens it,
# and how the purge removes it (tests/unit/test_decision_purge_coverage.py).
DECISION_PURGE_TABLES: Final = {
    "pg:loom.memory_current": "heads, in delete_pg_memory_keys",
    # pinned to pg_followers.delete_deliveries_sql in tests/unit/test_pg_authority.py
    "pg:loom.memory_deliveries": "the deliveries of the ids' revisions, in delete_pg_memory_keys",
    # by pg_followers.UNMARKED_CTE, checked in tests/integration/test_decision_purge.py
    "pg:loom.memory_unconfirmed": "the deleted revisions' markers, in delete_pg_memory_keys",
    "pg:loom.memory_usage_counters": "usage counters of the ids",
    # pinned equal to pg_followers.FOLLOWERS in tests/unit/test_pg_authority.py
    "pg:loom.memory_journal": "journal rows of the ids, in delete_pg_memory_keys",
    "pg:loom.memory_vector_stage": "staged vectors of the ids, in delete_pg_memory_keys",
    "pg:loom.memory_redactions": "redaction rows of the ids, in delete_pg_memory_keys",
    # pinned to pg_followers.DELETE_CONTENT_KEYS_SQL in tests/unit/test_pg_authority.py
    "pg:loom.content_keys": (
        "the ids' content keys, in delete_pg_memory_keys; the key partition's rewrite, before"
        " any edge is written deleted, drops them from its file (key_rewrite, in"
        " purge_decisions)"
    ),
    "pg:loom.records": "the extractor's decision heads of the keys, under each key's record lock",
    "pg:loom.record_fields": "the heads' field rows (ON DELETE CASCADE)",
    "pg:loom.jobs": (
        "a transfer payload's copy of an id, and a record.publish payload's rows of the record"
        " ids, scrubbed (jobs.scrub_memories)"
    ),
    "loom.memory_embeddings": "lightweight delete by identity and key, then the vectors request",
    "loom.memory_vectors": (
        "request_purge_within or request_purge(MEMORY_INDEX), by `vectors`: a purge rebuild"
        " drops the copies"
    ),
    "loom.memory_records": "the extractor identity's records of the keys",
    "loom.memory_record_versions": "the same, every version",
    "loom.memory_record_fields": "by the record ids read first",
    "loom.memory_record_conflicts": "conflicts naming the ids",
    "loom.memory_chunks": "a long value's chunks, by agent, user and parent_memory_key",
    "loom.memory_doc_stats": "lexical statistics, by identity and key",
    "loom.memory_reinforcement": "reinforcement rows, by identity and key",
    "loom.entity_type_rows": "entity type rows, by memory_id",
    "loom.entity_edge_rows": "ALTER TABLE ... DELETE by memory_id (projection by_fact)",
    "loom.entity_triple_rows": "ALTER TABLE ... DELETE by memory_id (projection by_fact)",
    "loom.entity_edge_memories": "key links, only for keys no other live row holds",
    "loom.entity_triple_memories": "key links, as entity_edge_memories",
    "loom.entity_edges": "edges every link of which was a purged key (graph_owned_only, by hash)",
    "loom.entity_triples": (
        "triples every link of which was a purged key (graph_owned_only, by hash)"
    ),
    "loom.entity_vectors": "by the extractor identity and key",
    "loom.memory_categories": "key links, as entity_edge_memories",
    "loom.derived_facts": "key links, as entity_edge_memories",
    "loom.memory_code_links": "code links, by memory_id",
    "loom.memory_event_refs": "event references, by memory_id",
    "loom.memory_instruction_refs": "instruction references, by memory_id",
    "loom.memory_belief_sources": "belief sources, by memory_id",
    "loom.code_answers": "cached answers whose memory_keys name a purged key",
    "loom.memory_ask_precedents": "precedents citing a purged key",
    "loom.memory_versions": (
        "ALTER TABLE ... DELETE (projection by_key); never awaited; residue-checked before"
        " the edges"
    ),
    "loom.decision_proposals": "every version of the keys' proposals, by identity and key",
    "loom.decision_reviews": (
        "review records of the purged decisions, by memory_id"
        " (decision_reviews.delete_by_memory_ids)"
    ),
    "loom.memory": "lightweight delete by identity and key, last",
    "loom.decision_sources": (
        "every edge of the key, in any state (refused included), written deleted with no"
        " text and no address once the residue check is clean; deleted outright for cause"
        " erasure (set_edge_state)"
    ),
}
# Tables naming a memory by key or id that the purge leaves, and why.
NOT_PURGED: Final = {
    "loom.agent_events": "event log rows name a key hash (decision:<hex>), never decision text",
    "loom.agent_events_private": "as agent_events: key hashes, never decision text",
    "loom.delete_version_checks": "bookkeeping of a delete's check, keys only, TTL",
    "loom.erasure_reversals": "an erasure's reversal record, keys only, TTL",
    "loom.knowledge_suite_results": "a regression suite's record of a key, no memory text",
    "loom.knowledge_suites": "a suite's definition names keys, no memory text",
    "loom.learnings_queue": "learning candidates are not extractor decisions",
    "loom.llm_response_cache": "7-day TTL; never served after the evidence changes",
    "loom.memory_chunk_sources": "conversation chunks' sources; extractor decisions have none",
    "loom.memory_code_link_queue": "a queue with a TTL, keys only",
    "loom.memory_projection_failures": "operator queue with a TTL, keys only",
    "loom.memory_suggestion_jobs": "a queue with a TTL, row ids only",
    "loom.memory_suggestion_rejections": (
        "refused suggestion fingerprints, no text; erased by link_suggestions.delete"
    ),
    "loom.memory_suggestions": (
        "suggested links and kinds, never extractor decisions; erased by link_suggestions.delete"
    ),
    "loom.memory_served_daily": "usage counts by id, no content",
    "loom.memory_usage_events": "usage events by id, no content",
    "loom.memory_usage_totals": "usage totals by id, no content",
    "loom.memory_user_corrections": "a person's correction of their own memories",
    "loom.memory_webhook_outbox": "delivery queue with a TTL",
    "loom.procedure_runs": "runs of procedures, never extractor decisions",
    "loom.shared": "a promoted copy is a person's write (memory.promote)",
    "loom.shared_versions": "history of promoted copies, as loom.shared",
}
# Every table that holds a row any writer derived from a decision a provider's terms
# purge, a copy of it, or what opens it, and how the derived purge removes it: the
# decision purge's statements bound to the row's identity, records of any schema, and the
# tables `NOT_PURGED` leaves only because they hold no extractor decision.
DERIVED_PURGE_TABLES: Final = {
    **{t: why for t, why in DECISION_PURGE_TABLES.items() if t != "loom.decision_sources"},
    "pg:loom.records": "the identity's record heads of the keys, any schema, under each key's lock",
    "pg:loom.jobs": (
        "a transfer payload's copy of an id, a record.publish payload's rows of the record ids"
        " and a shared.publish payload's versions of a promoted head, scrubbed"
        " (jobs.scrub_memories)"
    ),
    "pg:loom.shared_current": "a promoted row's head, by its id, in delete_pg_memory_keys",
    "pg:loom.shared_sources": "the promoted head's sources (ON DELETE CASCADE)",
    "loom.memory_records": "the identity's records of the keys, any schema",
    "loom.entity_vectors": "by the identity and key",
    "loom.shared": "the promoted row at the key, in the group of the shared identity",
    "loom.shared_versions": "the promoted row's history, as loom.shared",
    "loom.memory_chunk_sources": "a long value's chunk sources, by agent, session and key",
    "loom.memory_user_corrections": "the corrections naming the identity and key",
    "loom.memory_suggestions": (
        "every version of a suggestion naming the identity's row at a key, or a key at an end"
        " or as its target, by fingerprint"
    ),
    "loom.memory_suggestion_rejections": "the rejections of those suggestions, by fingerprint",
    "loom.procedure_runs": "the run ledger of a procedure at the key",
    "loom.learnings_queue": "the learning candidates at the key",
}
# Tables naming a memory by key or id that the derived purge leaves, and why: the
# `NOT_PURGED` reasons that hold for any writer, and the lineage edges.
DERIVED_NOT_PURGED: Final = {
    **{t: why for t, why in NOT_PURGED.items() if t not in DERIVED_PURGE_TABLES},
    "loom.decision_sources": (
        "a derived extractor decision's edges quote its own document; the cascade drops them"
        " once that document goes"
    ),
}
# The tables a purge deletes from by mutation: each carries a projection.
MUTATION_TABLES: Final = ("memory_versions", "entity_edge_rows", "entity_triple_rows")
GROUP_KEYS: Final = 500  # not a setting: the keys one group's statements name

_NS: Final = "org = {org:String} AND namespace = {ns:String}"
_KEYS: Final = " AND memory_key IN {keys:Array(String)}"
# The group's identity in a namespace: a statement never reaches another writer's row.
_MINE: Final = (
    _NS + " AND agent = {agent:String} AND user_id = {user:String}"
    " AND session_id = {session:String}" + _KEYS
)
_IDS: Final = _NS + " AND memory_id IN {ids:Array(UUID)}"
_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"
# The group's records of the keys: a derived row's of any schema, the extractor's
# decision records only.
_WRITER: Final = (
    " AND identity_agent = {agent:String} AND user_id = {user:String}"
    " AND session_id = {session:String}" + _KEYS
)
_RECORDS: Final = _NS + _WRITER
_DECISION_RECORDS: Final = _NS + " AND schema_name = 'decision'" + _WRITER
# The record fields go first: the record ids read before any delete find them.
_RECORD_FIELDS: Final = (
    "loom.memory_record_fields",
    _NS + " AND record_id IN {record_ids:Array(UUID)}",
)
_RECORD_TABLES: Final = ("loom.memory_record_versions", "loom.memory_records")
# Each table a lightweight delete takes after the records, in order, with its rows of the
# group. A long value's chunks carry the session of their `memory.set`, not the row's.
_DELETES: Final = (
    (
        "loom.memory_record_conflicts",
        _NS + " AND (prior_memory_id IN {ids:Array(UUID)}"
        " OR incoming_memory_id IN {ids:Array(UUID)})",
    ),
    (
        "loom.memory_chunks",
        _NS + " AND agent = {agent:String} AND user_id = {user:String}"
        " AND parent_memory_key IN {keys:Array(String)}",
    ),
    ("loom.memory_doc_stats", _MINE),
    (
        "loom.memory_reinforcement",
        _NS + " AND agent = {agent:String} AND user_id = {user:String}" + _KEYS,
    ),
    ("loom.entity_type_rows", _IDS),
)
# The key-link tables, for the keys no other identity holds: a link names a key, no
# writer, so another writer's key keeps its links.
_LINKS: Final = (
    "loom.entity_edge_memories",
    "loom.entity_triple_memories",
    "loom.memory_categories",
    "loom.derived_facts",
)
# The deletes after the graph: the extractor's entity vectors, by-id refs, and the caches
# that cite a purged key.
_AFTER_GRAPH: Final = (
    (
        "loom.entity_vectors",
        _NS + " AND agent = {agent:String} AND user_id = {user:String}" + _KEYS,
    ),
    ("loom.memory_code_links", _IDS),
    ("loom.memory_event_refs", _IDS),
    ("loom.memory_instruction_refs", _IDS),
    ("loom.memory_belief_sources", _IDS),
    ("loom.code_answers", _NS + " AND hasAny(memory_keys, {keys:Array(String)})"),
    (
        "loom.memory_ask_precedents",
        _NS + " AND hasAny(arrayConcat(window_keys, cited_keys), {keys:Array(String)})",
    ),
    ("loom.decision_proposals", _MINE),
)
# Each graph table, its key-link table and the columns of its graph key: constants, never
# input.
GRAPH_PAIRS: Final = (
    ("loom.entity_edges", "loom.entity_edge_memories", "entity_a, entity_b"),
    ("loom.entity_triples", "loom.entity_triple_memories", "subject, relation, object"),
)


# The tables only a derived row fills, by its identity and key, or by the key alone where a
# table names no writer: a procedure's runs and the learning candidates of the key.
_DERIVED_DELETES: Final = (
    (
        "loom.memory_chunk_sources",
        _NS + " AND agent = {agent:String} AND session_id = {session:String}" + _KEYS,
    ),
    ("loom.memory_user_corrections", _MINE),
    ("loom.procedure_runs", _NS + _KEYS),
    ("loom.learnings_queue", _NS + _KEYS),
)
# The promoted row at a key and its history, which the shared identity's group takes.
_SHARED_TABLES: Final = ("loom.shared", "loom.shared_versions")
# The suggestions naming a purged row: under its identity and key, or a purged key at an
# end or as the target. No FINAL, so a match on any version counts.
_SUGGESTIONS_OF: Final = (
    f"SELECT DISTINCT fingerprint FROM loom.memory_suggestions WHERE {_NS}"
    " AND ((agent = {agent:String} AND user_id = {user:String}"
    " AND session_id = {session:String} AND memory_key IN {keys:Array(String)})"
    " OR from_key IN {keys:Array(String)} OR to_key IN {keys:Array(String)}"
    " OR target_key IN {keys:Array(String)})"
)
_SUGGESTION_TABLES: Final = ("loom.memory_suggestions", "loom.memory_suggestion_rejections")


def _scope(
    org: str, namespace: str, keys: Sequence[str], identity: Identity = EXTRACTOR
) -> dict[str, Any]:
    agent, user_id, session_id = identity
    return {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "user": user_id,
        "session": session_id,
        "keys": sorted(set(keys)),
    }


def _all_ids(ids: Mapping[str, Collection[str]]) -> list[str]:
    return sorted({str(i) for held in ids.values() for i in held})


async def incarnations(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> dict[str, set[str]]:
    """Every `memory_id` each key held in `loom.memory_versions`, every version read (no
    FINAL): a write over a tombstoned head draws a new id, so a key mined again after a
    retire has one per incarnation. Read with sequential consistency."""
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            "SELECT memory_key, groupUniqArray(toString(memory_id)) AS ids"
            f" FROM loom.memory_versions WHERE {_MINE} GROUP BY memory_key",
            _scope(org, namespace, keys, identity),
            "keys",
        )
    return {str(r["memory_key"]): {str(i) for i in r["ids"]} for r in rows}


async def record_ids(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    derived: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, set[str]]:
    """The records of each key, every version, by record id: the extractor's decision
    records, or with `derived` the identity's of any schema."""
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            "SELECT memory_key, groupUniqArray(toString(record_id)) AS ids"
            f" FROM loom.memory_record_versions WHERE {_RECORDS if derived else _DECISION_RECORDS}"
            " GROUP BY memory_key",
            _scope(org, namespace, keys, identity),
            "keys",
        )
    return {str(r["memory_key"]): {str(i) for i in r["ids"]} for r in rows}


async def shared_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> set[str]:
    """Of `keys`, those another identity holds live: their links stay."""
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"SELECT DISTINCT memory_key FROM loom.memory FINAL WHERE {_NS}{_KEYS}"
            " AND tombstoned_at IS NULL AND NOT (agent = {agent:String}"
            " AND user_id = {user:String} AND session_id = {session:String})",
            _scope(org, namespace, keys, identity),
            "keys",
        )
    return {str(r["memory_key"]) for r in rows}


async def identities_at(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> list[IdentityKey]:
    """Every identity holding a row at `keys` in `loom.memory`, a tombstone or an older
    version included (no FINAL), and the shared identity at each key `loom.shared` holds:
    one keyed statement a slice of the keys at a time, read with sequential consistency."""
    with sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"SELECT DISTINCT agent, user_id, session_id, memory_key FROM loom.memory WHERE {_NS}"
            f"{_KEYS} UNION DISTINCT SELECT {{shared:String}}, '-', '-', memory_key"
            f" FROM loom.shared WHERE {_NS}{_KEYS}",
            {"org": org, "ns": namespace, "shared": SHARED_AGENT, "keys": sorted(set(keys))},
            "keys",
        )
    return sorted(
        {
            (
                org,
                namespace,
                str(r["agent"]),
                str(r["user_id"]),
                str(r["session_id"]),
                str(r["memory_key"]),
            )
            for r in rows
        }
    )


async def unfinished_mutations(
    *, tables: Sequence[str] = MUTATION_TABLES, ch: _CHClient | None = None
) -> dict[str, int]:
    """Unfinished mutations of each table, any writer's; a table with none is absent."""
    rows = await (ch or _default_client()).query_all(
        "SELECT table, count() AS n FROM system.mutations WHERE database = currentDatabase()"
        " AND is_done = 0 AND table IN {tables:Array(String)} GROUP BY table",
        {"tables": list(tables)},
    )
    return {str(r["table"]): int(r["n"]) for r in rows}


_HOLDS: Final = {
    "memory_versions": f"SELECT 1 FROM loom.memory_versions WHERE {_MINE} LIMIT 1",
    "entity_edge_rows": f"SELECT 1 FROM loom.entity_edge_rows WHERE {_IDS} LIMIT 1",
    "entity_triple_rows": f"SELECT 1 FROM loom.entity_triple_rows WHERE {_IDS} LIMIT 1",
}


async def holds_rows(
    table: str,
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> bool:
    """Whether a mutation table still holds a row of the group: `memory_versions` by the
    keys, the entity tables by every id of every key. Sequential."""
    params = {**_scope(org, namespace, keys, identity), "ids": _all_ids(ids)}
    if table != "memory_versions" and not params["ids"]:
        return False
    with sequential_reads():
        return bool(await (ch or _default_client()).query_all(_HOLDS[table], params))


async def delete_embeddings(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> None:
    """The keys' embedding rows, then the request that drops their copies in the memory
    index: `window` joins the namespace's purge window (closed no later than `due_by`),
    `now` asks for the rebuild at the next audit."""
    client = ch or _default_client()
    await client.execute(
        f"DELETE FROM loom.memory_embeddings WHERE {_MINE}{_SYNC}",
        _scope(org, namespace, keys, identity),
    )
    if vectors == "window":
        await index_state.request_purge_within(
            MEMORY_INDEX, org, namespace, actor=CASCADE_ACTOR, due_by=due_by, ch=client
        )
    else:
        await index_state.request_purge(
            MEMORY_INDEX, org, namespace, actor=CASCADE_ACTOR, ch=client
        )


async def delete_rows(
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    records: Collection[str],
    *,
    identity: Identity = EXTRACTOR,
    derived: bool = False,
    ch: _CHClient | None = None,
) -> int:
    """The lightweight deletes before the entity mutations: records (with `derived`, of
    any schema), conflicts, chunks, statistics, reinforcement and entity type rows.
    Answers the statements sent."""
    client = ch or _default_client()
    params = {
        **_scope(org, namespace, keys, identity),
        "ids": _all_ids(ids),
        "record_ids": sorted(records),
    }
    of_records = _RECORDS if derived else _DECISION_RECORDS
    sent = 0
    for table, where in (_RECORD_FIELDS, *((t, of_records) for t in _RECORD_TABLES), *_DELETES):
        if ("{ids:" in where and not params["ids"]) or (
            "{record_ids:" in where and not params["record_ids"]
        ):
            continue
        await client.execute(f"DELETE FROM {table} WHERE {where}{_SYNC}", params)
        sent += 1
    return sent


async def delete_entity_rows(
    org: str, namespace: str, ids: Mapping[str, Collection[str]], *, ch: _CHClient | None = None
) -> list[str]:
    """The mutation of each entity table holding a row of the ids and running none:
    never waited for. Answers the tables sent."""
    client = ch or _default_client()
    params = {"org": org, "ns": namespace, "ids": _all_ids(ids)}
    if not params["ids"]:
        return []
    running = await unfinished_mutations(tables=MUTATION_TABLES[1:], ch=client)
    sent: list[str] = []
    if "entity_edge_rows" not in running and await holds_rows(
        "entity_edge_rows", org, namespace, [], ids, ch=client
    ):
        await client.execute(f"ALTER TABLE loom.entity_edge_rows DELETE WHERE {_IDS}", params)
        sent.append("entity_edge_rows")
    if "entity_triple_rows" not in running and await holds_rows(
        "entity_triple_rows", org, namespace, [], ids, ch=client
    ):
        await client.execute(f"ALTER TABLE loom.entity_triple_rows DELETE WHERE {_IDS}", params)
        sent.append("entity_triple_rows")
    return sent


async def graph_owned_only(
    pair: tuple[str, str, str],
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[int]:
    """The hashes of the graph keys of `pair` every link of which is one of `keys`: those
    no other key's link keeps. Read right before their delete."""
    _, links, cols = pair
    if not keys:
        return []
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT cityHash64(namespace, {cols}) AS h FROM {links} FINAL WHERE {_NS}"
            f" AND ({cols}) IN (SELECT {cols} FROM {links} WHERE {_NS}"
            " AND memory_key IN {keys:Array(String)})"
            f" GROUP BY namespace, {cols}"
            " HAVING countIf(memory_key IN {keys:Array(String)}) > 0"
            " AND countIf(memory_key NOT IN {keys:Array(String)}) = 0",
            {"org": org, "ns": namespace, "keys": sorted(set(keys))},
        )
    return sorted(int(r["h"]) for r in rows)


async def delete_graph(
    pair: tuple[str, str, str],
    org: str,
    namespace: str,
    owned: Sequence[int],
    *,
    ch: _CHClient | None = None,
) -> int:
    """The graph rows `graph_owned_only` named, by hash; both graph tables carry no
    projection. Answers the statements sent."""
    table, _, cols = pair
    client = ch or _default_client()
    sent = 0
    for part in ch_params.chunks(list(owned)):
        await client.execute(
            f"DELETE FROM {table} WHERE {_NS}"
            f" AND cityHash64(namespace, {cols}) IN {{owned:Array(UInt64)}}{_SYNC}",
            {"org": org, "ns": namespace, "owned": part},
        )
        sent += 1
    return sent


async def delete_links(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The key links of `keys`, the group's keys no other identity holds."""
    if not keys:
        return 0
    client = ch or _default_client()
    for table in _LINKS:
        await client.execute(
            f"DELETE FROM {table} WHERE {_NS} AND memory_key IN {{keys:Array(String)}}{_SYNC}",
            {"org": org, "ns": namespace, "keys": sorted(set(keys))},
        )
    return len(_LINKS)


async def delete_after_graph(
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> int:
    """The identity's entity vectors, the by-id refs, the cached answers and precedents
    citing a key, and the keys' proposals. Answers the statements sent."""
    client = ch or _default_client()
    params = {**_scope(org, namespace, keys, identity), "ids": _all_ids(ids)}
    sent = 0
    for table, where in _AFTER_GRAPH:
        if "{ids:" in where and not params["ids"]:
            continue
        await client.execute(f"DELETE FROM {table} WHERE {where}{_SYNC}", params)
        sent += 1
    return sent


async def delete_versions(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> None:
    """The mutation of the keys' history, never waited for: the caller sends it once no
    entity table holds a row of their ids, since until it finishes the history is what
    names every id."""
    await (ch or _default_client()).execute(
        f"ALTER TABLE loom.memory_versions DELETE WHERE {_MINE}",
        _scope(org, namespace, keys, identity),
    )


async def delete_derived(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity,
    ch: _CHClient | None = None,
) -> int:
    """The tables only a derived row fills: for the shared identity the promoted rows of
    the keys and their history, for any other its chunk sources and corrections and the
    keys' procedure runs and learning candidates; for either, every version of each
    suggestion naming the row and the rejections of those suggestions. Answers the
    statements sent."""
    client = ch or _default_client()
    params = _scope(org, namespace, keys, identity)
    deletes = [(t, _NS + _KEYS) for t in _SHARED_TABLES] if identity == SHARED else _DERIVED_DELETES
    for table, where in deletes:
        await client.execute(f"DELETE FROM {table} WHERE {where}{_SYNC}", params)
    return len(deletes) + await _delete_suggestions(client, params)


async def _delete_suggestions(client: _CHClient, params: dict[str, Any]) -> int:
    """Every version of each suggestion `_SUGGESTIONS_OF` finds, and its rejections, by
    fingerprint: a version names only the row of its own write, so deleting the matching
    versions alone would let FINAL serve an older one again. Answers the statements sent."""
    with sequential_reads():
        found = await query_all_sliced(client, _SUGGESTIONS_OF, params, "keys")
    # A FixedString is read as bytes, whose str() would bind its repr.
    prints = sorted({hash_text(r["fingerprint"]) for r in found})
    sent = 0
    for part in ch_params.chunks(prints):
        for table in _SUGGESTION_TABLES:
            await client.execute(
                f"DELETE FROM {table} WHERE {_NS}"
                f" AND fingerprint IN {{prints:Array(FixedString(64))}}{_SYNC}",
                {"org": params["org"], "ns": params["ns"], "prints": part},
            )
            sent += 1
    return sent


async def delete_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> None:
    """The keys' `loom.memory` rows, last."""
    await (ch or _default_client()).execute(
        f"DELETE FROM loom.memory WHERE {_MINE}{_SYNC}", _scope(org, namespace, keys, identity)
    )


async def residue(
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Rows each key has left in `loom.memory`, `loom.memory_versions` and the two entity
    row tables, every incarnation's id counting for its key, and for the shared identity
    in `loom.shared` and its history. Sequential, no FINAL; a key with none is absent."""
    client = ch or _default_client()
    params = {**_scope(org, namespace, keys, identity), "ids": _all_ids(ids)}
    owner = {str(i): key for key, held in ids.items() for i in held}
    left: dict[str, int] = defaultdict(int)
    by_key = [("loom.memory", _MINE), ("loom.memory_versions", _MINE)]
    if identity == SHARED:
        by_key += [(t, _NS + _KEYS) for t in _SHARED_TABLES]
    with sequential_reads():
        for table, where in by_key:
            for r in await client.query_all(
                f"SELECT memory_key, count() AS n FROM {table} WHERE {where} GROUP BY memory_key",
                params,
            ):
                left[str(r["memory_key"])] += int(r["n"])
        if params["ids"]:
            for table in ("loom.entity_edge_rows", "loom.entity_triple_rows"):
                for r in await client.query_all(
                    f"SELECT toString(memory_id) AS id, count() AS n FROM {table}"
                    f" WHERE {_IDS} GROUP BY memory_id",
                    params,
                ):
                    if (key := owner.get(str(r["id"]))) is not None:
                        left[key] += int(r["n"])
    return {key: n for key, n in left.items() if n}


# The tables a speaker erasure's census counts a purged decision's rows in, by key.
RESIDUE_TABLES: Final = ("loom.memory", "loom.memory_versions", "loom.decision_reviews")


async def rows_left(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Rows of these extractor keys still in each table of `RESIDUE_TABLES`, every
    version (no FINAL), one count() each, read with sequential consistency; a table with
    none is absent."""
    client = ch or _default_client()
    params = _scope(org, namespace, keys)
    out: dict[str, int] = {}
    with sequential_reads():
        for table in RESIDUE_TABLES:
            r = await client.query_one(f"SELECT count() AS n FROM {table} WHERE {_MINE}", params)
            if n := int((r or {}).get("n") or 0):
                out[table] = n
    return out
