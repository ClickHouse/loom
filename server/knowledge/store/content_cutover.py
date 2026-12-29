"""The statements of the content tier's cutover copy (server/knowledge/app/content_cutover.py,
docs/architecture/content-shards.md#the-cutover-copy): what it reads of main's documents
and sources, the counts of main's chunks and vectors its verify expects, and the counts and
checksums its verify reads off a shard. Its progress rows and the sync state it copies are
`pg_cursors`'. Only under the Postgres authority, and only the cutover calls it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple
from uuid import UUID

from server.core import ch, pg, pg_cursors
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.content_cutover import (
    CHECKED_STATES,
    OldChunk,
    OldVersion,
    Sources,
)
from server.knowledge.domain.hidden_text import ChunkMark
from server.knowledge.domain.sealed_documents import CONTENT_BYTES
from server.knowledge.domain.vector_copy import complete, keyed_copy_sql, own_vectors_sql
from server.knowledge.store.pg_documents import decode_row

# The cutover's progress: a namespace's position under this consumer reads `DONE` once its
# copy verified (`pg_cursors.copy_position`).
CONSUMER: Final = "content_cutover"

# The namespaces of an org the cutover places beside those its sync state names: the
# registered ones, and any a document head names.
_NAMESPACES = """
SELECT namespace FROM loom.namespaces WHERE org = $1
UNION SELECT DISTINCT namespace FROM loom.knowledge_heads WHERE org = $1
ORDER BY 1
"""
# A page of a namespace's document heads in address order, deleted ones included: each with
# its row less its text's size, the version whose chunks it serves where its commit recorded
# them for its revision (`serving.serves`), and whether a delivery of its version is owed.
_HEAD_PAGE = """
SELECT h.source_uri, h.version, h.revision, h.deleted, h.committed_at,
    CASE WHEN h.chunks_revision = h.revision THEN h.chunks_version END AS chunks_version,
    h.row - $5::text AS row,
    COALESCE((SELECT NOT d.settled FROM loom.knowledge_deliveries d
        WHERE (d.org, d.namespace, d.source_uri, d.version)
            = (h.org, h.namespace, h.source_uri, h.version)), false) AS owed
FROM loom.knowledge_heads h
WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri > $3 ORDER BY h.source_uri LIMIT $4
"""
_HEAD_COUNT = "SELECT count(*) FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2"
# Every source of the namespace and of each namespace whose mirror it is, whatever its
# state: a mirrored source's copies live in its namespace's mirror, its registry row in the
# parent.
_SOURCES = """
SELECT namespace, name, source_id, credential_mode FROM loom.knowledge_sources
WHERE org = $1 AND (namespace = $2 OR namespace IN (
    SELECT m.namespace FROM loom.knowledge_mirrors m WHERE m.org = $1 AND m.mirror = $2))
"""
# Every chunk row main keeps of the sources asked for under the served model, one per
# (version, chunk), less those an erasure stamped. No vector: `_VECTORS` reads them.
_CHUNKS = (
    "/* cutover:main_chunks */ SELECT source_uri, doc_version, chunk_idx, content, context, "
    "chunk_metadata, hidden, hidden_reason, hidden_passage, ingested_at, agent, user_id, "
    "session_id, source_class, author_kind "
    "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_model = {model:String} AND source_uri IN {uris:Array(String)} "
    "AND doc_superseded_at IS NULL "
    "ORDER BY source_uri, doc_version, chunk_idx LIMIT 1 BY source_uri, doc_version, chunk_idx"
)
# The chunk rows of the versions asked for that a vector read picks (`keyed_copy_sql`), and
# with their own vectors for a derived shadow (`own_vectors_sql`).
_WHERE = (
    "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_model = {model:String} "
    "AND (source_uri, doc_version) IN {versions:Array(Tuple(String, UInt64))} "
    "AND doc_superseded_at IS NULL"
)
_PICK = f"SELECT embedding_model, embedding_dim, source_uri, chunk_idx, doc_version {_WHERE}"
_PICK_OWN = (
    f"SELECT embedding_model, embedding_dim, source_uri, chunk_idx, doc_version, embedding {_WHERE}"
)
_KEY = "k.source_uri AS source_uri, k.doc_version AS doc_version"
_CUT = "CAST(arraySlice({v}.embedding, 1, {{dims:UInt32}}) AS Array(Float32)) AS vector"
# Each chunk's vector, cut to the content width, of the versions asked for: from its copy
# row in `loom.chunk_ivf`, where a namespace keeps it once its chunk row holds none
# (`vector_copy.drops_vector`), and from the chunk row in a derived shadow, whose copy may
# lack it (`vector_copy.complete`).
_VECTORS = "/* cutover:main_vectors */ " + keyed_copy_sql(
    f"{_KEY}, k.chunk_idx AS chunk_idx, {_CUT.format(v='c')}",
    _PICK,
    namespace="{ns:String}",
    addresses="c.source_uri IN {uris:Array(String)}",
)
_OWN_VECTORS = "/* cutover:main_vectors */ " + own_vectors_sql(
    f"{_KEY}, k.chunk_idx AS chunk_idx, {_CUT.format(v='k')}", _PICK_OWN
)
# What the verify expects of the sources asked for, counted apart from the copy's reads:
# each version's chunks, and of the versions asked for the chunks that hold a vector.
_VERSIONS = (
    "/* cutover:main_tally */ SELECT source_uri, doc_version, uniqExact(chunk_idx) AS n "
    "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_model = {model:String} AND source_uri IN {uris:Array(String)} "
    "AND doc_superseded_at IS NULL GROUP BY source_uri, doc_version"
)
_EMBEDDED = (
    "/* cutover:main_tally */ SELECT source_uri, doc_version, count() AS n FROM ("
    + keyed_copy_sql(
        f"{_KEY}, k.chunk_idx",
        _PICK,
        namespace="{ns:String}",
        addresses="c.source_uri IN {uris:Array(String)}",
    )
    + ") GROUP BY source_uri, doc_version"
)
_OWN_EMBEDDED = (
    "/* cutover:main_tally */ SELECT source_uri, doc_version, count() AS n FROM ("
    + own_vectors_sql(f"{_KEY}, k.chunk_idx", _PICK_OWN)
    + ") GROUP BY source_uri, doc_version"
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


async def namespaces(org: str) -> list[str]:
    """The registered namespaces of `org` and those a document head names, in name order."""
    return [str(r["namespace"]) for r in await pg.fetch(_NAMESPACES, org)]


async def done(org: str, namespace: str) -> bool:
    """Whether the namespace's copy verified."""
    async with pg.connection() as conn:
        position = await pg_cursors.copy_position(conn, CONSUMER, org=org, namespace=namespace)
    return position == pg_cursors.DONE


async def set_done(org: str, namespace: str) -> None:
    """Record the namespace's copy as verified."""
    async with pg.transaction() as conn:
        await pg_cursors.set_record(conn, CONSUMER, pg_cursors.DONE, org=org, namespace=namespace)


class PageHead(NamedTuple):
    """A document head as the cutover pages them: its address, version, revision, whether
    it is deleted, when it was committed, the version whose chunks it serves where its
    commit recorded it, its row without its text, and whether its version's delivery is
    owed."""

    source_uri: str
    version: int
    revision: int
    deleted: bool
    committed_at: datetime
    chunks_version: int | None
    row: dict[str, Any]
    owed: bool


async def head_page(org: str, namespace: str, after: str, limit: int) -> list[PageHead]:
    """Up to `limit` of the namespace's document heads past address `after`, deleted ones
    included, in address order."""
    rows = await pg.fetch(_HEAD_PAGE, org, namespace, after, limit, CONTENT_BYTES)
    return [
        PageHead(
            str(r["source_uri"]),
            int(r["version"]),
            int(r["revision"]),
            bool(r["deleted"]),
            r["committed_at"].astimezone(UTC).replace(tzinfo=None),
            None if r["chunks_version"] is None else int(r["chunks_version"]),
            decode_row(dict(r["row"] or {})),
            bool(r["owed"]),
        )
        for r in rows
    ]


async def head_count(org: str, namespace: str) -> int:
    """The namespace's document heads in Postgres, deleted ones included."""
    return int(await pg.fetchval(_HEAD_COUNT, org, namespace) or 0)


async def sources(org: str, namespace: str) -> Sources:
    """The sources whose documents the namespace can hold (`content_cutover.Sources`): each
    one's id and whether its writer classes its lists (`source_access.classifies`)."""
    by_name: dict[str, tuple[UUID, bool]] = {}
    by_id: dict[str, tuple[UUID, bool]] = {}
    for r in await pg.fetch(_SOURCES, org, namespace):
        source = (UUID(str(r["source_id"])), r["credential_mode"] == "worker")
        by_id[str(source[0])] = source
        if r["namespace"] == namespace:
            by_name[str(r["name"])] = source
    return Sources(by_name, by_id)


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
    )


async def chunks(
    org: str,
    namespace: str,
    model: str,
    uris: Sequence[str],
    *,
    client: _CHClient | None = None,
) -> dict[str, dict[int, OldVersion]]:
    """Every version main keeps of the sources `uris` under `model`, by source and version,
    each with its chunks in order, without their vectors (`vectors`)."""
    if not uris:
        return {}
    rows = await (client or _default_client()).query_all(
        _CHUNKS, {"org": org, "ns": namespace, "model": model, "uris": sorted(uris)}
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


def _versions_params(
    org: str, namespace: str, model: str, versions: Sequence[tuple[str, int]]
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "uris": sorted({uri for uri, _ in versions}),
        "versions": sorted(set(versions)),
    }


async def vectors(
    org: str,
    namespace: str,
    model: str,
    versions: Sequence[tuple[str, int]],
    dims: int,
    *,
    client: _CHClient | None = None,
) -> dict[tuple[str, int, int], tuple[float, ...]]:
    """The vector of each chunk of the `versions`, `(source_uri, version)`, that holds one
    under `model`, cut to `dims`, by `(source_uri, version, chunk_idx)`."""
    if not versions:
        return {}
    sql = _VECTORS if complete(namespace) else _OWN_VECTORS
    params = {**_versions_params(org, namespace, model, versions), "dims": dims}
    rows = await (client or _default_client()).query_all(sql, params)
    return {
        (str(r["source_uri"]), int(r["doc_version"]), int(r["chunk_idx"])): tuple(r["vector"])
        for r in rows
    }


async def tally_versions(
    org: str, namespace: str, model: str, uris: Sequence[str], *, client: _CHClient | None = None
) -> dict[str, dict[int, int]]:
    """How many chunks main keeps of each version of the sources `uris` under `model`, by
    source and version: what the verify expects, counted apart from `chunks`."""
    if not uris:
        return {}
    rows = await (client or _default_client()).query_all(
        _VERSIONS, {"org": org, "ns": namespace, "model": model, "uris": sorted(uris)}
    )
    out: dict[str, dict[int, int]] = {}
    for r in rows:
        out.setdefault(str(r["source_uri"]), {})[int(r["doc_version"])] = int(r["n"])
    return out


async def tally_embedded(
    org: str,
    namespace: str,
    model: str,
    versions: Sequence[tuple[str, int]],
    *,
    client: _CHClient | None = None,
) -> dict[tuple[str, int], int]:
    """How many chunks of each of the `versions` hold a vector under `model`, where
    `vectors` reads them: what the verify expects, counted apart from `vectors`."""
    if not versions:
        return {}
    sql = _EMBEDDED if complete(namespace) else _OWN_EMBEDDED
    rows = await (client or _default_client()).query_all(
        sql, _versions_params(org, namespace, model, versions)
    )
    return {(str(r["source_uri"]), int(r["doc_version"])): int(r["n"]) for r in rows}


async def counts(c: ch.ContentShardClient, org_id: int, ns_id: int) -> dict[str, Any]:
    """What the verify compares of one namespace on its shard: its heads by state, the
    checksum of its live and deleted heads, its documents, its segments, its `vectors` and
    `vector_codes` rows by model, and its `sync_entries` rows."""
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
    checked = [r for r in heads if str(r["state"]) in CHECKED_STATES]
    return {
        "heads": {str(r["state"]): int(r["n"]) for r in heads},
        "checksum": sum(int(r["checksum"]) for r in checked) % 2**64,
        "documents": int((documents or {"n": 0})["n"]),
        **rows,
        **by_model,
    }


__all__ = [
    "CONSUMER",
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
    "tally_embedded",
    "tally_versions",
    "vectors",
]
