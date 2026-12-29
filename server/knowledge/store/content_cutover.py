"""The statements of the content tier's cutover copy (server/knowledge/app/content_cutover.py,
docs/architecture/content-shards.md#the-cutover-copy): what it reads of main's documents,
sources and sync state, its progress rows, and the counts and checksums its verify reads
off a shard. Only under the Postgres authority, and only the cutover calls it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple
from uuid import UUID

from server.core import ch, pg
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.content_cutover import OldChunk, OldVersion
from server.knowledge.domain.hidden_text import ChunkMark

# The cutover's progress rows, in `loom.cursors`: a namespace's row reads `DONE` once its
# copy verified.
CONSUMER: Final = "content_cutover"
DONE: Final = "done"

# The namespaces of an org the cutover places: the registered ones, and any a document head
# or a source's sync state names.
_NAMESPACES = """
SELECT namespace FROM loom.namespaces WHERE org = $1
UNION SELECT DISTINCT namespace FROM loom.knowledge_heads WHERE org = $1
UNION SELECT DISTINCT namespace FROM loom.cursors WHERE org = $1 AND consumer = $2
ORDER BY 1
"""
# A page of a namespace's document heads in address order, deleted ones included.
_HEAD_PAGE = """
SELECT source_uri, version, revision, deleted, committed_at FROM loom.knowledge_heads
WHERE org = $1 AND namespace = $2 AND source_uri > $3 ORDER BY source_uri LIMIT $4
"""
_HEAD_COUNT = "SELECT count(*) FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2"
# The live sources of a namespace by name, each with whether its writer classes its lists.
_SOURCES = """
SELECT name, source_id, credential_mode FROM loom.knowledge_sources
WHERE org = $1 AND namespace = $2 AND active AND NOT pending_delete
"""
_PROGRESS = """
SELECT value FROM loom.cursors
WHERE org = $1 AND consumer = $2 AND namespace = $3 AND scope = ''
"""
_SET_PROGRESS = """
INSERT INTO loom.cursors (org, consumer, namespace, scope, value) VALUES ($1, $2, $3, '', $4)
ON CONFLICT (org, consumer, namespace, scope)
DO UPDATE SET value = EXCLUDED.value, updated_at = clock_timestamp()
"""
# A source sync consumer's heads in a namespace, and a page of one head's members.
_SCOPES = """
SELECT scope, source_id FROM loom.cursors
WHERE org = $1 AND consumer = $2 AND namespace = $3 ORDER BY scope
"""
_MEMBERS = """
SELECT map, entry, member FROM loom.cursor_entries
WHERE org = $1 AND consumer = $2 AND namespace = $3 AND scope = $4 AND (map, entry) > ($5, $6)
ORDER BY map, entry LIMIT $7
"""
# Every chunk row main keeps of the sources asked for under the served model, one per
# (version, chunk), less those an erasure stamped: the provider vector cut to the content
# width, and only for the head's own version, which alone keeps vectors.
_CHUNKS = (
    "/* cutover:main_chunks */ SELECT source_uri, doc_version, chunk_idx, content, context, "
    "chunk_metadata, hidden, hidden_reason, hidden_passage, ingested_at, agent, user_id, "
    "session_id, source_class, author_kind, "
    "if((source_uri, doc_version) IN {heads:Array(Tuple(String, UInt64))}, "
    "CAST(arraySlice(embedding, 1, {dims:UInt32}) AS Array(Float32)), []) AS embedding "
    "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_model = {model:String} AND source_uri IN {uris:Array(String)} "
    "AND doc_superseded_at IS NULL "
    "ORDER BY source_uri, doc_version, chunk_idx LIMIT 1 BY source_uri, doc_version, chunk_idx"
)
# The columns of a version's head its chunk rows name.
_WHO: Final = ("agent", "user_id", "session_id", "source_class", "author_kind")
# The verify's reads of one namespace on its shard, every row as inserted (no FINAL): the
# heads by state with their checksum (`content_cutover.checksum`), the documents, and the
# rows of the other tables it counts.
HEAD_SUMS: Final = (
    "/* content:cutover_verify */ SELECT toString(state) AS state, count() AS n, "
    "sum(reinterpretAsUInt64(substring(SHA256(concat(doc_key, '\\x1f', "
    "toString(content_version), '\\x1f', toString(state), '\\x1f', content_sha256)), 1, 8))) "
    "AS checksum FROM heads WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "GROUP BY state"
)
_DOCUMENTS = (
    "/* content:cutover_verify */ SELECT uniqExact(doc_key) AS n FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
)
_ROWS = (
    "/* content:cutover_verify */ SELECT count() AS n FROM {table:Identifier} "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
)
_BY_MODEL = (
    "/* content:cutover_verify */ SELECT model, count() AS n FROM {table:Identifier} "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY model"
)


async def namespaces(org: str, sync_consumer: str) -> list[str]:
    """The namespaces of `org` the cutover places, in name order."""
    return [str(r["namespace"]) for r in await pg.fetch(_NAMESPACES, org, sync_consumer)]


async def done(org: str, namespace: str) -> bool:
    """Whether the namespace's copy verified."""
    return bool(await pg.fetchval(_PROGRESS, org, CONSUMER, namespace) == DONE)


async def set_done(org: str, namespace: str) -> None:
    """Record the namespace's copy as verified."""
    async with pg.transaction() as conn:
        await conn.execute(_SET_PROGRESS, org, CONSUMER, namespace, DONE)


class PageHead(NamedTuple):
    """A document head as the cutover pages them: its address, version, revision, whether
    it is deleted and when it was committed."""

    source_uri: str
    version: int
    revision: int
    deleted: bool
    committed_at: datetime


async def head_page(org: str, namespace: str, after: str, limit: int) -> list[PageHead]:
    """Up to `limit` of the namespace's document heads past address `after`, deleted ones
    included, in address order."""
    rows = await pg.fetch(_HEAD_PAGE, org, namespace, after, limit)
    return [
        PageHead(
            str(r["source_uri"]),
            int(r["version"]),
            int(r["revision"]),
            bool(r["deleted"]),
            r["committed_at"].astimezone(UTC).replace(tzinfo=None),
        )
        for r in rows
    ]


async def head_count(org: str, namespace: str) -> int:
    """The namespace's document heads in Postgres, deleted ones included."""
    return int(await pg.fetchval(_HEAD_COUNT, org, namespace) or 0)


async def sources(org: str, namespace: str) -> dict[str, tuple[UUID, bool]]:
    """The namespace's live sources by name: each one's id, and whether its writer classes
    its lists (`source_access.classifies`)."""
    rows = await pg.fetch(_SOURCES, org, namespace)
    return {
        str(r["name"]): (UUID(str(r["source_id"])), r["credential_mode"] == "worker") for r in rows
    }


async def sync_scopes(org: str, namespace: str, consumer: str) -> list[tuple[str, str]]:
    """The consumer's heads in the namespace: each one's scope and source id."""
    rows = await pg.fetch(_SCOPES, org, consumer, namespace)
    return [(str(r["scope"]), str(r["source_id"])) for r in rows]


async def sync_members(
    org: str, namespace: str, consumer: str, scope: str, after: tuple[str, str], limit: int
) -> list[tuple[str, str, str]]:
    """Up to `limit` members of a head past `after` (map, entry), each (map, entry, member
    text), in key order."""
    rows = await pg.fetch(_MEMBERS, org, consumer, namespace, scope, *after, limit)
    return [(str(r["map"]), str(r["entry"]), str(r["member"])) for r in rows]


def _chunk(row: Mapping[str, Any]) -> OldChunk:
    meta = json.loads(str(row["chunk_metadata"] or "{}"))
    start = meta.get("char_start")
    mark = ChunkMark(str(row["hidden_reason"]), str(row["hidden_passage"]), int(row["hidden"]))
    return OldChunk(
        int(row["chunk_idx"]),
        str(row["content"]),
        str(row["context"]),
        int(start) if isinstance(start, int) else None,
        tuple(str(p) for p in meta.get("section_path") or ()),
        tuple(str(s) for s in meta.get("speakers") or ()),
        mark,
        tuple(row["embedding"] or ()),
    )


async def chunks(
    org: str,
    namespace: str,
    model: str,
    heads: Mapping[str, int],
    dims: int,
    *,
    client: _CHClient | None = None,
) -> dict[str, dict[int, OldVersion]]:
    """Every version main keeps of the sources of `heads` (source -> its head's version)
    under `model`, by source and version, each with its chunks in order and its embeddings
    cut to `dims` for the head's own version alone."""
    if not heads:
        return {}
    rows = await (client or _default_client()).query_all(
        _CHUNKS,
        {
            "org": org,
            "ns": namespace,
            "model": model,
            "uris": sorted(heads),
            "heads": sorted(heads.items()),
            "dims": dims,
        },
    )
    by_version: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for r in rows:
        by_version.setdefault((str(r["source_uri"]), int(r["doc_version"])), []).append(r)
    out: dict[str, dict[int, OldVersion]] = {}
    for (uri, version), found in by_version.items():
        meta = json.loads(str(found[0]["chunk_metadata"] or "{}"))
        at: datetime = min(r["ingested_at"] for r in found)
        who = {c: str(found[0][c]) for c in _WHO}
        out.setdefault(uri, {})[version] = OldVersion(
            version, at, int(meta.get("revision") or 0), tuple(_chunk(r) for r in found), who
        )
    return out


async def counts(c: ch.ContentShardClient, org_id: int, ns_id: int) -> dict[str, Any]:
    """What the verify compares of one namespace on its shard: its heads by state, each
    state's checksum, its documents, its segments, its `vectors` and `vector_codes` rows by
    model, and its `sync_entries` rows."""
    key = {"org_id": org_id, "ns_id": ns_id}
    heads = await c.query_all(HEAD_SUMS, key)
    by_model = {
        t: {str(r["model"]): int(r["n"]) for r in await c.query_all(_BY_MODEL, {**key, "table": t})}
        for t in ("vectors", "vector_codes")
    }
    rows = {
        t: int((await c.query_one(_ROWS, {**key, "table": t}) or {"n": 0})["n"])
        for t in ("segments", "sync_entries")
    }
    documents = await c.query_one(_DOCUMENTS, key)
    return {
        "heads": {str(r["state"]): int(r["n"]) for r in heads},
        "checksum": sum(int(r["checksum"]) for r in heads) % 2**64,
        "documents": int((documents or {"n": 0})["n"]),
        **rows,
        **by_model,
    }


__all__ = [
    "CONSUMER",
    "DONE",
    "HEAD_SUMS",
    "PageHead",
    "chunks",
    "counts",
    "done",
    "head_count",
    "head_page",
    "namespaces",
    "set_done",
    "sources",
    "sync_members",
    "sync_scopes",
]
