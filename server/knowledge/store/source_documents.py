"""Content reads at exact admitted document identities, with no authority fallback."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import aclosing, asynccontextmanager
from typing import Any

from server.core import ch_params, label_scope, pg, request_work
from server.core.ch import get_client, set_query_tag
from server.knowledge.domain.document_heads import TEXT_FIELDS
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.sealed_documents import CONTENT_BYTES
from server.knowledge.domain.serving import Serving
from server.knowledge.domain.source_fields import DATE_KEY, LINK_KEY
from server.knowledge.domain.sources import json_object
from server.knowledge.store import document_text
from server.knowledge.store.documents import DOCUMENT_COLUMNS, DocumentRow, _hydrate
from server.knowledge.store.inspect import SCHEME_SQL, format_sql
from server.knowledge.store.pg_documents import decode_row
from server.knowledge.store.source_candidates import candidates, coarse_filter

# A mirrored copy's `source_uri` ends in `#<source id>` (`sources.mirror_uri`): the test
# that a `loom.documents` row is such a copy, and the source id it names.
MIRROR_COPY_SQL = "length(source_uri) > 37 AND substring(source_uri, -37, 1) = '#'"
COPY_SOURCE_SQL = "right(source_uri, 36)"

_PG_LIST_CANDIDATES = """
WITH metadata AS (
    SELECT h.namespace COLLATE "C" AS namespace, h.source_uri COLLATE "C" AS source_uri,
        s.original COLLATE "C" AS public_namespace,
        left(h.source_uri, length(h.source_uri) - 37) COLLATE "C" AS public_uri
    FROM loom.knowledge_heads h
    JOIN unnest($2::text[], $3::text[], $4::text[]) AS s(mirror, source, original)
      ON h.namespace = s.mirror AND right(h.source_uri, 37) = '#' || s.source
    WHERE h.org = $1 AND NOT h.deleted AND h.row ->> 'superseded_at' IS NULL
      AND length(h.source_uri) > 37
)
SELECT namespace, source_uri, public_namespace, public_uri FROM metadata
WHERE (public_namespace, public_uri, namespace, source_uri) > ($5, $6, $7, $8)
ORDER BY public_namespace, public_uri, namespace, source_uri LIMIT 64
"""

TITLE_COLUMNS = (
    "org",
    "namespace",
    "source_uri",
    "version",
    "revision",
    "title",
    "ingested_at",
    "superseded_at",
)

_PG_TITLE_FORMAT = """
coalesce(nullif(row ->> 'format', ''),
    nullif(CASE WHEN jsonb_typeof(meta -> 'ingested_format') = 'string'
        THEN meta ->> 'ingested_format' ELSE '' END, ''),
    nullif(row ->> 'blob_content_type', ''),
    CASE WHEN ext != '' THEN '.' || ext ELSE '(none)' END)
"""

_TITLE_FORMAT_SQL = format_sql(
    "if(JSONType(metadata, 'ingested_format') = 'String', "
    "JSONExtractString(metadata, 'ingested_format'), '')"
)


async def title_projection(
    org: str, namespace: str, source_uri: str, version: int, revision: int
) -> dict[str, Any] | None:
    """Read inspection scalars at one admitted live identity, without bodies or diagnostics."""
    if not pg.enabled():
        return await get_client().query_one(
            f"SELECT {', '.join(TITLE_COLUMNS)}, {_TITLE_FORMAT_SQL} AS doc_format, "
            f"{SCHEME_SQL} AS source_scheme, "
            "if(JSONType(metadata, 'source_revision') = 'String', "
            "JSONExtractString(metadata, 'source_revision'), '') AS source_revision "
            "FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_uri = {uri:String} AND version = {version:UInt64} "
            "AND revision = {revision:UInt64} AND superseded_at IS NULL LIMIT 1",
            params={
                "org": org,
                "ns": namespace,
                "uri": source_uri,
                "version": version,
                "revision": revision,
            },
        )
    fields = ", ".join(f"'{col}', row -> '{col}'" for col in TITLE_COLUMNS)
    saved = await pg.fetchrow(
        "WITH selected AS (SELECT h.row, h.source_uri, "
        "CASE WHEN pg_input_is_valid(h.row ->> 'metadata', 'jsonb') "
        "THEN (h.row ->> 'metadata')::jsonb ELSE '{}'::jsonb END AS meta "
        "FROM loom.knowledge_heads h "
        "WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = $3 "
        "AND NOT h.deleted AND h.row ->> 'version' = $4 AND h.revision = $5 "
        "AND h.row ->> 'revision' = $6 AND h.row ->> 'superseded_at' IS NULL LIMIT 1), "
        "formatted AS (SELECT row, source_uri, meta, "
        "coalesce(lower(substring(CASE WHEN coalesce(row ->> 'original_filename', '') != '' "
        "THEN row ->> 'original_filename' ELSE "
        "regexp_replace(regexp_replace(source_uri, '^[A-Za-z][A-Za-z0-9+.-]*://[^/]*', ''), "
        "'[?#].*$', '') END from '[.]([A-Za-z0-9]{1,10})$')), '') AS ext FROM selected) "
        f"SELECT jsonb_build_object({fields}, 'doc_format', {_PG_TITLE_FORMAT}, "
        "'source_scheme', coalesce(nullif(lower(substring(source_uri "
        "from '^([A-Za-z][A-Za-z0-9+.-]*)://')), ''), '(none)'), "
        "'source_revision', CASE WHEN jsonb_typeof(meta -> 'source_revision') = 'string' "
        "THEN meta ->> 'source_revision' ELSE '' END) AS row FROM formatted",
        org,
        namespace,
        source_uri,
        str(version),
        revision,
        str(revision),
    )
    return None if saved is None else decode_row(saved["row"])


async def _pg_list_candidates(
    org: str, bindings: list[tuple[str, str]], originals: list[str]
) -> AsyncGenerator[dict[str, Any], None]:
    position: tuple[str, ...] = ("", "", "", "")
    set_query_tag("knowledge.mirror.list_candidates")
    while True:
        # Release the connection before yielding: permission checks use this pool too.
        page = await pg.fetch(
            _PG_LIST_CANDIDATES,
            org,
            [ns for ns, _ in bindings],
            [source for _, source in bindings],
            originals,
            *position,
        )
        for saved in page:
            row = dict(saved)
            next_position = tuple(
                row[k] for k in ("public_namespace", "public_uri", "namespace", "source_uri")
            )
            if next_position <= position:
                raise ValueError("nonadvancing list metadata page")
            position = next_position
            yield row
        if len(page) < 64:
            break


@asynccontextmanager
async def list_candidates(
    org: str,
    sources: dict[tuple[str, str], str],
    access_keys: list[str] | None,
    observed_tags: Sequence[str] = (),
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """Group metadata by public family before admission, without a candidate cutoff;
    outside the Postgres authority, only the copies `access_keys` or `observed_tags` keep
    (`source_candidates.coarse_filter`)."""
    if not sources:
        raise ValueError("list discovery requires selected sources")
    bindings = sorted(sources)
    originals = [sources[key] for key in bindings]
    if pg.enabled():
        async with aclosing(_pg_list_candidates(org, bindings, originals)) as rows:
            yield rows
        return
    params: dict[str, Any] = {
        "org": org,
        "nss": sorted({ns for ns, _ in bindings}),
        "bindings": bindings,
        "originals": originals,
    }
    coarse = ""
    if access_keys is not None:
        coarse = f" AND {coarse_filter(params, access_keys, observed_tags)}"
    sql = (
        "SELECT namespace, source_uri, public_namespace, public_uri FROM ("
        "SELECT namespace, source_uri, indexOf({bindings:Array(Tuple(String, String))}, "
        f"(namespace, {COPY_SOURCE_SQL})) AS binding, "
        "arrayElement({originals:Array(String)}, binding) AS public_namespace, "
        "substring(source_uri, 1, greatest(toInt64(length(source_uri)) - 37, 0)) AS public_uri "
        "FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace IN {nss:Array(String)} AND superseded_at IS NULL "
        f"AND {MIRROR_COPY_SQL}{coarse}) WHERE binding > 0 "
        "ORDER BY public_namespace, public_uri, namespace, source_uri FORMAT JSONEachRow"
    )
    async with candidates(sql, params) as rows:
        yield rows


async def ordinary_families(
    org: str, pairs: list[tuple[str, str]], *, include_superseded: bool = False
) -> set[tuple[str, str]]:
    """Find ordinary shadows independently of the caller's filters and page position."""
    if len(pairs) > 64:
        raise ValueError("ordinary shadow batch exceeds bound")
    if not pairs:
        return set()
    pairs = sorted(set(pairs))
    live = "" if include_superseded else " AND superseded_at IS NULL"
    rows = await get_client().query_all(
        "SELECT namespace, source_uri FROM loom.documents FINAL WHERE org = {org:String} "
        "AND (namespace, source_uri) IN {pairs:Array(Tuple(String, String))}"
        + live
        + " LIMIT {limit:UInt32}",
        params={"org": org, "pairs": pairs, "limit": len(pairs) + 1},
    )
    if pg.enabled():
        # Keep the ordinary listing's published rows and unpublished heads as shadows.
        rows = [
            *rows,
            *(
                await pg.fetch(
                    "SELECT h.namespace, h.source_uri FROM loom.knowledge_heads h "
                    "JOIN unnest($2::text[], $3::text[]) AS s(namespace, source_uri) "
                    "ON (h.namespace, h.source_uri) = (s.namespace, s.source_uri) WHERE h.org = $1"
                    + (
                        ""
                        if include_superseded
                        else " AND NOT h.deleted AND h.row ->> 'superseded_at' IS NULL"
                    )
                    + " LIMIT $4",
                    org,
                    [ns for ns, _ in pairs],
                    [uri for _, uri in pairs],
                    len(pairs) + 1,
                )
            ),
        ]
    found = {(str(row["namespace"]), str(row["source_uri"])) for row in rows}
    if not found.issubset(pairs):
        raise ValueError("unexpected ordinary shadow identity")
    return found


LIST_COLUMNS = (
    "org",
    "namespace",
    "source_uri",
    "version",
    "revision",
    "title",
    "source_class",
    "description",
    "tags",
    "ingested_at",
    "superseded_at",
    "blob_path",
    "blob_size",
    "blob_content_type",
    "original_filename",
    "actor",
    "format",
    "ingestion_id",
    "hidden_json",  # the preview is cut at the first hidden passage it holds
    "hidden_checked",
    "hidden_visible",
    "hidden_visible_by",
    "hidden_reviewed",
)
_LOW_CARDINALITY = frozenset({"blob_content_type", "source_class", "format"})  # read as text
# What a list row reads of `metadata` under both authorities: the source date, the
# source name and repository path `text_owner` reads, and the format a transcript's topic
# is read for. ClickHouse holds the link in a column of its own.
_METADATA_KEYS = (DATE_KEY, "source_name", "repo_path", "ingested_format")


async def list_chunk_count(
    org: str, namespace: str, source_uri: str, revision: int, serving: Serving | None
) -> int:
    """Count logical chunks of one admitted copy, including embedding stubs."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "uri": source_uri, "revision": revision}
    version_filter = ""
    if pg.enabled():
        if serving is None or serving.deleted or serving.revision != revision:
            raise ValueError("missing current chunk count proof")
        if serving.chunks_revision != revision or serving.chunks_version is None:
            return 0
        params["version"] = serving.chunks_version
        version_filter = " AND doc_version = {version:UInt64}"
    row = await get_client().query_one(
        "SELECT uniqExact(embedding_model, chunk_idx) AS chunk_count "
        "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri = {uri:String} "
        "AND JSONExtractUInt(chunk_metadata, 'revision') = {revision:UInt64} "
        "AND " + live_chunk_sql(namespace="ns") + version_filter + " LIMIT 1",
        params=params,
    )
    if row is None:
        raise ValueError("missing chunk count result")
    return int(row["chunk_count"])


async def list_projection(
    org: str, namespace: str, source_uri: str, version: int, revision: int
) -> dict[str, Any] | None:
    """Read list fields only after admission, at the admitted live version."""
    if not pg.enabled():
        columns = ", ".join(
            f"toString({col}) AS {col}" if col in _LOW_CARDINALITY else col
            for col in (*LIST_COLUMNS, "content_preview", "source_link")
        )
        columns += "".join(f", JSONExtractString(metadata, '{k}') AS {k}" for k in _METADATA_KEYS)
        return await get_client().query_one(
            f"SELECT {columns} FROM loom.documents FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
            "AND version = {version:UInt64} AND revision = {revision:UInt64} "
            "AND superseded_at IS NULL LIMIT 1",
            params={
                "org": org,
                "ns": namespace,
                "uri": source_uri,
                "version": version,
                "revision": revision,
            },
        )
    # The head's list fields, then the text ones of its version (`document_text.text_at`).
    plain = [c for c in (*LIST_COLUMNS, "metadata") if c not in TEXT_FIELDS]
    fields = ", ".join(f"'{col}', h.row -> '{col}'" for col in plain)
    saved = await pg.fetchrow(
        f"SELECT jsonb_build_object({fields}) AS row, {_OWED} AS owed "
        "FROM loom.knowledge_heads h "
        "WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = $3 "
        "AND NOT h.deleted AND h.row ->> 'version' = $4 AND h.revision = $5 "
        "AND h.row ->> 'revision' = $6 AND h.row ->> 'superseded_at' IS NULL LIMIT 1",
        org,
        namespace,
        source_uri,
        str(version),
        revision,
        str(revision),
    )
    if saved is None:
        return None
    texts = tuple(c for c in (*LIST_COLUMNS, "content_preview") if c in document_text.TEXT_COLUMNS)
    text = await _text(org, namespace, source_uri, version, bool(saved["owed"]), texts)
    if text is None:
        return None
    row = {**decode_row(saved["row"]), **text}
    row.update(metadata_fields(row.pop("metadata", None)))
    return row


# Whether the delivery of the head `h`'s version is owed, read as `pg_documents.heads` reads
# it: one row by its primary key, `settled` never a condition of its scan.
_OWED = (
    "COALESCE((SELECT NOT d.settled FROM loom.knowledge_deliveries d "
    "WHERE (d.org, d.namespace, d.source_uri, d.version) = "
    "(h.org, h.namespace, h.source_uri, h.version)), false)"
)


async def _text(
    org: str, namespace: str, source_uri: str, version: int, owed: bool, columns: tuple[str, ...]
) -> dict[str, Any] | None:
    """The text `columns` of the admitted head's version (`document_text.text_at`). None
    when the read left it out: a head read as owed was published and moved on, or taken
    back, since its read; one that owed nothing is one ClickHouse holds no row of at its
    version, which the read leaves in place."""
    got = await document_text.text_at(
        org, namespace, {source_uri: (version, owed)}, columns=columns
    )
    return got.get(source_uri)


def metadata_fields(metadata: object) -> dict[str, str]:
    """The text a stored `metadata` holds under the source link and `_METADATA_KEYS`,
    '' for none, as the ClickHouse read's `JSONExtractString` answers them."""
    held = json_object(metadata if isinstance(metadata, str) else "")
    return {
        key: held[key] if isinstance(held.get(key), str) else ""
        for key in (LINK_KEY, *_METADATA_KEYS)
    }


@asynccontextmanager
async def chunk_candidates(
    org: str, namespace: str, source_uri: str, model: str
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """Stream one admitted document's live chunk identities, including embedding stubs."""
    sql = (
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        "JSONExtractUInt(chunk_metadata, 'revision') AS revision "
        "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri = {uri:String} AND embedding_model = {model:String} "
        "AND "
        + live_chunk_sql(namespace="ns", model="model")
        + " ORDER BY chunk_idx, doc_version DESC FORMAT JSONEachRow"
    )
    async with candidates(
        sql, {"org": org, "ns": namespace, "uri": source_uri, "model": model}
    ) as rows:
        yield rows


# not a setting: it holds an admin's interactive link check to a short wait on every
# deployment; a read that reaches it fails, and the check answers 503
_LINK_READ_SECONDS = 10


async def uris_by_link(
    org: str,
    namespace: str,
    links: Sequence[str],
    *,
    per_link: int,
    tag: str = "",
    served: Callable[[dict[str, Any]], str] | None = None,
) -> list[tuple[str, str]]:
    """`(source_uri, link)` of the documents of `namespace` whose stored source link is one
    of `links`, at most `per_link` a link in address order, so a link many documents store
    takes no other link's rows. `tag`, a source's `source:` tag, holds the read to that
    source's documents, so no other source's rows take the bound. Read with no FINAL,
    superseded versions included, so a retired document's link is found too: the caller
    confirms each address by its head and judges the head's label and withhold. Each row is
    read under the request's label condition over the namespace's own rows
    (`without_shadows`): a row whose removal lapsed for the caller is not read, and no row
    of the derived shadow is read. With no FINAL the condition judges each stored version,
    and the table is partitioned by month with no merge across a partition, so where the
    condition leaves rows of the namespace out (`LabelScope.narrows`) it also judges each
    address's newest row, deleted or not, under FINAL at the addresses the read finds
    (`_admitted_heads`), before the bound: a document whose newest row the condition hides
    takes no row of a link's bound. `served`, given, renders into a statement's parameters
    the term over `namespace` and `source_uri` that keeps what reads serve now
    (`copy_freshness.Withheld.sql`): the same heads read then also leaves out an address
    whose newest row is live and that term leaves out, so a document the withhold bound
    leaves out takes no row either, and a retired one keeps its place. The links are bound
    a part that fits one value at a time
    (`ch_params.chunks`), a statement each. Each scans the namespace by its name, so the
    read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    out: list[tuple[str, str]] = []
    own = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, own)
    for part in ch_params.chunks(sorted(set(links))):
        params: dict[str, Any] = {
            "org": org,
            "links": part,
            "tag": tag,
            "per": per_link,
            "n": len(part) * per_link,
        }
        names = label_scope.namespaces_sql(own, params)
        linked = (
            f"FROM loom.documents WHERE org = {{org:String}} AND {names} "
            "AND source_link IN {links:Array(String)} "
            "AND ({tag:String} = '' OR has(tags, {tag:String}))"
        )
        kept = served(params) if served else ""
        heads = _admitted_heads(names, kept, linked) if own.narrows or kept else ""
        rows = await get_client().query_all(
            f"SELECT DISTINCT source_uri, source_link {linked}{heads} "
            "ORDER BY source_link, source_uri LIMIT {per:UInt32} BY source_link LIMIT {n:UInt32}",
            params=params,
            settings={"max_execution_time": _LINK_READ_SECONDS},
        )
        out.extend((str(r["source_uri"]), str(r["source_link"])) for r in rows)
    return out


def _admitted_heads(names: str, kept: str, linked: str) -> str:
    """The term that keeps a row of `linked`, a link read of one namespace under the label
    condition `names`, only at an address whose newest row, deleted or not, `names` admits
    and, with `kept`, a term that keeps what reads serve, whose newest row is deleted or
    `kept` keeps: the heads are read under FINAL at the addresses `linked` finds alone, on
    the table's key."""
    served = f" AND (superseded_at IS NOT NULL OR ({kept}))" if kept else ""
    return (
        " AND source_uri IN (SELECT source_uri FROM loom.documents FINAL"
        f" WHERE org = {{org:String}} AND {names}{served}"
        f" AND source_uri IN (SELECT source_uri {linked}))"
    )


@asynccontextmanager
async def link_copies(
    org: str, mirror: str, links: Sequence[str], *, suffix: str = ""
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """Stream `(namespace, source_uri, source_link)` of every copy in `mirror` whose
    stored source link is one of `links`, by link then address, as `uris_by_link` reads
    them but with no row bound: which copies a caller is shown is decided row by row by
    the caller's access check, so no copy it may not read can take another's place.
    `suffix`, the one a source stores its copies under (`mirror_uri_suffix`), holds the
    stream to that source's copies, so another source's copies of a link are not sent.
    The sorted links are bound a part that fits one value at a time, a statement each,
    one after another, so the rows keep their order across the parts."""
    sql = (
        "SELECT DISTINCT namespace, source_uri, source_link FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_link IN {links:Array(String)} AND endsWith(source_uri, {suffix:String}) "
        f"ORDER BY source_link, source_uri SETTINGS max_execution_time = {_LINK_READ_SECONDS} "
        "FORMAT JSONEachRow"
    )

    async def rows() -> AsyncGenerator[dict[str, Any], None]:
        for part in ch_params.chunks(sorted(set(links))):
            params = {"org": org, "ns": mirror, "links": part, "suffix": suffix}
            async with candidates(sql, params) as stream:
                async for row in stream:
                    yield row

    async with aclosing(rows()) as stream:
        yield stream


async def contents(
    org: str, namespace: str, source_uri: str, version: int, revision: int
) -> DocumentRow | None:
    if pg.enabled():
        saved = await pg.fetchrow(
            f"SELECT h.row - $7::text AS row, {_OWED} AS owed FROM loom.knowledge_heads h "
            "WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = $3 "
            "AND NOT h.deleted AND h.row ->> 'version' = $4 AND h.revision = $5 "
            "AND h.row ->> 'revision' = $6 LIMIT 1",
            org,
            namespace,
            source_uri,
            str(version),
            revision,
            str(revision),
            CONTENT_BYTES,
        )
        text = (
            await _text(org, namespace, source_uri, version, bool(saved["owed"]), TEXT_FIELDS)
            if saved
            else None
        )
        row = None if text is None else {**decode_row(saved["row"]), **text}
    else:
        columns = ", ".join(
            f"toString({col}) AS {col}"
            if col in {"blob_content_type", "source_class", "format"}
            else col
            for col in DOCUMENT_COLUMNS
        )
        row = await get_client().query_one(
            f"SELECT {columns} FROM loom.documents FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
            "AND version = {version:UInt64} AND revision = {revision:UInt64} "
            "AND superseded_at IS NULL LIMIT 1",
            params={
                "org": org,
                "ns": namespace,
                "uri": source_uri,
                "version": version,
                "revision": revision,
            },
        )
    return _hydrate(row) if row is not None and row.get("superseded_at") is None else None
