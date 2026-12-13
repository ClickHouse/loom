"""Which rows of loom.chunks are live: the predicate every chunk reader shares."""

from __future__ import annotations

from collections.abc import Sequence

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
    *,
    namespace: str = "",
    namespaces: str = "",
    namespace_set: str = "",
    model: str = "",
    alias: str = "",
) -> str:
    """The predicate a reader of loom.chunks in one scope uses for "not superseded".

    A chunk is live when `doc_superseded_at IS NULL` and its ingestion (model,
    uri, doc_version) is not listed in loom.chunk_supersessions. A plain WHERE
    term, so the codes-first vector scan still applies; the side table holds one
    row per retired ingestion.

    The subquery reads the retired ingestions of the statement's own scope: the org
    bound as `{org:String}`, and the namespace bound under the name `namespace`
    (a String), the namespaces bound under the name `namespaces` (an
    Array(String)) or the namespaces of the array the statement computes as
    `namespace_set` (a WITH name), which must cover every namespace the statement
    reads chunks of. `model` names the bound embedding model of a statement that
    reads one model. The three are a prefix of the side table's sort key, so another
    namespace's retired ingestions are not read."""
    if sum(map(bool, (namespace, namespaces, namespace_set))) != 1:
        raise ValueError("live_chunk_sql takes one of namespace, namespaces and namespace_set")
    if namespace:
        scope = f"org = {{org:String}} AND namespace = {{{namespace}:String}}"
    elif namespaces:
        scope = f"org = {{org:String}} AND namespace IN {{{namespaces}:Array(String)}}"
    else:
        # has(), not IN: the primary key prunes by a computed array only through has()
        scope = f"org = {{org:String}} AND has({namespace_set}, namespace)"
    if model:
        scope += f" AND embedding_model = {{{model}:String}}"
    return _live_chunk_sql(scope, alias)


def live_chunk_at_sql(
    *,
    namespace: str,
    model: str = "",
    not_model: str = "",
    source_uri: str = "",
    source_uris: str = "",
) -> str:
    """`live_chunk_sql` read at a record time: the chunks of the ingestions written by
    the stamp bound as `{k:UInt64}` and not retired by the second bound as
    `{k_s:DateTime}`, which holds that stamp.

    A chunk counts by `doc_version`, the stamp drawn just before its insert.
    `doc_superseded_at IS NULL` holds at every time: an erasure is its only writer, and
    what an erasure stamped is never read back. A retirement is recorded to the second,
    so one stamped in the second asked counts as retired. `namespace` and `model` name
    the statement's bound scope, as for `live_chunk_sql`; `not_model` names the bound
    embedding model of a statement that reads every model but that one. A statement
    that reads the chunks of named documents alone says so, and the subquery then reads
    those documents' retirements, not the namespace's: `source_uri` names the bound
    address (a String) and `source_uris` the bound addresses (an Array(String))."""
    if model and not_model:
        raise ValueError("live_chunk_at_sql takes at most one of model and not_model")
    if source_uri and source_uris:
        raise ValueError("live_chunk_at_sql takes at most one of source_uri and source_uris")
    scope = f"org = {{org:String}} AND namespace = {{{namespace}:String}}"
    if model:
        scope += f" AND embedding_model = {{{model}:String}}"
    if not_model:
        scope += f" AND embedding_model != {{{not_model}:String}}"
    if source_uri:
        scope += f" AND source_uri = {{{source_uri}:String}}"
    if source_uris:
        scope += f" AND source_uri IN {{{source_uris}:Array(String)}}"
    return "doc_version <= {k:UInt64} AND " + _live_chunk_sql(
        f"{scope} AND superseded_at <= {{k_s:DateTime}}"
    )


def newest_version_sql(where: Sequence[str], *, sources: str = "") -> str:
    """The term that keeps, of each address, the chunks of its newest version among the
    rows `where` holds: the WHERE of a statement over loom.chunks, liveness included.

    A write that replaces a document inserts the new version's chunks before it retires
    the older ones, and an add under the ClickHouse authority retires none, so an
    address can hold live chunks of two versions. A reader that returns passages takes
    this term so that no answer holds two versions of one address: an older version is
    left out while `where` holds a chunk of a newer one, and is returned when it holds
    none (a filter the newer version's chunks do not pass).

    The subquery reads the key columns and the columns `where` names of every chunk
    `where` holds, and keeps one row an address. A statement that reads the chunks of
    named addresses alone says so: `sources` names the bound
    `Array(Tuple(String, String))` of their `(namespace, source_uri)`, and the subquery
    then reads those addresses' key ranges."""
    scope = [*where]
    if sources:
        scope.append(f"(namespace, source_uri) IN {{{sources}:Array(Tuple(String, String))}}")
    return (
        "(namespace, source_uri, doc_version) IN ("
        "SELECT namespace, source_uri, max(doc_version) FROM loom.chunks "
        f"WHERE {' AND '.join(scope)} GROUP BY namespace, source_uri)"
    )


# Every namespace's retired ingestions: for the erasure census and the erasure health
# count, which read every namespace in one statement. Every other statement names its
# scope through `live_chunk_sql`.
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
