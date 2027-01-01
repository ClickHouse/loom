"""The reads behind `knowledge.inspect`: a namespace's documents grouped by format, source
scheme and state, its live chunks by embedding model, the documents whose chunks search
cannot serve, what the extractor kept of the ingested ones, the namespace's
knowledge.ingest jobs per source, and, for the newest documents, their chunks, retired
versions and jobs.

Every statement filters on (org, namespace), the prefix of each table's sort key.
`loom.documents` holds one row per document, its current version, read with FINAL; an
earlier version is known only through its chunks, which stay in `loom.chunks` and are
retired by a `loom.chunk_supersessions` row. Documents are the namespace's under any
read scope, as every `knowledge.*` read serves them. No statement reads a document's
text; the per-document chunk read measures the listed documents' chunk text only. A
job's error message is not read either: its class is derived from it in the statement.
`loom.knowledge_ingestions` is a ReplacingMergeTree read with FINAL, beside the cancels in
`loom.knowledge_ingest_cancels`, or under the Postgres authority the ids of the open jobs
with a cancel, bound (`pg_jobs.cancelled_open`); its rows are the namespace's under any read
scope, as knowledge.ingest_status serves any of them.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from server.core import label_scope, request_work
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain import hidden_text
from server.knowledge.domain.ingest_states import OPEN_STATES, TURN_MAP_RETRYING
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.media import Waits
from server.knowledge.domain.screen import HELD_UNEMBEDDED
from server.knowledge.store import documents as documents_store
from server.knowledge.store.ingestions import CANCELS, INGESTIONS, UNEXPIRED

# The most format and scheme pairs the grouping returns.
MAX_GROUPS = 1000  # not a setting: a bound on one report's rows, flagged when reached
# The most sample URIs one check collects; a request's sample_limit cuts it further.
MAX_SAMPLES = 100  # not a setting: sample_limit (at most 100) is the caller's knob

_NONE = "'(none)'"
# A source_uri's scheme: the letters before "://", lowercased; '(none)' for a path.
_SCHEME = "lower(extract(source_uri, '^([A-Za-z][A-Za-z0-9+.-]*)://'))"
SCHEME_SQL = f"if({_SCHEME} != '', {_SCHEME}, {_NONE})"
# The path a file extension is read from: the original filename when one was uploaded,
# else the source_uri without its scheme, host, query and fragment.
_PATH = (
    "if(original_filename != '', original_filename, replaceRegexpOne(replaceRegexpOne("
    "source_uri, '^[A-Za-z][A-Za-z0-9+.-]*://[^/]*', ''), '[?#].*$', ''))"
)
_EXT = f"lower(extract({_PATH}, '[.]([A-Za-z0-9]{{1,10}})$'))"
# The format the row records (knowledge.ingest sets it, knowledge.get serves it), else
# the format a source sync converted it from (metadata `ingested_format`: transcript,
# markdown, slides, or the extractor's pdf, pptx or docx), else the stored content
# type, else ".<extension>", else '(none)'.
_SYNCED = "JSONExtractString(metadata, 'ingested_format')"


def format_sql(synced_sql: str) -> str:
    """Document format precedence with a SQL expression for the sync format."""
    return (
        f"if(format != '', toString(format), if({synced_sql} != '', {synced_sql}, "
        f"if(blob_content_type != '', toString(blob_content_type), "
        f"if({_EXT} != '', concat('.', {_EXT}), {_NONE}))))"
    )


FORMAT_SQL = format_sql(_SYNCED)

# A chunk with no vector on purpose: it holds a held value's placeholder
# (`screen.held_unembedded`), so it is neither embedded nor a chunk a reindex would embed.
_HELD = "startsWith(embed_last_error, {held:String})"


async def _docs(params: dict[str, Any], org: str, namespace: str) -> str:
    """The FROM and WHERE of a read of the namespace's documents, its namespace condition
    bound in `params`. Each such read scans the namespace by its names, so the request's
    store figures are held back by its scope (`request_work.decided_scope`) before it is
    built, as `_live_chunks` and `_retired_chunks` hold them."""
    label = await request_work.decided_scope(org, [namespace])
    names = label_scope.namespaces_sql(label, params, prefix="ld")
    return f"FROM loom.documents FINAL WHERE org = {{org:String}} AND {names}"


async def _live_chunks(params: dict[str, Any], org: str, namespace: str) -> str:
    """The FROM and WHERE of a read of the namespace's live chunks, its namespace condition
    bound in `params`; the liveness term reads the retirements of every namespace that
    condition reads, the readable shadow included (`label_scope.read_names`), bound as
    `nss`."""
    scope = await request_work.decided_scope(org, [namespace])
    params["nss"] = label_scope.read_names(scope)
    names = label_scope.namespaces_sql(scope, params, prefix="lc")
    return (
        f"FROM loom.chunks WHERE org = {{org:String}} AND {names} "
        f"AND {live_chunk_sql(namespaces='nss')}"
    )


async def document_groups(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """(doc_format, source_scheme, live, deleted, newest live ingest, earlier revisions,
    unnumbered rows) per pair, at most MAX_GROUPS + 1: one more than MAX_GROUPS means the
    pairs were cut. A row's `revision` numbers its published revisions (1, 2, ...), so
    `revision - 1` earlier ones were published; a row no write numbered reads 0. A
    tombstone a labelled write left when it moved its document into the derived shadow
    counts nowhere for a request that does not read the moved row
    (`documents.moved_and`)."""
    params: dict[str, Any] = {"org": org, "cap": MAX_GROUPS + 1}
    docs = await _docs(params, org, namespace)
    docs += await documents_store.moved_and(params, org, namespace)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {FORMAT_SQL} AS doc_format, {SCHEME_SQL} AS source_scheme,
               countIf(superseded_at IS NULL) AS live,
               countIf(superseded_at IS NOT NULL) AS deleted,
               maxIf(ingested_at, superseded_at IS NULL) AS newest,
               sumIf(revision - 1, revision > 0) AS earlier_revisions,
               countIf(revision = 0) AS unnumbered
        {docs}
        GROUP BY doc_format, source_scheme
        ORDER BY live DESC, deleted DESC, doc_format, source_scheme
        LIMIT {{cap:UInt32}}
        """,
        # One past the cap, so a full read is told apart from a cut one.
        params=params,
    )


async def _retired_chunks(
    params: dict[str, Any], org: str, namespace: str, narrowed: str = ""
) -> str:
    """The FROM and WHERE of a read of the chunks of the namespace's retired ingestions that
    the label condition admits, its terms bound in `params`. A retirement row carries no
    label column (`chunks.retire_versions` writes it from the versions a write retires),
    so it is counted through the chunks of the ingestion it retires, which carry their
    document's label: a retirement of a version whose chunks the request does not read, a
    labelled document's under a set it does not hold among them, or one no chunk backs,
    counts nowhere. The retirements are read in every namespace the condition reads, the
    readable shadow included (`label_scope.read_names`), bound as `nss`; `narrowed` is a
    further term both sides take. The chunks are matched on the retirement's whole key,
    whose first three columns are the chunks' sort key after `org`, so the primary index
    prunes by address. The chunks of a document a labelled write moved into the derived
    shadow, at the address of the tombstone it left under the namespace, count nowhere for
    a request that does not read the moved row (`documents.moved_and`)."""
    scope = await request_work.decided_scope(org, [namespace])
    params["nss"] = label_scope.read_names(scope)
    names = label_scope.namespaces_sql(scope, params, prefix="lr")
    moved = await documents_store.moved_and(params, org, namespace, where=narrowed, deleted="1")
    return (
        f"FROM loom.chunks WHERE org = {{org:String}} AND {names}{narrowed}{moved}"
        " AND (namespace, embedding_model, source_uri, doc_version) IN ("
        "SELECT namespace, embedding_model, source_uri, doc_version"
        " FROM loom.chunk_supersessions"
        f" WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}{narrowed})"
    )


async def retired_versions(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """Distinct (document, chunk version) pairs whose chunks were retired, across models,
    of the chunks the request reads (`_retired_chunks`): the revisions a later write or a
    delete replaced, and every knowledge.ingest attempt that inserted chunks and never
    published a document row (failed, cancelled, or beaten by a later write), which no
    revision numbers."""
    params: dict[str, Any] = {"org": org}
    retired = await _retired_chunks(params, org, namespace)
    row = await (ch or _default_client()).query_one(
        f"SELECT uniqExact(namespace, source_uri, doc_version) AS n {retired}",
        params=params,
    )
    return int(row["n"]) if row else 0


async def chunk_models(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """(model, live, embedded, held) over the namespace's live chunks, most first: one row
    per embedding model the namespace was written under; `held` the chunks with no vector
    on purpose (`_HELD`). The chunks left live below a tombstone a labelled write left
    when it moved its document into the derived shadow count nowhere for a request that
    does not read the moved row (`documents.moved_and`), as at an address that never held
    a document."""
    params: dict[str, Any] = {"org": org, "held": HELD_UNEMBEDDED}
    chunks = await _live_chunks(params, org, namespace)
    chunks += await documents_store.moved_and(params, org, namespace, deleted="1")
    return await (ch or _default_client()).query_all(
        f"""
        SELECT toString(embedding_model) AS model, count() AS live,
               countIf(embedding_dim > 0) AS embedded,
               countIf(embedding_dim = 0 AND {_HELD}) AS held
        {chunks}
        GROUP BY model
        ORDER BY live DESC, model
        """,
        params=params,
    )


async def chunk_health(
    org: str, namespace: str, model: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """Over the live documents: how many there are, and how many (with up to MAX_SAMPLES
    URIs each) have no live chunk, a live chunk with no vector, live chunks none of which
    is under `model`, or live chunks of more than one version under `model`. A document's
    chunks are those stored with it, under its own name and address: a person's kept
    document in the derived shadow and the shared one in the target at one address are
    two documents. The documents are filtered in a derived table before the join (CH
    26.5's analyzer fails a WHERE on a FINAL join side, NOT_FOUND_COLUMN_IN_BLOCK), and a
    missing chunk side reads as 0 under either `join_use_nulls`."""
    n = MAX_SAMPLES
    checks = {
        "without_chunks": "ifNull(c.live, 0) = 0",
        "unembedded": "ifNull(c.unembedded, 0) > 0",
        "other_model": "ifNull(c.live, 0) > 0 AND ifNull(c.current, 0) = 0",
        "mixed_versions": "ifNull(c.versions, 0) > 1",
    }
    # Per check: the matches, their URIs, and the ones knowledge.ingest published (a text
    # write would turn those into text documents), with theirs.
    ingested = "d.ingestion_id != ''"
    columns = ",\n".join(
        f"countIf({cond}) AS {name}, groupArrayIf({n})(d.source_uri, {cond}) AS {name}_uris, "
        f"countIf({cond} AND {ingested}) AS {name}_ingested, "
        f"groupArrayIf({n})(d.source_uri, {cond} AND {ingested}) AS {name}_ingested_uris"
        for name, cond in checks.items()
    )
    params: dict[str, Any] = {"org": org, "model": model, "held": HELD_UNEMBEDDED}
    docs = await _docs(params, org, namespace)
    chunks = await _live_chunks(params, org, namespace)
    return await (ch or _default_client()).query_one(
        f"""
        SELECT count() AS live_docs,
               {columns}
        FROM (
            SELECT namespace, source_uri, ingestion_id {docs} AND superseded_at IS NULL
        ) AS d
        LEFT JOIN (
            SELECT namespace, source_uri, count() AS live,
                   countIf(embedding_model = {{model:String}}) AS current,
                   countIf(embedding_dim = 0 AND NOT {_HELD}) AS unembedded,
                   uniqExactIf(doc_version, embedding_model = {{model:String}}) AS versions
            {chunks}
            GROUP BY namespace, source_uri
        ) AS c ON d.namespace = c.namespace AND d.source_uri = c.source_uri
        """,
        params=params,
    )


# What an extraction's coverage (the artifact's, kept on the document row as JSON) says,
# without its failed units' names, which can be the source's own keys.
_LOST = "arrayDistinct(JSONExtract(coverage, 'lost', 'Array(String)'))"
_COVERAGE_COLUMNS = (
    "coverage != '' AS has_coverage, JSONExtractString(coverage, 'unit') AS cov_unit, "
    "JSONExtractInt(coverage, 'total') AS cov_total, "
    "JSONExtractInt(coverage, 'extracted') AS cov_extracted, "
    "JSONLength(coverage, 'failed') AS cov_failed, "
    f"{_LOST} AS cov_lost"
)
# Not complete: a unit not extracted, failed, or a capability lost. Read from the counts, not
# the stored `complete`, so a coverage written without it is not judged complete.
_INCOMPLETE = (
    "(JSONExtractInt(coverage, 'extracted') < JSONExtractInt(coverage, 'total') "
    "OR JSONLength(coverage, 'failed') > 0 OR length(" + _LOST + ") > 0)"
)


async def extraction_health(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """Over the live documents an extraction published (a coverage on the row): how many,
    how many are incomplete with up to MAX_SAMPLES URIs, and per capability `lost` names
    the documents that lost it (`lost_names`, `lost_counts`, most first, at most
    MAX_GROUPS + 1: one more means cut)."""
    lost = f"sumMap({_LOST}, arrayMap(x -> toUInt64(1), {_LOST}))"
    params: dict[str, Any] = {"org": org, "cap": MAX_GROUPS + 1}
    docs = await _docs(params, org, namespace)
    return await (ch or _default_client()).query_one(
        f"""
        SELECT count() AS documents, countIf({_INCOMPLETE}) AS incomplete,
               groupArrayIf({MAX_SAMPLES})(source_uri, {_INCOMPLETE}) AS incomplete_uris,
               arraySlice(arraySort((n, c) -> (-c, n), ({lost}).1, ({lost}).2), 1,
                          {{cap:UInt32}}) AS lost_names,
               arraySlice(arrayReverseSort(({lost}).2), 1, {{cap:UInt32}}) AS lost_counts
        {docs} AND superseded_at IS NULL AND coverage != ''
        """,
        params=params,
    )


# The live documents of a checked format: an ingested DOCX, HTML or PDF file, or a synced
# file extracted from one.
_CHECKABLE = (
    "(toString(format) IN {checked:Array(String)} OR (format = ''"
    " AND JSONExtractString(metadata, 'ingested_format') IN {checked:Array(String)}))"
)


async def hidden_text_health(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """Over the live documents: those of a checked format, those holding a detected hidden
    passage, those of a checked format whose latest extraction did not check (and of them
    those without a stored original, which a recheck cannot help), and those holding a
    passage no person reviewed since one did; up to MAX_SAMPLES URIs of the two lists."""
    params: dict[str, Any] = {
        "org": org,
        "detected": sorted(hidden_text.DETECTED),
        "checked": list(hidden_text.CHECKED_FORMATS),
    }
    docs = await _docs(params, org, namespace)
    return await (ch or _default_client()).query_one(
        f"""
        SELECT countIf(of_checked) AS checkable, countIf(holds) AS holding,
               countIf(of_checked AND hidden_checked = 0) AS not_checked,
               countIf(of_checked AND hidden_checked = 0 AND NOT has_original)
                   AS not_checked_no_original,
               countIf(holds AND hidden_visible_by != '' AND fresh) AS new_since_review,
               groupArrayIf({MAX_SAMPLES})(source_uri, of_checked AND hidden_checked = 0)
                   AS not_checked_uris,
               groupArrayIf({MAX_SAMPLES})(
                   source_uri, of_checked AND hidden_checked = 0 AND NOT has_original
               ) AS no_original_uris
        FROM (
            SELECT source_uri, hidden_checked, hidden_visible_by,
                   arrayMap(x -> (JSONExtractString(x, 'reason'),
                                  JSONExtractString(x, 'passage_sha256')),
                            JSONExtractArrayRaw(hidden_json)) AS spans,
                   arrayExists(s -> s.1 IN {{detected:Array(String)}}, spans) AS holds,
                   arrayExists(s -> s.1 IN {{detected:Array(String)}}
                                    AND NOT has(hidden_reviewed, s.2), spans) AS fresh,
                   {_CHECKABLE} AS of_checked,
                   (blob_path != '' AND blob_erased_at IS NULL) AS has_original
            {docs} AND superseded_at IS NULL)
        """,
        params=params,
    )


async def hidden_text_by_reason(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Per hidden-text reason, the live documents holding a passage of it, most first, at
    most 32 reasons, each with up to MAX_SAMPLES URIs."""
    params: dict[str, Any] = {"org": org}
    docs = await _docs(params, org, namespace)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT reason, count() AS documents, groupArray({MAX_SAMPLES})(source_uri) AS samples
        FROM (SELECT source_uri,
                     arrayJoin(arrayDistinct(arrayMap(x -> JSONExtractString(x, 'reason'),
                                                      JSONExtractArrayRaw(hidden_json)))) AS reason
              {docs} AND superseded_at IS NULL AND hidden_json != '')
        GROUP BY reason ORDER BY documents DESC, reason LIMIT 32
        """,
        params=params,
    )


async def newest_documents(
    org: str,
    namespace: str,
    *,
    limit: int,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest live documents, at most `limit`, ties broken by source_uri, with the
    namespace that stores each (the target's derived shadow for a labelled one), their
    source class, revision and the ingestion that published them ('' for a text write).
    `exclude` sets its values in the statement's parameters and returns a term over
    `namespace` and `source_uri` for the rows the listing leaves out, which take no place
    of the `limit`; '' leaves out none."""
    params: dict[str, Any] = {"org": org, "lim": limit}
    docs = await _docs(params, org, namespace)
    left_out = exclude(params) if exclude is not None else ""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, title, toString(source_class) AS source_class, version,
               revision, ingestion_id, ingested_at, {FORMAT_SQL} AS doc_format,
               {SCHEME_SQL} AS source_scheme, {_COVERAGE_COLUMNS}
        {docs} AND superseded_at IS NULL{f" AND {left_out}" if left_out else ""}
        ORDER BY ingested_at DESC, source_uri DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def one_document(
    org: str, namespace: str, source_uri: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The document at `source_uri`, live or deleted, as `newest_documents` reads a row,
    with `superseded_at`; empty when the namespace has none there.
    The label condition may admit a row under the target and one under its derived shadow
    (a labelled write over an unlabelled document leaves the target's tombstone beside
    the shadow's live row): of the rows it admits, the newest live one answers, else the
    newest deleted one. A tombstone of the target answers no request whose condition hides
    the address's newest row under the shadow, live or deleted at its version or past it,
    other than another person's kept version the request does not read, which decides
    nothing there (`documents.moved_and`): the address holds nothing, as
    `source_claims.served_document` judges it by both names' rows before the condition."""
    params: dict[str, Any] = {"org": org, "uri": source_uri}
    docs = await _docs(params, org, namespace)
    docs += await documents_store.moved_and(
        params, org, namespace, where=" AND source_uri = {uri:String}", at=[source_uri]
    )
    return await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, title, toString(source_class) AS source_class, version,
               revision, ingestion_id, ingested_at, superseded_at, {FORMAT_SQL} AS doc_format,
               {SCHEME_SQL} AS source_scheme, {_COVERAGE_COLUMNS}
        {docs} AND source_uri = {{uri:String}}
        ORDER BY superseded_at IS NULL DESC, version DESC
        LIMIT 1
        """,
        params=params,
    )


async def head_notes(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, int], tuple[str, str]]:
    """(namespace, source_uri, revision) -> the live revision's change note and the person
    who published it from a draft, for each of `source_uris` with a live document, by the
    namespace that stores it: a person's kept document and the shared one at an address
    each keep their own."""
    if not source_uris:
        return {}
    # The target and its derived shadow each hold at most one live document an address.
    params: dict[str, Any] = {"org": org, "uris": source_uris, "n": 2 * len(source_uris)}
    docs = await _docs(params, org, namespace)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, revision, change_note, published_by
        {docs} AND source_uri IN {{uris:Array(String)}} AND superseded_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        params=params,
    )
    return {
        (str(r["namespace"]), str(r["source_uri"]), int(r["revision"])): (
            str(r["change_note"]),
            str(r["published_by"]),
        )
        for r in rows
    }


async def document_chunks(
    org: str, namespace: str, source_uris: list[str], model: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Per listed document, by the namespace that stores it and its address, its live
    chunks: counts by state, versions under `model`, characters per chunk (min, median,
    max) and the models they were written under."""
    if not source_uris:
        return []
    params: dict[str, Any] = {
        "org": org,
        "uris": source_uris,
        "model": model,
        "held": HELD_UNEMBEDDED,
    }
    chunks = await _live_chunks(params, org, namespace)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, count() AS live,
               countIf(embedding_model = {{model:String}} AND embedding_dim > 0) AS searchable,
               countIf(embedding_dim = 0 AND NOT {_HELD}) AS unembedded,
               countIf(embedding_model != {{model:String}}) AS other_model,
               uniqExactIf(doc_version, embedding_model = {{model:String}}) AS versions,
               min(lengthUTF8(content)) AS min_chars,
               toUInt64(quantileExact(0.5)(lengthUTF8(content))) AS median_chars,
               max(lengthUTF8(content)) AS max_chars,
               arraySort(groupUniqArray(toString(embedding_model))) AS models
        {chunks} AND source_uri IN {{uris:Array(String)}}
        GROUP BY namespace, source_uri
        """,
        params=params,
    )


async def document_retired_versions(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], int]:
    """(namespace, source_uri) -> distinct versions whose chunks were retired, for the
    listed addresses, of the chunks the request reads (`_retired_chunks`), by the
    namespace that stores them: a caller adds those of a name a document moved from to
    its own (`serving.in_history_of`)."""
    if not source_uris:
        return {}
    params: dict[str, Any] = {"org": org, "uris": source_uris}
    retired = await _retired_chunks(
        params, org, namespace, " AND source_uri IN {uris:Array(String)}"
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri, uniqExact(doc_version) AS n {retired}"
        " GROUP BY namespace, source_uri",
        params=params,
    )
    return {(str(r["namespace"]), str(r["source_uri"])): int(r["n"]) for r in rows}


async def stored_names(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Each name of those the label condition reads that holds a document at one of
    `source_uris`, live or deleted: its `namespace`, `source_uri`, whether the document
    is `live` and its `label_set_id`, which says whether it is a person's kept one. The
    target and its derived shadow both hold one when a person's kept document stands
    beside the shared one, or when a write moved the document between them."""
    if not source_uris:
        return []
    # The target and its derived shadow each hold at most one document an address.
    params: dict[str, Any] = {"org": org, "uris": source_uris, "n": 2 * len(source_uris)}
    docs = await _docs(params, org, namespace)
    return await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri, superseded_at IS NULL AS live, label_set_id {docs}"
        " AND source_uri IN {uris:Array(String)} LIMIT {n:UInt32}",
        params=params,
    )


# The most longer URIs `longer_document_uris` returns.
MAX_LONGER = 1000  # not a setting: a bound on one report's rows, flagged when reached


async def longer_document_uris(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The documents, live or deleted, whose source_uri extends one of `source_uris` with
    `#` (`doc#v2` for `doc`), at most MAX_LONGER + 1 (one more means cut): a citation of
    `doc#v2#Intro` names `doc#v2`, not `doc`, as `loom decisions extract` reads it. Reads
    the sort-key column. A tombstone a labelled write left when it moved its document into
    the derived shadow names none for a request that does not read the moved row
    (`documents.moved_and`)."""
    if not source_uris:
        return []
    params: dict[str, Any] = {"org": org, "uris": source_uris, "cap": MAX_LONGER + 1}
    longer = " AND arrayExists(u -> startsWith(source_uri, concat(u, '#')), {uris:Array(String)})"
    docs = await _docs(params, org, namespace)
    docs += await documents_store.moved_and(params, org, namespace, where=longer)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT DISTINCT source_uri {docs}{longer}
        ORDER BY source_uri
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )
    return [str(r["source_uri"]) for r in rows]


# ---- knowledge.ingest jobs ----

_OPEN = "job_state IN {open:Array(String)}"
# A job's order among its source's: by when it was queued, then by id.
_JOB_KEY = "(created_at, toString(ingestion_id))"  # the queue's order (`ingestions.due`)
# An outage a job is waiting to retry (pending, error_code `retrying`, or `dependency_hold`
# while the dependency is held), or one that used up knowledge_ingest_max_attempts (failed,
# `retries_exhausted`): its message tells its class. A retried job a worker took again is
# processing and still carries its code and message until the run ends; that run is the
# backlog's, whatever stopped the last one.
_OUTAGE = (
    "((job_code IN ('retrying', 'dependency_hold') AND job_state = 'pending') "
    "OR job_code = 'retries_exhausted')"
)
# The messages the extractor client raises when its service cannot take the source
# (server/knowledge/app/extractors.py: ExtractorUnavailable), and among them the ones that
# say the service refused the server's credential.
EXTRACTOR_MESSAGE_RE = "^(the extractor|the extraction took|no extractor)"
REFUSED_CREDENTIAL_RE = "^the extractor(.s capabilities)? answered (401|403|407)$"
# The codes of an audio or video job that is the deployment's to answer, not the file's:
# no transcriber takes its format, its remote transcriber has no price, or a wait for a
# transcriber that cannot be reached.
_TRANSCRIBER_CODES = ("no_extractor", "stt_unpriced", Waits.EXTRACTOR_UNAVAILABLE.value)
# The other waits of an audio or video job (`media.Waits`: a quota, the spend share, a busy
# transcriber, an unread opt-out list): it runs again once its wait ends, as a retry does.
_WAITS = tuple(w.value for w in Waits if w.value not in _TRANSCRIBER_CODES)


def _listed(codes: Sequence[str]) -> str:
    """`codes` as the items of a SQL list."""
    return ", ".join(f"'{c}'" for c in codes)


# Why a job's last attempt failed (FailureClass in the wire model), read from its
# error_code and, for an outage, the class of its message. An outage that is neither the
# extractor's nor a refused credential is `retrying` while it waits, a hold of its
# dependency included, and `retries_exhausted` once it failed (a store or embedder outage,
# or runs cut off before they finished), and so are a published transcript's job waiting
# out a store outage to write its turn map and an audio or video job's other waits
# (`_WAITS`). An artifact that breaks the contract (`invalid_artifact`, the server's own
# check) is the extractor's, not the file's, as an audio or video job's
# `_TRANSCRIBER_CODES` are. Every code not named is the source's: the extractor's own
# refusals (format_mismatch, encoding, corrupt, resource_limit when it passes its own
# memory or output limit, ...) and the server's of what it made (incomplete_extraction,
# no_text, too_large, resource_limit for an artifact over
# document_extractor_max_artifact_bytes).
FAILURE_CLASS_SQL = (
    "multiIf(job_code = '', '', "
    f"job_code = 'original_gone' OR ({_OUTAGE} AND match(error_message, "
    f"'{REFUSED_CREDENTIAL_RE}')), 'missing_access', "
    f"job_code IN ('format_unavailable', 'invalid_artifact', {_listed(_TRANSCRIBER_CODES)}) OR "
    f"({_OUTAGE} AND match(error_message, "
    f"'{EXTRACTOR_MESSAGE_RE}')), 'extractor_unavailable', "
    "job_code IN ('retrying', 'retries_exhausted', 'revision_conflict', 'cancelled', "
    f"'internal'), job_code, "
    f"job_code IN ('{TURN_MAP_RETRYING}', 'dependency_hold', {_listed(_WAITS)}), 'retrying', "
    "'bad_content')"
)
# A job's fields as the report returns them, each read off the newest job of a source
# (`latest_<name>`) and off its oldest open one (`open_<name>`).
_JOB_FIELDS = {
    "ingestion_id": "toString(ingestion_id)",
    "state": "job_state",
    "stage": "stage",
    "attempts": "attempts",
    "error_code": "job_code",
    "failure_class": FAILURE_CLASS_SQL,
    "queued_at": "created_at",
    "updated_at": "job_updated_at",
    "next_attempt_at": "next_attempt_at",
    # Processing, and not updated within the job's lease: its worker stopped.
    "stalled": "job_state = 'processing' "
    "AND job_updated_at <= now64(3) - toIntervalMillisecond({lease_ms:UInt64})",
    # What the format it was extracted as is read from: knowledge.ingest's `format`
    # option, the file name and the media type (server.core.document_formats.format_of);
    # an audio or video job's format is its row's, which its options never declare.
    "filename": "filename",
    "content_type": "toString(content_type)",
    "declared_format": (
        "if(job_format IN ('audio', 'video'), job_format, JSONExtractString(options, 'format'))"
    ),
}
_STATES = ("pending", "processing", "ready", "partial", "failed", "cancelled")


# The jobs with a cancel requested: the namespace's loom.knowledge_ingest_cancels rows, or
# the ids a job read binds (`_job_params`).
_CH_CANCELS = f"""(
                   SELECT ingestion_id FROM {CANCELS}
                   WHERE org = {{org:String}} AND namespace = {{ns:String}}
               )"""
_BOUND_CANCELS = "{cancelled:Array(UUID)}"
# A job a cancel still stops: a pending one, unless it published and waits to write its
# turn map.
_CANCELLABLE = f"state = 'pending' AND error_code != '{TURN_MAP_RETRYING}'"


def _jobs(where: str, cancels: Sequence[str] | None) -> str:
    """The namespace's job rows, with the state knowledge.ingest_status answers: a pending
    job with a cancel requested (which no worker has acted on yet) is cancelled, unless it
    published and waits to write its turn map, which a cancel does not undo; its other
    fields are its row's. The columns the report derives are renamed (`job_state`,
    `job_code`, `job_updated_at`, `job_format`), so none shadows a stored one. A row past
    the table's TTL, which a merge drops only later, is left out, as the queue leaves it
    out (`ingestions.UNEXPIRED`)."""
    cancels_sql = _CH_CANCELS if cancels is None else _BOUND_CANCELS
    return f"""
        SELECT source_uri, ingestion_id, created_at, next_attempt_at, attempts,
               toString(stage) AS stage, error_message, filename, content_type, options,
               toString(format) AS job_format,
               {_CANCELLABLE} AND ingestion_id IN {cancels_sql} AS cancel_pending,
               if(cancel_pending, 'cancelled', toString(state)) AS job_state,
               if(cancel_pending, 'cancelled', toString(error_code)) AS job_code,
               updated_at AS job_updated_at
        FROM {INGESTIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {UNEXPIRED}{where}
    """


async def _job_docs(params: dict[str, Any], org: str, namespace: str, where: str = "") -> str:
    """`_docs` for the job sections of the namespace's report, over the sources `where`
    names: a tombstone a labelled write left when it moved its document into the derived
    shadow is no document row of its source for a request that does not read the moved
    row (`documents.moved_and`), so its jobs read as those of a source with no document
    that no write replaced, as a hidden document's do."""
    docs = await _docs(params, org, namespace)
    return docs + await documents_store.moved_and(params, org, namespace, where=where)


# Of the document rows a request reads at one address, those the label condition and
# `documents.moved_and` keep, the one it is served (`source_claims.judged_head`): the
# newest live one by version, else the newest deleted one, the derived shadow's at one
# version (`label_scope.judged_rows`).
_SERVED = "(superseded_at IS NULL, version, namespace)"


def _per_source(where: str, cancels: Sequence[str] | None, docs: str) -> str:
    """One row per source_uri with jobs in the namespace: its job counts, its newest job and
    its oldest open one (the one a worker runs next; empty fields when none is open);
    whether it has a live document; and whether a write replaced its jobs (`replaced`: none
    is open, and the source's document row was written or deleted after the newest ended).
    A text write and a delete write no job row, so only the document row tells a failure a
    later write made moot; `docs` reads those rows (`_job_docs`). A metadata edit, with or
    without reindex, and a write of the text the document holds with no new original keep
    `ingested_at` and replace nothing; a draft's publish stores its own time, whatever its
    text.
    `ingested_at` and `superseded_at` count seconds: a write in the second the job ended
    does not replace it.
    A request may read a row of the address under the namespace and one under its derived
    shadow: a reader of the set a labelled write moved the document into reads the
    tombstone it left and the moved row, and a person who kept a version reads it beside
    the shared document. The source is judged by the one it is served (`_SERVED`), so it
    counts once, as at an address that holds that row alone."""
    latest = ", ".join(f"argMax({e}, {_JOB_KEY}) AS latest_{n}" for n, e in _JOB_FIELDS.items())
    oldest_open = ", ".join(
        f"argMinIf({e}, {_JOB_KEY}, {_OPEN}) AS open_{n}" for n, e in _JOB_FIELDS.items()
    )
    states = ", ".join(f"countIf(job_state = '{s}') AS {s}" for s in _STATES)
    return f"""
        SELECT j.*, ifNull(d.doc_live, 0) AS has_document,
               j.open_jobs = 0 AND ifNull(d.doc_written_at, toDateTime(0))
                   > toDateTime(j.latest_updated_at) AS replaced
        FROM (
            SELECT source_uri, count() AS jobs, countIf({_OPEN}) AS open_jobs,
                   {latest}, {oldest_open}, {states},
                   countIf({_JOB_FIELDS["stalled"]}) AS stalled
            FROM ({_jobs(where, cancels)})
            GROUP BY source_uri
        ) AS j
        LEFT JOIN (
            SELECT source_uri, argMax(superseded_at IS NULL, {_SERVED}) AS doc_live,
                   argMax(ifNull(superseded_at, ingested_at), {_SERVED}) AS doc_written_at
            {docs}{where}
            GROUP BY source_uri
        ) AS d ON j.source_uri = d.source_uri
    """


# The job a source's findings judge: its oldest open one when one is open, else its newest.
_CURRENT = "if(j.open_jobs > 0, j.open_{0}, j.latest_{0})"
# code: the predicate over a source's jobs; a source a later write replaced matches none. A
# backlog is an open job whose last attempt did not fail, or failed on an outage it retries;
# an extractor or access failure of an open job is that failure's, not the backlog's.
INGEST_CHECKS = {
    "ingest_backlog": "j.open_jobs > 0 AND j.open_failure_class IN ('', 'retrying')",
    "extractor_unavailable": f"{_CURRENT.format('failure_class')} = 'extractor_unavailable'",
    "ingest_missing_access": f"{_CURRENT.format('failure_class')} = 'missing_access'",
    "ingest_content_rejected": f"{_CURRENT.format('failure_class')} = 'bad_content'",
    # Failed on the server's side: an outage that used up its attempts, runs cut off before
    # they finished, or a defect.
    "ingest_failed_on_server": (
        f"{_CURRENT.format('failure_class')} IN ('retries_exhausted', 'internal')"
    ),
}


def _lease_ms(lease_s: float) -> int:
    return int(lease_s * 1000)


def _job_params(
    org: str, namespace: str, lease_s: float, cancels: Sequence[str] | None
) -> dict[str, Any]:
    """The parameters every job read binds. `cancels`: the ids of the open jobs with a
    cancel, which the read binds (under the Postgres authority, `pg_jobs.cancelled_open`);
    None reads loom.knowledge_ingest_cancels."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "open": list(OPEN_STATES),
        "lease_ms": _lease_ms(lease_s),
    }
    if cancels is not None:
        params["cancelled"] = list(cancels)
    return params


async def ingestion_health(
    org: str,
    namespace: str,
    *,
    lease_s: float,
    cancels: Sequence[str] | None,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """Over the namespace's sources with a job: how many, how many have no live document
    (and no write replaced their jobs), how many a write replaced, jobs by state (and
    processing ones past their lease), when the oldest open job was queued, and per
    INGEST_CHECKS predicate the sources that match, none replaced, up to MAX_SAMPLES
    (source_uri, ingestion_id) pairs, and how many of them have no live document."""
    n = MAX_SAMPLES
    no_doc = "j.has_document = 0"
    current_id = _CURRENT.format("ingestion_id")
    # A source a later write replaced matches no check.
    checks = {code: f"NOT j.replaced AND ({cond})" for code, cond in INGEST_CHECKS.items()}
    columns = ",\n".join(
        f"countIf({c}) AS {code}, "
        f"groupArrayIf({n})(tuple(j.source_uri, {current_id}), {c}) AS {code}_samples, "
        f"countIf({c} AND {no_doc}) AS {code}_without_document"
        for code, c in checks.items()
    )
    states = ", ".join(f"sum(j.{s}) AS {s}" for s in (*_STATES, "stalled"))
    params = _job_params(org, namespace, lease_s, cancels)
    docs = await _job_docs(params, org, namespace)
    return await (ch or _default_client()).query_one(
        f"""
        SELECT count() AS sources, countIf({no_doc} AND NOT j.replaced) AS without_document,
               countIf(j.replaced) AS replaced, {states},
               sum(j.open_jobs) AS open_jobs,
               minIf(j.open_queued_at, j.open_jobs > 0) AS oldest_open_queued_at,
               {columns}
        FROM ({_per_source("", cancels, docs)}) AS j
        """,
        params=params,
    )


async def source_jobs(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    lease_s: float,
    cancels: Sequence[str] | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per listed source_uri with a job: its job counts, newest job and oldest open one."""
    if not source_uris:
        return []
    params: dict[str, Any] = {**_job_params(org, namespace, lease_s, cancels), "uris": source_uris}
    listed = " AND source_uri IN {uris:Array(String)}"
    docs = await _job_docs(params, org, namespace, listed)
    return await (ch or _default_client()).query_all(
        _per_source(listed, cancels, docs),
        params=params,
    )


async def sources_without_document(
    org: str,
    namespace: str,
    *,
    limit: int,
    lease_s: float,
    cancels: Sequence[str] | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The sources with a job and no live document that no write replaced (a first ingest,
    or one after a delete, queued, running or failed), newest job first, at most
    `limit`."""
    params: dict[str, Any] = {**_job_params(org, namespace, lease_s, cancels), "lim": limit}
    docs = await _job_docs(params, org, namespace)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT * FROM ({_per_source("", cancels, docs)}) WHERE has_document = 0 AND NOT replaced
        ORDER BY latest_queued_at DESC, source_uri
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# The most sources `format_unavailable_sources` returns.
MAX_FORMAT_SOURCES = 1000  # not a setting: a bound on one report's rows, flagged when reached


async def format_unavailable_sources(
    org: str,
    namespace: str,
    *,
    lease_s: float,
    cancels: Sequence[str] | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The sources whose current job (the open one, else the newest) failed because no
    configured extractor takes its format (error_code format_unavailable, or no_extractor
    for audio and video), no write having replaced it: each with that job's id and what
    its format is read from (filename, content_type, declared_format), at most
    MAX_FORMAT_SOURCES + 1 (one more means cut). `cancels` as `_job_params` takes it;
    under the Postgres authority a caller may bind none, which cannot change the answer: a
    pending job has not failed, and while it is open no later job of its source has run (a
    source's jobs run oldest first), so with or without its cancel the source's current job
    did not fail."""
    current = {n: _CURRENT.format(n) for n in ("ingestion_id", "filename", "content_type")}
    params: dict[str, Any] = {
        **_job_params(org, namespace, lease_s, cancels),
        "cap": MAX_FORMAT_SOURCES + 1,
    }
    docs = await _job_docs(params, org, namespace)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT j.source_uri AS source_uri, {current["ingestion_id"]} AS ingestion_id,
               {current["filename"]} AS filename, {current["content_type"]} AS content_type,
               {_CURRENT.format("declared_format")} AS declared_format
        FROM ({_per_source("", cancels, docs)}) AS j
        WHERE NOT j.replaced
          AND {_CURRENT.format("error_code")} IN ('format_unavailable', 'no_extractor')
        ORDER BY source_uri
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )


async def extraction_by_format(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Per format of the live documents an extraction published (a coverage on the row):
    how many, how many are incomplete with up to MAX_SAMPLES URIs, and the capabilities
    their coverage lost (`lost`, distinct, sorted), and the media types of the originals
    behind the incomplete extractions and behind the complete ones (`incomplete_types`,
    `complete_types`, distinct, sorted: a media-type route may have sent them), most
    incomplete first, at most MAX_GROUPS + 1 formats (one more means cut)."""
    params: dict[str, Any] = {"org": org, "cap": MAX_GROUPS + 1}
    docs = await _docs(params, org, namespace)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {FORMAT_SQL} AS doc_format, count() AS documents,
               countIf({_INCOMPLETE}) AS incomplete,
               groupArrayIf({MAX_SAMPLES})(source_uri, {_INCOMPLETE}) AS incomplete_uris,
               arraySort(groupUniqArrayArray({_LOST})) AS lost,
               arraySort(groupUniqArrayIf(toString(blob_content_type), {_INCOMPLETE}))
                   AS incomplete_types,
               arraySort(groupUniqArrayIf(toString(blob_content_type), NOT {_INCOMPLETE}))
                   AS complete_types
        {docs} AND superseded_at IS NULL AND coverage != ''
        GROUP BY doc_format
        ORDER BY incomplete DESC, doc_format
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )
