"""The statements of the content tier's cutover copy (server/knowledge/app/content_cutover.py,
docs/architecture/content-shards.md#the-cutover-copy): what it reads of main's documents,
sources, per-document tables, originals and erasure waits, the counts its verify expects of
them, and the counts and checksums its verify reads off a shard; then step 9's drops of
what the cell kept of the migrated namespaces. Its progress rows and the sync state it
copies are `pg_cursors`'. Only under the Postgres authority, and only the cutover calls it.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple
from uuid import UUID

from server.core import ch, ch_params, content_keys, pg, pg_cursors
from server.knowledge.domain.chunk_metadata import read_structure
from server.knowledge.domain.content_cutover import (
    CHECKED_STATES,
    OldChunk,
    OldVersion,
    Sources,
)
from server.knowledge.domain.hidden_text import ChunkMark
from server.knowledge.domain.sealed_documents import CONTENT_BYTES, name_key_id_sql
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER
from server.knowledge.domain.vector_copy import complete, keyed_copy_sql, own_vectors_sql
from server.knowledge.store import pg_datasets
from server.knowledge.store.documents import DOCUMENT_COLUMNS
from server.knowledge.store.pg_documents import decode_row

# The cutover's progress: a namespace's position under this consumer reads `DONE` once its
# copy verified (`pg_cursors.copy_position`).
CONSUMER: Final = "content_cutover"
# The run's own records: when steps 1-7 ended for every org (an ISO time), each shard's
# verified backup (`DONE` under the shard's number) and step 9's end (`DONE`).
COPIED: Final = "content_cutover.copied"
BACKED_UP: Final = "content_cutover.backed_up"
FINISHED: Final = "content_cutover.finished"
# An org's pass over an org-keyed table, under the table's name and the org: `COPYING` once
# it may have written rows to a shard, `DONE` once every namespace's rows verified.
ORG_TABLES: Final = "content_cutover.org_tables"
COPYING: Final = "copying"

# The (org, namespace) pairs of main's document heads for the statements that read every
# org's: a skip scan, one primary key probe a pair, not a read of every head.
_HEAD_NAMESPACES = """
heads (org, namespace) AS (
    (SELECT org, namespace FROM loom.knowledge_heads ORDER BY org, namespace LIMIT 1)
    UNION ALL
    SELECT n.org, n.namespace FROM heads p CROSS JOIN LATERAL (
        SELECT h.org, h.namespace FROM loom.knowledge_heads h
        WHERE (h.org, h.namespace) > (p.org, p.namespace)
        ORDER BY h.org, h.namespace LIMIT 1
    ) n
)"""
# An org's registered namespaces and those its document heads name, beside those its sync
# state names. The heads are walked as `_HEAD_NAMESPACES` walks every org's, one primary key
# probe a namespace, so the read grows with the org's namespaces, not its heads.
_NAMESPACES = """
WITH RECURSIVE heads (namespace) AS (
    (SELECT namespace FROM loom.knowledge_heads WHERE org = $1 ORDER BY namespace LIMIT 1)
    UNION ALL
    SELECT n.namespace FROM heads p CROSS JOIN LATERAL (
        SELECT h.namespace FROM loom.knowledge_heads h
        WHERE h.org = $1 AND h.namespace > p.namespace
        ORDER BY h.namespace LIMIT 1
    ) n
)
SELECT namespace FROM loom.namespaces WHERE org = $1
UNION SELECT namespace FROM heads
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
    "session_id, source_class, author_kind, keys "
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
_ROWS_BY_NAMESPACE = (
    "/* content:cutover_verify */ SELECT ns_id, count() AS n FROM {table:Identifier} "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns_ids:Array(UInt64)} GROUP BY ns_id"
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


async def record(name: str, key: str = "", *, org: str = "") -> str:
    """The position of the run's record `name`, under `key` where it keeps one a key: a
    shard's number for `BACKED_UP`, a table's name of `org` for `ORG_TABLES`, kept in the
    `namespace` column of its `loom.cursors` row, which keys a consumer's positions."""
    async with pg.connection() as conn:
        return await pg_cursors.copy_position(conn, name, org=org, namespace=key)


async def set_record(name: str, position: str, key: str = "", *, org: str = "") -> None:
    async with pg.transaction() as conn:
        await pg_cursors.set_record(conn, name, position, org=org, namespace=key)


async def verified(org: str) -> set[str]:
    """The namespaces of `org` whose copy verified."""
    rows = await pg.fetch(
        "SELECT namespace FROM loom.cursors WHERE org = $1 AND consumer = $2 AND scope = '' "
        "AND value = $3",
        org,
        CONSUMER,
        pg_cursors.DONE,
    )
    return {str(r["namespace"]) for r in rows}


# The namespaces a document head or a member of a source's sync state names, whose rows
# step 9 drops, with no verified copy. A member is written with its head (`pg_cursors.put`),
# so the sync heads with a member name them; a head alone, which a namespace on its shard
# from the start keeps (`shard_sync`), names none.
_UNVERIFIED = f"""
WITH RECURSIVE {_HEAD_NAMESPACES}
SELECT d.org, d.namespace FROM (
    SELECT org, namespace FROM heads
    UNION SELECT s.org, s.namespace FROM loom.cursors s WHERE s.consumer = $1
        AND EXISTS (SELECT 1 FROM loom.cursor_entries e WHERE e.org = s.org
            AND e.consumer = s.consumer AND e.namespace = s.namespace AND e.scope = s.scope)
) d
WHERE NOT EXISTS (SELECT 1 FROM loom.cursors c WHERE c.org = d.org AND c.consumer = $2
    AND c.namespace = d.namespace AND c.scope = '' AND c.value = $3)
ORDER BY 1, 2
"""


async def unverified() -> list[tuple[str, str]]:
    """Each (org, namespace) that a document head or a sync member of main names and whose
    copy has not verified, in name order."""
    rows = await pg.fetch(_UNVERIFIED, SYNC_STATE_CONSUMER, CONSUMER, pg_cursors.DONE)
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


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


# The addresses step 0 reads a page, about 10^4 reads of a 10^8-document namespace: the
# Postgres lookup takes them as one array. The rows of those with no head are read apart,
# a page of the copy's at a time (`headless_rows`).
HEADLESS_PAGE: Final = 10_000  # not a setting: bounded by the lookup, not by the copy
# A page of the live documents main keeps of a namespace in ClickHouse past an address, in
# address order; `_HEADED` names those of them with a head in Postgres.
_LIVE_ADDRESSES = (
    "/* cutover:main_live_addresses */ SELECT source_uri FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri > {after:String} "
    "AND superseded_at IS NULL ORDER BY source_uri LIMIT {limit:UInt32}"
)
_HEADED = (
    "SELECT source_uri FROM loom.knowledge_heads "
    "WHERE org = $1 AND namespace = $2 AND source_uri = ANY($3::text[])"
)
# The newest rows of the sources asked for, as a writer builds them, the enums as text.
_ENUMS = ("blob_content_type", "source_class", "format")
_DOCUMENT_ROWS = (
    "/* cutover:main_headless */ SELECT "
    + ", ".join(f"toString({c}) AS {c}" if c in _ENUMS else c for c in DOCUMENT_COLUMNS)
    + " FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND source_uri IN {uris:Array(String)} AND superseded_at IS NULL"
)


async def headless_page(
    org: str, namespace: str, after: str, limit: int = HEADLESS_PAGE
) -> tuple[list[str], str]:
    """The addresses of the live documents main keeps in ClickHouse among the namespace's
    first `limit` past address `after` that have no head in Postgres, and the last address
    the page read ('' once none is left). An address Postgres cannot store has no head, so
    it is not looked up."""
    found = await ch.get_client().query_all(
        _LIVE_ADDRESSES, {"org": org, "ns": namespace, "after": after, "limit": limit}
    )
    uris = [str(r["source_uri"]) for r in found]
    storable = pg.storable(uris)
    headed: set[str] = set()
    if storable:
        headed = {str(r["source_uri"]) for r in await pg.fetch(_HEADED, org, namespace, storable)}
    return [u for u in uris if u not in headed], (uris[-1] if len(uris) == limit else "")


async def headless_rows(org: str, namespace: str, uris: Sequence[str]) -> list[dict[str, Any]]:
    """The newest live row main keeps in ClickHouse of each document at `uris`, as a writer
    builds it, read in lists that fit a field (`ch_params.chunks`)."""
    rows = []
    for part in ch_params.chunks(uris):
        read = await ch.get_client().query_all(
            _DOCUMENT_ROWS, {"org": org, "ns": namespace, "uris": part}
        )
        for r in read:
            row = dict(r)
            row["doc_id"] = str(row["doc_id"])
            rows.append(row)
    return rows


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
    """A chunk row as main keeps it, its metadata read as main's outline and search read it
    (`read_structure`)."""
    meta = read_structure(row["chunk_metadata"])
    mark = ChunkMark(str(row["hidden_reason"]), str(row["hidden_passage"]), int(row["hidden"]))
    return OldChunk(
        int(row["chunk_idx"]),
        str(row["content"]),
        str(row["context"]),
        meta.char_start if meta.placed else None,
        meta.section_path,
        meta.speakers,
        mark,
        depth=meta.section_depth,
        section_idx=meta.section_idx,
        noise=meta.noise,
        keys=tuple(str(k) for k in row["keys"]),
    )


async def chunks(
    org: str,
    namespace: str,
    model: str,
    uris: Sequence[str],
) -> dict[str, dict[int, OldVersion]]:
    """Every version main keeps of the sources `uris` under `model`, by source and version,
    each with its chunks in order, without their vectors (`vectors`)."""
    if not uris:
        return {}
    rows = await ch.get_client().query_all(
        _CHUNKS, {"org": org, "ns": namespace, "model": model, "uris": sorted(uris)}
    )
    by_version: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for r in rows:
        by_version.setdefault((str(r["source_uri"]), int(r["doc_version"])), []).append(r)
    out: dict[str, dict[int, OldVersion]] = {}
    for (uri, version), found in by_version.items():
        revision = read_structure(found[0]["chunk_metadata"]).revision
        at: datetime = min(r["ingested_at"] for r in found)
        who = {c: str(found[0][c]) for c in _WHO}
        out.setdefault(uri, {})[version] = OldVersion(
            version, at, revision, tuple(_chunk(r) for r in found), who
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
) -> dict[tuple[str, int, int], tuple[float, ...]]:
    """The vector of each chunk of the `versions`, `(source_uri, version)`, that holds one
    under `model`, cut to `dims`, by `(source_uri, version, chunk_idx)`."""
    if not versions:
        return {}
    sql = _VECTORS if complete(namespace) else _OWN_VECTORS
    params = {**_versions_params(org, namespace, model, versions), "dims": dims}
    rows = await ch.get_client().query_all(sql, params)
    return {
        (str(r["source_uri"]), int(r["doc_version"]), int(r["chunk_idx"])): tuple(r["vector"])
        for r in rows
    }


async def tally_versions(
    org: str, namespace: str, model: str, uris: Sequence[str]
) -> dict[str, dict[int, int]]:
    """How many chunks main keeps of each version of the sources `uris` under `model`, by
    source and version: what the verify expects, counted apart from `chunks`."""
    if not uris:
        return {}
    rows = await ch.get_client().query_all(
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
) -> dict[tuple[str, int], int]:
    """How many chunks of each of the `versions` hold a vector under `model`, where
    `vectors` reads them: what the verify expects, counted apart from `vectors`."""
    if not versions:
        return {}
    sql = _EMBEDDED if complete(namespace) else _OWN_EMBEDDED
    rows = await ch.get_client().query_all(sql, _versions_params(org, namespace, model, versions))
    return {(str(r["source_uri"]), int(r["doc_version"])): int(r["n"]) for r in rows}


async def counts(
    c: ch.ContentShardClient, org_id: int, ns_id: int, tables: Sequence[str] = ()
) -> dict[str, Any]:
    """What the verify compares of one namespace on its shard: its heads by state, the
    checksum of its live and deleted heads, its documents, its segments, its `vectors` and
    `vector_codes` rows by model, its `sync_entries` rows, its rows of each per-document
    table of `tables`, its originals with their bytes, and its waits not done by scope."""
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
    carried = {
        t: int((await c.query_one(_ROWS, {**key, "table": t}) or {"n": 0})["n"]) for t in tables
    }
    originals = await c.query_one(_ORIGINALS, key) or {"n": 0, "bytes": 0}
    waits = await c.query_all(_WAITS, key)
    return {
        "heads": {str(r["state"]): int(r["n"]) for r in heads},
        "checksum": sum(int(r["checksum"]) for r in checked) % 2**64,
        "documents": int((documents or {"n": 0})["n"]),
        **rows,
        **by_model,
        "carried": carried,
        "originals": (int(originals["n"]), int(originals["bytes"])),
        "hold_waits": {str(r["scope_type"]): int(r["n"]) for r in waits},
    }


async def namespace_counts(
    c: ch.ContentShardClient, org_id: int, table: str, ns_ids: Collection[int]
) -> dict[int, int]:
    """The rows of `table` on the shard behind `c` of each namespace `ns_ids` names that
    holds any, every row as inserted (no FINAL), by `ns_id`."""
    out = {}
    for part in ch_params.chunks(sorted(ns_ids)):
        params = {"org_id": org_id, "table": table, "ns_ids": part}
        for r in await c.query_all(_ROWS_BY_NAMESPACE, params):
            out[int(r["ns_id"])] = int(r["n"])
    return out


# -- the per-document tables, originals, holds and waits (steps 2 and 6) ------------------

_ORGS = f"""
WITH RECURSIVE {_HEAD_NAMESPACES}
SELECT org FROM loom.namespaces
UNION SELECT org FROM heads
UNION SELECT org FROM loom.cursors WHERE consumer = $1
ORDER BY 1
"""
# Each cell table's engine and sort key, and the types of its columns.
_TABLE_KEYS = (
    "/* cutover:main_keys */ SELECT name, engine, sorting_key FROM system.tables "
    "WHERE database = currentDatabase() AND name IN {names:Array(String)}"
)
_COLUMN_TYPES = (
    "/* cutover:main_keys */ SELECT table, name, type FROM system.columns "
    "WHERE database = currentDatabase() AND table IN {names:Array(String)}"
)
# The originals main's stored versions and heads name: an upload's file and its extraction
# artifact.
_NAMED_ORIGINALS = (
    "/* cutover:main_originals */ SELECT DISTINCT arrayJoin([blob_path, artifact_sha256]) "
    "AS sha FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String}"
)
_HEAD_ORIGINALS = """
SELECT DISTINCT unnest(ARRAY[row ->> 'blob_path', row ->> 'artifact_sha256']) AS sha
FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2
"""
# Each original's uploader of the oldest upload record, whom its shard row names (another
# upload of the same bytes by that user restamps `created_at`).
_UPLOADERS = """
SELECT DISTINCT ON (sha256) sha256, user_id FROM loom.document_uploaders
WHERE org = $1 AND namespace = $2 AND sha256 = ANY($3) ORDER BY sha256, created_at, user_id
"""
# The originals of the namespace with their bytes, and of them those no stored version or
# head names ($3).
_CATALOG_SUMS = """
SELECT count(*) AS n, coalesce(sum(size), 0) AS bytes,
    count(*) FILTER (WHERE NOT sha256 = ANY($3)) AS unnamed,
    coalesce(sum(size) FILTER (WHERE NOT sha256 = ANY($3)), 0) AS unnamed_bytes
FROM loom.document_catalog WHERE org = $1 AND namespace = $2
"""
# The dataset catalog's authority under Postgres, in its key order past a key: `row` holds
# every column of `loom.datasets`.
_PG_DATASETS = """
SELECT row FROM loom.knowledge_datasets
WHERE org = $1 AND namespace = $2 AND (source_uri, doc_version, dataset_id) > ($3, $4, $5)
ORDER BY source_uri, doc_version, dataset_id LIMIT $6
"""
# Of the catalog keys asked for, each (source_uri, doc_version, dataset_id), those
# Postgres holds.
_PG_DATASET_KEYS = """
SELECT source_uri, doc_version, dataset_id FROM loom.knowledge_datasets
WHERE org = $1 AND namespace = $2 AND (source_uri, doc_version, dataset_id) IN (
    SELECT * FROM unnest($3::text[], $4::bigint[], $5::text[]))
"""
_PG_DATASET_COUNT = "SELECT count(*) FROM loom.knowledge_datasets WHERE org = $1 AND namespace = $2"
# ClickHouse's catalog rows of the keys asked for, each key's newest.
_CH_DATASETS = (
    "/* cutover:main_rows */ SELECT * FROM loom.datasets FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND (source_uri, doc_version, dataset_id) IN {keys:Array(Tuple(String, UInt64, String))}"
)
# The erasures waiting on a hold for a document of the namespace, whole rows.
_WAITING = (
    "/* cutover:main_waits */ SELECT * FROM loom.erasure_hold_waits FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND state = 'waiting' "
    "ORDER BY erasure_id, source_uri"
)
_WAITING_COUNTS = (
    "/* cutover:main_waits */ SELECT scope_type, sum(length(arrayDistinct(hold_ids))) AS n "
    "FROM loom.erasure_hold_waits FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND state = 'waiting' "
    "GROUP BY scope_type"
)
# not a setting: waits written back `done` in one insert
_WRITE_BATCH: Final = 1_000
# Every version of the documents asked for on a shard, each (ns_id, doc_key), with the key
# it is sealed under.
_VERSION_KEYS = (
    "/* content:cutover_keys */ SELECT ns_id, hex(doc_key) AS doc_key_hex, content_version, "
    "revision, source_id, key_no, base64Encode(wrapped_key) AS wrapped_key_base64 FROM heads "
    "WHERE org_id = {org_id:UInt64} "
    "AND (ns_id, doc_key) IN {keys:Array(Tuple(UInt64, FixedString(16)))} "
    "LIMIT 1 BY ns_id, doc_key, content_version"
)
_ORIGINALS = (
    "/* content:cutover_verify */ SELECT uniqExact(sha256, hold_no) AS n, "
    "sumIf(size, part = 0) AS bytes FROM document_blobs "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
)
_WAITS = (
    "/* content:cutover_verify */ SELECT scope_type, count() AS n FROM hold_waits "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND done = 0 "
    "GROUP BY scope_type"
)
_WAIT_KEYS = (
    "/* content:cutover_waits */ SELECT DISTINCT hold, toString(erasure) AS erasure, "
    "hex(doc_key) AS doc_key_hex FROM hold_waits "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
)


async def migrated_orgs() -> list[str]:
    """The orgs with a namespace whose copy verified, in name order: those step 9 reads
    after the Postgres document tables are dropped."""
    rows = await pg.fetch(
        "SELECT DISTINCT org FROM loom.cursors WHERE consumer = $1 AND value = $2 ORDER BY 1",
        CONSUMER,
        pg_cursors.DONE,
    )
    return [str(r["org"]) for r in rows]


async def orgs() -> list[str]:
    """The orgs whose documents the cutover copies: those with a registered namespace, a
    document head or a source's sync state, in name order."""
    return [str(r["org"]) for r in await pg.fetch(_ORGS, SYNC_STATE_CONSUMER)]


class CellTable(NamedTuple):
    """A cell table as the copy pages it: its name, whether its engine keeps a key's
    newest row (read `FINAL`), and its sort key's columns after `org`, with the type a
    parameter binds each as."""

    name: str
    final: bool
    key: tuple[tuple[str, str], ...]


def _param_type(column_type: str) -> str:
    """The type a parameter binds a key column's value as: an enum's and a low-cardinality
    column's as their text, which ClickHouse compares in the column's own order."""
    if column_type.startswith(("Enum8(", "Enum16(")):
        return "String"
    if column_type.startswith("LowCardinality("):
        return column_type.removeprefix("LowCardinality(").removesuffix(")")
    return column_type


async def cell_tables(names: Sequence[str]) -> dict[str, CellTable]:
    """The cell tables `names` as the copy pages them (`CellTable`)."""
    client = ch.get_client()
    params = {"names": sorted(names)}
    types: dict[tuple[str, str], str] = {
        (str(r["table"]), str(r["name"])): str(r["type"])
        for r in await client.query_all(_COLUMN_TYPES, params)
    }
    out = {}
    for r in await client.query_all(_TABLE_KEYS, params):
        name = str(r["name"])
        columns = [c.strip() for c in str(r["sorting_key"]).split(",")]
        key = tuple((c, _param_type(types[(name, c)])) for c in columns if c != "org")
        out[name] = CellTable(name, str(r["engine"]).startswith("Replacing"), key)
    return out


# The settings of a page of an org's rows: FINAL's split of intersecting ranges into layers
# and the skip indexes each cost a page every mark past it, the rest of the org's rows; with
# both off a page costs its own marks.
ORG_PAGE_SETTINGS: Final = {
    "split_intersecting_parts_ranges_into_layers_final": 0,
    "use_skip_indexes": 0,
}


def _after(table: CellTable, after: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """The predicate of the rows past `after` in `table`'s key order, as ORs of the key's
    prefixes, which ClickHouse prunes by the key, and its parameters."""
    terms = []
    same: list[str] = []
    params: dict[str, Any] = {}
    for i, (column, param_type) in enumerate(table.key):
        bound = f"{{k{i}:{param_type}}}"
        terms.append("(" + " AND ".join([*same, f"{column} > {bound}"]) + ")")
        same.append(f"{column} = {bound}")
        value = after[column]
        params[f"k{i}"] = str(value) if isinstance(value, UUID) else value
    return "(" + " OR ".join(terms) + ")", params


async def rows_page(
    org: str,
    namespace: str | None,
    table: CellTable,
    after: Mapping[str, Any] | None,
    limit: int,
    *,
    columns: str = "*",
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's rows of `table`, or with `namespace` None of every
    namespace of the org (under `ORG_PAGE_SETTINGS`), past the row `after` in its key
    order, each a key's newest where its engine keeps one, and every row that ties the last
    one's key, which the next page would skip; from the first with no `after`. Each row
    holds `columns`, which name the key's."""
    where = "org = {org:String}"
    params: dict[str, Any] = {"org": org, "limit": limit}
    settings = None if namespace is not None else dict(ORG_PAGE_SETTINGS)
    if namespace is not None:
        where += " AND namespace = {ns:String}"
        params["ns"] = namespace
    if after is not None:
        past, bound = _after(table, after)
        where += f" AND {past}"
        params |= bound
    final = " FINAL" if table.final else ""
    order = ", ".join(c for c, _ in table.key)
    sql = (
        f"/* cutover:main_rows */ SELECT {columns} FROM loom.{table.name}{final} WHERE {where} "
        f"ORDER BY {order} LIMIT {{limit:UInt32}} WITH TIES"
    )
    return list(await ch.get_client().query_all(sql, params, settings=settings))


async def row_count(org: str, namespace: str, table: CellTable) -> int:
    """The namespace's rows of `table`, each key's newest alone where its engine keeps one:
    what the verify expects, counted apart from the copy's reads."""
    final = " FINAL" if table.final else ""
    sql = (
        f"/* cutover:main_tally */ SELECT count() AS n FROM loom.{table.name}{final} "
        "WHERE org = {org:String} AND namespace = {ns:String}"
    )
    row = await ch.get_client().query_one(sql, {"org": org, "ns": namespace})
    return int((row or {"n": 0})["n"])


async def org_row_counts(org: str, table: CellTable) -> dict[str, int]:
    """`row_count` of each namespace of `org` that holds rows of `table`, in one statement:
    what the org pass's verify expects, counted apart from its pages."""
    final = " FINAL" if table.final else ""
    sql = (
        f"/* cutover:main_tally */ SELECT namespace, count() AS n FROM loom.{table.name}{final} "
        "WHERE org = {org:String} GROUP BY namespace"
    )
    rows = await ch.get_client().query_all(sql, {"org": org})
    return {str(r["namespace"]): int(r["n"]) for r in rows}


class VersionKey(NamedTuple):
    """A version on a shard: its revision, and the source key its document key is wrapped
    under with the wrap."""

    content_version: int
    revision: int
    source_id: UUID
    key_no: int
    wrapped_key: bytes


async def org_version_keys(
    c: ch.ContentShardClient, org_id: int, keys: Collection[tuple[int, bytes]]
) -> dict[tuple[int, bytes], list[VersionKey]]:
    """Every version the shard behind `c` holds of the documents `keys` names, each
    (ns_id, doc_key) of the org `org_id`, by that pair; read in lists that fit a field
    (`ch_params.chunks`)."""
    out: dict[tuple[int, bytes], list[VersionKey]] = {}
    for part in ch_params.chunks(sorted(set(keys))):
        for r in await c.query_all(_VERSION_KEYS, {"org_id": org_id, "keys": part}):
            key = (int(r["ns_id"]), bytes.fromhex(str(r["doc_key_hex"])))
            out.setdefault(key, []).append(
                VersionKey(
                    int(r["content_version"]),
                    int(r["revision"]),
                    UUID(str(r["source_id"])),
                    int(r["key_no"]),
                    base64.b64decode(str(r["wrapped_key_base64"])),
                )
            )
    return out


async def named_originals(org: str, namespace: str) -> set[str]:
    """The originals a version main keeps of the namespace names, or a head of it."""
    rows = await ch.get_client().query_all(_NAMED_ORIGINALS, {"org": org, "ns": namespace})
    named = {str(r["sha"]) for r in rows}
    named |= {str(r["sha"]) for r in await pg.fetch(_HEAD_ORIGINALS, org, namespace) if r["sha"]}
    return named - {""}


async def uploaders(org: str, namespace: str, shas: Sequence[str]) -> dict[str, str]:
    """The uploader of the oldest upload record of each original of `shas` that main records
    one of, by sha."""
    rows = await pg.fetch(_UPLOADERS, org, namespace, list(shas))
    return {str(r["sha256"]): str(r["user_id"]) for r in rows}


async def catalog_sums(
    org: str, namespace: str, named: Collection[str]
) -> tuple[tuple[int, int], tuple[int, int]]:
    """The originals main's catalog holds of the namespace with their bytes, and those of
    them that no stored version or head names (not in `named`) with theirs."""
    row = await pg.fetchrow(_CATALOG_SUMS, org, namespace, sorted(named))
    if row is None:
        return (0, 0), (0, 0)
    return (int(row["n"]), int(row["bytes"])), (int(row["unnamed"]), int(row["unnamed_bytes"]))


def _dataset_key(row: Mapping[str, Any]) -> tuple[str, int, str]:
    return str(row["source_uri"]), int(row["doc_version"]), str(row["dataset_id"])


async def _pg_dataset_keys(
    org: str, namespace: str, keys: Sequence[tuple[str, int, str]]
) -> set[tuple[str, int, str]]:
    """Of `keys`, the catalog keys Postgres holds; none it cannot store."""
    asked = [k for k in keys if not pg.unstorable([k[0], k[2]])]
    if not asked:
        return set()
    uris, versions, ids = (list(c) for c in zip(*asked, strict=True))
    rows = await pg.fetch(_PG_DATASET_KEYS, org, namespace, uris, versions, ids)
    return {_dataset_key(r) for r in rows}


async def pg_datasets_page(
    org: str, namespace: str, after: tuple[str, int, str], limit: int
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's catalog rows Postgres holds past the key `after`,
    (source_uri, doc_version, dataset_id), in key order; each replaced by ClickHouse's row
    of its key where that one's version is newer, as `datasets.at_version` reads them."""
    found = await pg.fetch(_PG_DATASETS, org, namespace, *after, limit)
    rows = [pg_datasets.decode_row(r["row"]) for r in found]
    if not rows:
        return []
    params = {"org": org, "ns": namespace, "keys": [_dataset_key(r) for r in rows]}
    newer = {_dataset_key(r): r for r in await ch.get_client().query_all(_CH_DATASETS, params)}
    out = []
    for r in rows:
        projected = newer.get(_dataset_key(r))
        if projected is not None and int(projected["version"]) > int(r["version"]):
            out.append(dict(projected))
        else:
            out.append(r)
    return out


async def clickhouse_only_datasets(
    org: str, namespace: str, rows: Sequence[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Of `rows`, catalog rows of `loom.datasets`, those whose key Postgres does not hold:
    rows a build wrote before Postgres held the catalog, or that Postgres cannot store."""
    held = await _pg_dataset_keys(org, namespace, [_dataset_key(r) for r in rows])
    return [r for r in rows if _dataset_key(r) not in held]


async def dataset_count(org: str, namespace: str, table: CellTable, limit: int) -> int:
    """The namespace's catalog rows as `datasets.at_version` reads them: Postgres's, and
    those only ClickHouse holds (`table`, `loom.datasets`), its keys read a page of `limit`
    at a time: what the verify expects, counted apart from the copy's reads."""
    n = int(await pg.fetchval(_PG_DATASET_COUNT, org, namespace) or 0)
    key = ", ".join(c for c, _ in table.key)
    after = None
    while True:
        page = await rows_page(org, namespace, table, after, limit, columns=key)
        n += len(await clickhouse_only_datasets(org, namespace, page))
        if len(page) < limit:
            return n
        after = page[-1]


async def waiting(org: str, namespace: str) -> list[dict[str, Any]]:
    """The rows of main's erasures waiting on a hold for a document of the namespace."""
    return list(await ch.get_client().query_all(_WAITING, {"org": org, "ns": namespace}))


async def write_done(rows: Sequence[Mapping[str, Any]]) -> None:
    """Each of `rows`, main's waiting rows, written again `done`: their shard rows carry
    them. A new version above the stored one, as the release leg writes it."""
    now = datetime.now(UTC).replace(tzinfo=None)
    done = [
        {
            **r,
            "state": "done",
            "finished_at": now,
            "version": max(time.time_ns(), int(r["version"]) + 1),
        }
        for r in rows
    ]
    for i in range(0, len(done), _WRITE_BATCH):
        await ch.get_client().insert("erasure_hold_waits", done[i : i + _WRITE_BATCH])


async def waiting_counts(org: str, namespace: str) -> dict[str, int]:
    """How many (hold, erasure, document) waits main holds of the namespace, by the scope
    of their erasure: what the verify expects, counted apart from `waiting`."""
    rows = await ch.get_client().query_all(_WAITING_COUNTS, {"org": org, "ns": namespace})
    return {str(r["scope_type"]): int(r["n"]) for r in rows}


async def wait_keys(
    c: ch.ContentShardClient, org_id: int, ns_id: int
) -> set[tuple[int, str, bytes]]:
    """The (hold, erasure, doc_key) of each wait the shard behind `c` holds of a namespace,
    done or not."""
    rows = await c.query_all(_WAIT_KEYS, {"org_id": org_id, "ns_id": ns_id})
    return {(int(r["hold"]), str(r["erasure"]), bytes.fromhex(str(r["doc_key_hex"]))) for r in rows}


# -- step 9: what the cell keeps of migrated namespaces goes ------------------------------

# The Postgres tables content shards replace under the Postgres authority (v6 §10.3):
# dropped once every shard holds a verified backup.
DROPPED_PG: Final = (
    "knowledge_heads",
    "knowledge_deliveries",
    "knowledge_published",
    "erased_documents",
    "knowledge_datasets",
    "cursor_entries",
)
# A document's content key is its address's (`sealed_documents.name_key_id`): the keys of the
# org's heads and deliveries, which hold the only rows sealed under them.
_DOCUMENT_KEYS = f"""
DELETE FROM loom.content_keys k USING (
    SELECT namespace, source_uri FROM loom.knowledge_heads WHERE org = $1
    UNION SELECT namespace, source_uri FROM loom.knowledge_deliveries WHERE org = $1
) d WHERE k.org = $1 AND k.namespace = d.namespace
    AND k.key_id = {name_key_id_sql("d.source_uri")}
"""
# The cell tables with a `vector_class` column: they keep the documents class's rows beside
# the other classes'.
_CLASS_TABLES = (
    "/* cutover:cell_classes */ SELECT table FROM system.columns "
    "WHERE database = currentDatabase() AND name = 'vector_class' "
    "AND table IN {names:Array(String)}"
)


async def heads_dropped() -> bool:
    """Whether step 9 dropped the Postgres document tables already."""
    return await pg.fetchval("SELECT to_regclass('loom.knowledge_heads') IS NULL") is True


async def drop_document_keys(org: str) -> None:
    """Delete `org`'s document content keys, under its content key lock, and mark it owed a
    retirement of its wrap, so no copy of them opens once it runs."""
    async with pg.transaction() as conn:
        await content_keys.lock_for_keys(conn, [org])
        await conn.execute(_DOCUMENT_KEYS, org)
        await content_keys.mark_deleted(conn, org)


async def drop_pg_tables() -> None:
    """Drop the Postgres tables content shards replace."""
    names = ", ".join(f"loom.{t}" for t in DROPPED_PG)
    await pg.execute(f"DROP TABLE IF EXISTS {names}")


async def class_tables(names: Sequence[str]) -> list[str]:
    """Of the cell tables `names`, `loom.<table>`, those with a `vector_class` column."""
    bare = sorted(n.removeprefix("loom.") for n in names)
    rows = await ch.get_client().query_all(_CLASS_TABLES, {"names": bare})
    return sorted(f"loom.{r['table']}" for r in rows)


async def delete_documents_class(table: str, org: str, namespaces: Sequence[str]) -> None:
    """Delete the documents class's rows of `org`'s `namespaces` from the cell table `table`,
    `loom.<table>`, checked against a move of the org (`ch.mutate_org`)."""
    await ch.mutate_org(
        [org],
        f"DELETE FROM {table} WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}} "
        "AND vector_class = 'documents'",
        params={"org": org, "ns": sorted(namespaces)},
    )


async def truncate(table: str) -> None:
    """Empty the cell table `table`, `loom.<table>`, past the server's table-size limit."""
    await ch.get_client().execute(
        f"TRUNCATE TABLE IF EXISTS {table} SYNC SETTINGS max_table_size_to_drop = 0"
    )


__all__ = [
    "BACKED_UP",
    "CONSUMER",
    "COPIED",
    "COPYING",
    "DROPPED_PG",
    "FINISHED",
    "HEADLESS_PAGE",
    "HEAD_SUMS",
    "ORG_PAGE_SETTINGS",
    "ORG_TABLES",
    "CellTable",
    "PageHead",
    "VersionKey",
    "catalog_sums",
    "cell_tables",
    "chunks",
    "class_tables",
    "clickhouse_only_datasets",
    "counts",
    "dataset_count",
    "delete_documents_class",
    "done",
    "drop_document_keys",
    "drop_pg_tables",
    "head_count",
    "head_page",
    "headless_page",
    "headless_rows",
    "heads_dropped",
    "migrated_orgs",
    "named_originals",
    "namespace_counts",
    "namespaces",
    "org_row_counts",
    "org_version_keys",
    "orgs",
    "pg_datasets_page",
    "record",
    "row_count",
    "rows_page",
    "set_done",
    "set_record",
    "sources",
    "tally_embedded",
    "tally_versions",
    "truncate",
    "unverified",
    "uploaders",
    "vectors",
    "verified",
    "wait_keys",
    "waiting",
    "waiting_counts",
    "write_done",
]
