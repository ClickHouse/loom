"""The ClickHouse statements of a mined decision moved from one store of its collection to
the other (`server/memory/app/decision_moves.py`): the read of the decisions a source's
documents hold edges to, the reads of what a move copies through a writer's own path
(versions, embeddings, chunks, proposals), and the copies no other writer owns, each an
`INSERT ... SELECT` of the source namespace's rows with the namespace replaced and every
other column kept, the memory id among them.

Each copy is keyed: the `ReplacingMergeTree` tables keep one row a key and version, so a
repeat lands on the rows it wrote, and the review records, a plain `MergeTree`, are
copied only where the target holds no review of that id. The edges are copied last, in one
statement, so a target that holds edges of the key holds every other copied row too."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_rederive import PENDING as REDERIVE_PENDING
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_ROWS_SQL
from server.memory.domain.set_chunk_session import set_chunk_session_id

# not a setting: the decisions one source's documents hold edges to in one store; a store
# past it is a defect, not a page
SOURCE_KEYS_MAX: Final = 100_000
# not a setting: the versions one decision key holds; a key past it is a defect
KEY_VERSIONS_MAX: Final = 10_000

_FROM: Final = "org = {org:String} AND namespace = {ns:String}"
# The extractor's rows of the key in the source namespace.
_OWN_KEY: Final = f"{_FROM} AND {EXTRACTOR_ROWS_SQL} AND memory_key = {{key:String}}"
_OF_IDS: Final = f"{_FROM} AND memory_id IN {{ids:Array(UUID)}}"

_SOURCE_KEYS: Final = f"""
SELECT DISTINCT memory_key
FROM loom.decision_sources FINAL
WHERE {_FROM} AND {EXTRACTOR_ROWS_SQL}
  AND doc_namespace = {{ns:String}}
  AND source_name = {{name:String}}
  AND state IN {{states:Array(String)}}
ORDER BY memory_key
LIMIT {{lim:UInt32}}"""
_VERSIONS: Final = f"""
SELECT version
FROM loom.memory_versions FINAL
WHERE {_OWN_KEY}
ORDER BY version
LIMIT {{lim:UInt32}}"""
_EDGES_HELD: Final = f"SELECT count() AS n FROM loom.decision_sources FINAL WHERE {_OWN_KEY}"
_EMBEDDINGS: Final = f"SELECT * FROM loom.memory_embeddings FINAL WHERE {_OWN_KEY}"
# A long value's chunks carry the session of their memory.set and its key as their parent.
_CHUNKS: Final = f"""
SELECT * FROM loom.memory_chunks FINAL
WHERE {_FROM} AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-'
  AND session_id = {{session:String}} AND parent_memory_key = {{key:String}}"""
_PROPOSALS: Final = f"SELECT * FROM loom.decision_proposals FINAL WHERE {_OWN_KEY}"


def _copy(table: str, where: str, *, final: bool = True) -> str:
    """The rows of `table` that `where` names in the source namespace, again in the target
    ({to}), every other column kept."""
    return (
        f"INSERT INTO {table} SELECT * REPLACE ({{to:String}} AS namespace) "
        f"FROM {table}{' FINAL' if final else ''} WHERE {where}"
    )


# The rows copied by the decision's key: its lexical statistics and its pending
# re-derivations (an ended one stays with its removal's counts at the source), and its
# reinforcement row, which names no session.
_BY_KEY: Final = (
    _copy("loom.memory_doc_stats", _OWN_KEY),
    _copy(
        "loom.memory_reinforcement",
        f"{_FROM} AND agent = '{EXTRACTOR_AGENT}' AND user_id = '-'"
        " AND memory_key = {key:String}",
    ),
    _copy("loom.decision_rederivations", f"{_OWN_KEY} AND state = '{REDERIVE_PENDING}'"),
)
# The reference rows copied by every memory id the key held.
_BY_IDS: Final = tuple(
    _copy(table, _OF_IDS)
    for table in (
        "loom.memory_code_links",
        "loom.memory_event_refs",
        "loom.memory_instruction_refs",
        "loom.memory_change_requests",
        "loom.memory_belief_sources",
    )
)
# Review records, a plain MergeTree: only those the target holds no copy of.
_REVIEWS: Final = _copy(
    "loom.decision_reviews",
    f"{_OF_IDS} AND review_id NOT IN (SELECT review_id FROM loom.decision_reviews"
    " WHERE org = {org:String} AND namespace = {to:String} AND memory_id IN {ids:Array(UUID)})",
    final=False,
)
# The edges, last, with the scope the moved records name.
_EDGES: Final = (
    "INSERT INTO loom.decision_sources SELECT * REPLACE ({to:String} AS namespace,"
    f" {{scope:String}} AS scope) FROM loom.decision_sources FINAL WHERE {_OWN_KEY}"
)


def _params(org: str, namespace: str, memory_key: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "key": memory_key}


async def source_keys(
    org: str,
    namespace: str,
    source_name: str,
    states: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """The keys of the extractor's decisions of `namespace` with an edge in one of `states`
    from a document of `source_name` in that namespace."""
    rows = await (ch or _default_client()).query_all(
        _SOURCE_KEYS,
        {
            "org": org,
            "ns": namespace,
            "name": source_name,
            "states": sorted(states),
            "lim": SOURCE_KEYS_MAX,
        },
    )
    return [str(r["memory_key"]) for r in rows]


async def memory_versions(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[int]:
    """Every version of the extractor's key in `namespace`, oldest first."""
    rows = await (ch or _default_client()).query_all(
        _VERSIONS, _params(org, namespace, memory_key) | {"lim": KEY_VERSIONS_MAX}
    )
    return [int(r["version"]) for r in rows]


async def holds_edges(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether `namespace` holds an edge of the extractor's key, in any state."""
    rows = await (ch or _default_client()).query_all(
        _EDGES_HELD, _params(org, namespace, memory_key)
    )
    return bool(rows and int(rows[0]["n"]))


async def embedding_rows(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The extractor's search documents of the key in `namespace`, every column."""
    return list(
        await (ch or _default_client()).query_all(_EMBEDDINGS, _params(org, namespace, memory_key))
    )


async def chunk_rows(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The chunks of the extractor's long value at the key in `namespace`, every column."""
    params = _params(org, namespace, memory_key) | {"session": set_chunk_session_id(memory_key)}
    return list(await (ch or _default_client()).query_all(_CHUNKS, params))


async def proposal_rows(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every proposal of the extractor's key in `namespace`, in any state, every column."""
    return list(
        await (ch or _default_client()).query_all(_PROPOSALS, _params(org, namespace, memory_key))
    )


async def insert_proposals(
    rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """Proposal rows written as given."""
    if rows:
        await (ch or _default_client()).insert("loom.decision_proposals", [dict(r) for r in rows])


async def copy_rows(
    org: str,
    memory_key: str,
    memory_ids: Collection[str],
    *,
    from_namespace: str,
    to_namespace: str,
    ch: _CHClient | None = None,
) -> None:
    """The rows of the key no writer's own path copies, again in `to_namespace`: its review
    records, lexical statistics, reinforcement row, pending re-derivations and the
    reference rows of every id in `memory_ids`."""
    client = ch or _default_client()
    params = _params(org, from_namespace, memory_key) | {"to": to_namespace}
    for sql in _BY_KEY:
        await client.execute(sql, params)
    ids = sorted(set(memory_ids))
    if ids:
        for sql in (*_BY_IDS, _REVIEWS):
            await client.execute(sql, params | {"ids": ids})


async def copy_edges(
    org: str,
    memory_key: str,
    *,
    from_namespace: str,
    to_namespace: str,
    scope: str,
    ch: _CHClient | None = None,
) -> None:
    """Every edge of the extractor's key, in any state, again in `to_namespace` with
    `scope`: one statement, the move's last copy."""
    await (ch or _default_client()).execute(
        _EDGES, _params(org, from_namespace, memory_key) | {"to": to_namespace, "scope": scope}
    )


__all__ = [
    "KEY_VERSIONS_MAX",
    "SOURCE_KEYS_MAX",
    "chunk_rows",
    "copy_edges",
    "copy_rows",
    "embedding_rows",
    "holds_edges",
    "insert_proposals",
    "memory_versions",
    "proposal_rows",
    "source_keys",
]
