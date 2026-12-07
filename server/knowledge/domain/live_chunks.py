"""Which rows of loom.chunks are live: the predicate every chunk reader shares."""

from __future__ import annotations

SUPERSESSIONS_TABLE = "loom.chunk_supersessions"


def _live_chunk_sql(scope: str, alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    where = f" WHERE {scope}" if scope else ""
    return (
        f"{p}doc_superseded_at IS NULL"
        f" AND ({p}org, {p}namespace, {p}embedding_model, {p}source_uri, {p}doc_version)"
        f" NOT IN (SELECT org, namespace, embedding_model, source_uri, doc_version"
        f" FROM {SUPERSESSIONS_TABLE}{where})"
    )


def live_chunk_sql(
    *, namespace: str = "", namespaces: str = "", model: str = "", alias: str = ""
) -> str:
    """The predicate a request's reader of loom.chunks uses for "not superseded".

    A chunk is live when `doc_superseded_at IS NULL` and its ingestion (model,
    uri, doc_version) is not listed in loom.chunk_supersessions. A plain WHERE
    term, so the codes-first vector scan still applies; the side table holds one
    row per retired ingestion.

    The subquery reads the retired ingestions of the statement's own scope: the org
    bound as `{org:String}`, and the namespace bound under the name `namespace`
    (a String) or the namespaces bound under the name `namespaces` (an
    Array(String)), which must cover every namespace the statement reads chunks of.
    `model` names the bound embedding model of a statement that reads one model. The
    three are a prefix of the side table's sort key, so another namespace's retired
    ingestions are not read."""
    if bool(namespace) == bool(namespaces):
        raise ValueError("live_chunk_sql takes one of namespace and namespaces")
    scope = "org = {org:String} AND " + (
        f"namespace = {{{namespace}:String}}"
        if namespace
        else f"namespace IN {{{namespaces}:Array(String)}}"
    )
    if model:
        scope += f" AND embedding_model = {{{model}:String}}"
    return _live_chunk_sql(scope, alias)


# Every namespace's retired ingestions: for the erasure census, the erasure health
# count and the state probe, which read every namespace in one statement. A statement
# that serves a request names its scope through `live_chunk_sql`.
LIVE_CHUNK_SQL_ALL = _live_chunk_sql("")


def has_live_chunks_sql(chunks_where: str, live: str) -> str:
    """Whether a `loom.documents` row has live chunks of its version or of its revision,
    so a row-only rewrite (a new list, a metadata edit) keeps its chunks. `chunks_where`
    narrows the chunks read and `live` is the liveness predicate of that scope
    (`live_chunk_sql`). Unlike `OF_REVISION_SQL`, a chunk written before chunks recorded
    their revision counts for its version alone: a copy the sync cannot tie to its
    revision is fetched again. One set of (address, kind, value) serves both tests, so
    ClickHouse reads the chunks once."""
    live_chunks = (
        "SELECT source_uri, arrayJoin(if(JSONHas(chunk_metadata, 'revision'), "
        "[('version', doc_version), ('revision', JSONExtractUInt(chunk_metadata, 'revision'))], "
        f"[('version', doc_version)])) FROM loom.chunks WHERE {chunks_where} AND {live}"
    )
    return (
        f"((source_uri, ('version', version)) IN ({live_chunks}) "
        f"OR (source_uri, ('revision', revision)) IN ({live_chunks}))"
    )


# A chunk of the document revision `{rev:UInt64}`, or one written before chunks recorded
# their revision (`has_live_chunks_sql` counts those differently, and says why).
OF_REVISION_SQL = (
    "(JSONExtractUInt(chunk_metadata, 'revision') = {rev:UInt64}"
    " OR NOT JSONHas(chunk_metadata, 'revision'))"
)
