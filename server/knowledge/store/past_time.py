"""The statements of a document read at a past record time, and of a document's list of
ingestions.

`loom.chunks` keeps the chunks of every published ingestion and
`loom.chunk_supersessions` records when each was retired, so the passages a namespace
served at a record time are read with `live_chunk_at_sql`. A read takes the chunks of the
namespace and of each derived shadow its reader may read, and the retirements filed under
those names (`label_scope.read_names`): an ingestion's retirement is filed under the name
it is stored under. A restore removes the retirement rows of the delete it undoes; its
row in `loom.audit_log`, filed under the namespace with the name those rows were filed
under in its label, holds the delete's time and the version the restore wrote.
`restores_after` reads the rows of those names, and `passages_at` and `ingestions_at`
leave out the ingestions they say were deleted.

A person's kept revision of a document lies in the derived shadow at the document's
address, live beside the shared one, and is no ingestion of the document for any other
reader. `passages_at`, `passages_of_revision` and `ingestions_at` find a document's newest
ingestion across the names they read before they apply the label condition, so a hidden
newer ingestion hides the document rather than give its place to an older one: they leave
out the chunks of the kept sets the request does not read first
(`label_scope.unkept_and`), so another person's kept revision decides nothing a reader is
answered. Every other hidden ingestion stays and still hides the document, and so does a
kept revision whose set the term does not name: one past a capped shadow's cut under the
Postgres memory authority, or, on a shadow loaded whole, one stored since the scope's copy
of the sets was loaded. `passages_of_revision` adds the term only to the pick of the
newest ingestion: the label condition over the chunks it serves leaves those sets out
already. The other statements read rows under the whole label condition, which leaves such
a revision out (`passages_named`, `retired_in_second`, `other_model_ingestions`,
`retained_from`, `holds_imported`, `document_ingestions`), or read beside them what holds
no label column: the retirements of the ingestions a caller was served (`retirements`) and
the restore records `knowledge.restore` files under the namespace (`restores_after`).

No statement here reads a chunk an erasure stamped (`doc_superseded_at`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import audit_label, label_scope, request_work
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.live_chunks import SUPERSESSIONS_TABLE, live_chunk_at_sql
from server.knowledge.store import lexical

# The namespace and the derived shadows its reader may read (`label_scope.read_names`).
_NAMES = "org = {org:String} AND namespace IN {nss:Array(String)}"
# Live at the stamp asked, under any embedding model and any of the names bound as `nss`:
# the chunks of the one document bound as `uri`, and those of the documents bound as `uris`.
_LIVE_AT_DOC = live_chunk_at_sql(namespaces="nss", source_uri="uri")
_LIVE_AT_DOCS = live_chunk_at_sql(namespaces="nss", source_uris="uris")
# Not of a document a restore's record says was deleted at the stamp asked, each bound in
# `gone` as (namespace, source_uri) by the name the record's label names (`_STORED_NAME`).
_NOT_GONE = "(namespace, source_uri) NOT IN {gone:Array(Tuple(String, String))}"
_REVISION = "JSONExtractUInt(chunk_metadata, 'revision')"
# The name a chunk is stored under and its label columns are read for the request's
# record of the rows it served (`read_receipts.note_served_rows`).
_PASSAGE = (
    "chunk_idx, content, chunk_metadata, doc_version, ingested_at, user_id, "
    "toString(hidden_reason) AS hidden_reason, hidden, toString(source_class) AS source_class, "
    "namespace, label_set_id, reach_removed"
)

# The name a restore record's document is stored under: the one its label names
# (`audit_label.subject_field`, which names a document in a shadow by the shadow), else the
# name the record is filed under.
_STORED_NAME = (
    f"if(JSONExtractString(subject, '{audit_label.FIELD}', 1, 'namespace') = '', namespace,"
    f" JSONExtractString(subject, '{audit_label.FIELD}', 1, 'namespace'))"
)
# The most restore records one read of the past takes; one more means cut.
RESTORES_BOUND = 10_000  # not a setting: a bound on one read's rows, flagged when reached
# The most ingestions under another embedding model one search judges; one more means cut.
UNREAD_BOUND = 256  # not a setting: a bound on one read's rows, flagged when reached
# The ingestions under another model judged in one step; a kept one ends the judging.
UNREAD_STEP = 32  # not a setting: bounds the fence reads of one step
# The most ingestions of one document a report lists.
REVISIONS_LISTED = 50  # not a setting: a bound on one report's rows, flagged when reached


async def restores_after(
    org: str, namespace: str, k: int, k_s: datetime, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The restores recorded at or after the second `k_s` of a document stored under the
    names a read at a past time takes chunks from, the namespace and the derived shadows
    the request may read (`label_scope.read_names`), one row a name, a document and a
    label its restore records carry (`audit_label.LABELS_SQL`). Every record is filed under
    the namespace, as every knowledge write's is, and names the name its document is
    stored under in its label (`audit_label.subject_field`): a document in a shadow by the
    shadow, one in the namespace by none or by the namespace. A row speaks for the
    ingestions stored under that name, its `namespace`, alone: `absent` when one of its
    records undid a delete made by `k_s` with a version written after the stamp `k`, so
    the document stored under that name was deleted at `k`; `in_second` when that delete
    was made in the second `k_s` itself, where the restore left no retirement row to
    count; `unrecorded` when one names no delete time and is no refusal, as a build that
    keeps none writes it. `in_second` is counted across the namespace, so it holds only
    for a record the request is served (`audit_label.served_labels`): a restore of a
    document stored with a label counts for a reader whose label scope admits it.
    `absent` and `unrecorded` hold whatever the label: each speaks for the ingestions
    stored under its name at its address, which a read leaves out or marks only when it
    would serve one. A name holds one document at an address, so the ingestions a shadow's
    record speaks for are its restored document's own, which carry the record's label.
    `records` is the number of rows read, of the names the request reads alone, the same
    on every row; above `RESTORES_BOUND` the read was cut. The table is ordered by (org,
    namespace, event_type, ts)."""
    names = label_scope.read_names(await label_scope.scope(org, [namespace]))
    rows = await (ch or _default_client()).query_all(
        """
        SELECT stored AS namespace, JSONExtractString(subject, 'source_uri') AS source_uri,
               labels,
               max(JSONHas(subject, 'deleted_at')
                   AND parseDateTimeBestEffortOrZero(JSONExtractString(subject, 'deleted_at'))
                       <= {k_s:DateTime}
                   AND JSONExtractUInt(subject, 'restored_version') > {k:UInt64}) AS absent,
               max(JSONHas(subject, 'deleted_at')
                   AND parseDateTimeBestEffortOrZero(JSONExtractString(subject, 'deleted_at'))
                       = {k_s:DateTime}
                   AND JSONExtractUInt(subject, 'restored_version') > {k:UInt64}) AS in_second,
               max(NOT JSONHas(subject, 'deleted_at')
                   AND NOT (JSONHas(subject, 'restored')
                            AND NOT JSONExtractBool(subject, 'restored'))) AS unrecorded,
               sum(count()) OVER () AS records
        FROM (
            SELECT """
        + _STORED_NAME
        + """ AS stored, subject, """
        + audit_label.LABELS_SQL
        + """ AS labels FROM loom.audit_log
            WHERE org = {org:String} AND namespace = {ns:String}
              AND event_type = 'knowledge.restore' AND ts >= {k_s:DateTime}
              AND stored IN {nss:Array(String)}
            ORDER BY ts
            LIMIT {cap:UInt32}
        )
        GROUP BY stored, source_uri, labels
        """,
        params={
            "org": org,
            "ns": namespace,
            "nss": names,
            "k": k,
            "k_s": k_s,
            "cap": RESTORES_BOUND + 1,
        },
    )
    shown = await audit_label.served_labels(
        org, (str(r["labels"]) for r in rows if int(r["in_second"]))
    )
    return [
        {**r, "in_second": int(int(r["in_second"]) > 0 and str(r["labels"]) in shown)} for r in rows
    ]


async def passages_at(
    org: str,
    namespace: str,
    model: str,
    source_uri: str,
    k: int,
    k_s: datetime,
    *,
    gone: Sequence[tuple[str, str]] = (),
    newest_only: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The document's chunks that were live at the stamp `k`, in document order. Each
    ingestion live then is read once: under `model` when it has chunks of it, else under
    the model whose name sorts last, so one written under another embedding model is not
    left out. Two ingestions live then are both returned: a read at a past time under
    the ClickHouse authority serves every ingestion live then. `newest_only` returns the
    newest alone, as the Postgres authority serves a document's current ingestion alone.
    `gone` lists as (namespace, source_uri) each document a restore's record says was
    deleted at `k` (`restores_after`): no ingestion stored under that name at that
    address is live then, though the restore removed the retirement rows that said so.

    The label condition is applied after the newest ingestion is found: a document whose
    newest ingestion live then the reader may not see has no row, and an older one is
    not served in its place. Another person's kept revision is no ingestion of the
    document: its chunks are left out before the newest is found
    (`label_scope.unkept_and`)."""
    newest = " AND doc_version = latest.1" if newest_only else ""
    scope = await label_scope.scope(org, [namespace])
    params: dict[str, Any] = {
        "org": org,
        "nss": label_scope.read_names(scope),
        "em": model,
        "uri": source_uri,
        "k": k,
        "k_s": k_s,
        "gone": list(gone),
    }
    unkept = label_scope.unkept_and(scope, namespace, params)
    # `latest`: the newest ingestion's stamp, and whether a row of it is left out.
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {_PASSAGE} FROM (
            SELECT {_PASSAGE},
                   embedding_model = argMax(
                       embedding_model, (embedding_model = {{em:String}}, embedding_model)
                   ) OVER (PARTITION BY doc_version) AS served,
                   {label_scope.namespaces_sql(scope, params)} AS admitted,
                   max((doc_version, NOT admitted)) OVER () AS latest
            FROM loom.chunks
            WHERE org = {{org:String}} AND {label_scope.key_sql(scope, params)}
              AND source_uri = {{uri:String}} AND {_LIVE_AT_DOC} AND {_NOT_GONE}{unkept}
        )
        WHERE served AND admitted AND NOT latest.2{newest}
        ORDER BY chunk_idx, doc_version
        """,
        params=params,
    )


async def passages_of_revision(
    org: str,
    namespace: str,
    model: str,
    source_uri: str,
    revision: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The chunks of the document's newest ingestion that records `revision`, retired or
    not, in document order: under `model` when that ingestion has chunks of it, else
    under the model it has. The label condition is applied to that ingestion's chunks:
    when the reader may not see it, nothing is returned, never an older ingestion. Another
    person's kept revision is no ingestion of the document, though it may record the same
    number, as a write numbers its revision from the head under the name it is stored in:
    its chunks are left out where the newest is found (`label_scope.unkept_and`), and the
    label condition over the chunks served leaves out every set the request does not
    read."""
    params: dict[str, Any] = {"org": org, "uri": source_uri, "rev": revision, "em": model}
    scope = await label_scope.scope(org, [namespace])
    of_revision = (
        f"org = {{org:String}} AND {label_scope.key_sql(scope, params)}"
        f" AND source_uri = {{uri:String}} AND doc_superseded_at IS NULL"
        f" AND {_REVISION} = {{rev:UInt64}}"
    )
    unkept = label_scope.unkept_and(scope, namespace, params)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {_PASSAGE} FROM loom.chunks
        WHERE {of_revision} AND {label_scope.namespaces_sql(scope, params)}
          AND (doc_version, toString(embedding_model)) IN (
              SELECT max(doc_version),
                     argMax(toString(embedding_model),
                            (doc_version, embedding_model = {{em:String}}))
              FROM loom.chunks WHERE {of_revision}{unkept}
              HAVING count() > 0
          )
        ORDER BY chunk_idx
        """,
        params=params,
    )


async def passages_named(
    org: str,
    namespace: str,
    passages: list[tuple[str, int, int]],
    wholes: list[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The chunks named by `passages`, each a (source_uri, doc_version, chunk_idx), one
    row a chunk under whichever embedding model holds it, with its text; and for each
    ingestion of `wholes`, a (source_uri, doc_version), its first chunk without text,
    which says the ingestion is stored, each with the name it is stored under, the
    namespace or its derived shadow. Retired ingestions are read; a chunk an erasure
    stamped is not. A hidden chunk's text is '': no agent read serves it. The inner flag
    has a name of its own: an outer alias of its name would stand for the aggregate
    inside the other aggregate."""
    if not passages and not wholes:
        return []
    params: dict[str, Any] = {
        "org": org,
        "passages": passages,
        "wholes": wholes,
        "uris": sorted({uri for uri, *_ in [*passages, *wholes]}),
    }
    names = await label_scope.where(params, org=org, targets=[namespace])
    return await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, doc_version, chunk_idx,
               argMax(if(asked AND hidden = 0, content, ''), embedding_model) AS content,
               max(asked) AS named, any(user_id) AS user_id, min(ingested_at) AS ingested_at,
               any(namespace) AS namespace
        FROM (
            SELECT source_uri, doc_version, chunk_idx, content, hidden, embedding_model,
                   user_id, ingested_at, namespace,
                   (source_uri, doc_version, chunk_idx)
                       IN {{passages:Array(Tuple(String, UInt64, UInt32))}} AS asked
            FROM loom.chunks
            WHERE org = {{org:String}} AND {names} AND doc_superseded_at IS NULL
              AND source_uri IN {{uris:Array(String)}}
              AND (asked OR (chunk_idx = 0
                             AND (source_uri, doc_version)
                                 IN {{wholes:Array(Tuple(String, UInt64))}}))
        )
        GROUP BY source_uri, doc_version, chunk_idx
        ORDER BY source_uri, doc_version, chunk_idx
        """,
        params=params,
    )


async def ingestions_at(
    org: str,
    namespace: str,
    model: str,
    source_uris: list[str],
    k: int,
    k_s: datetime,
    *,
    gone: Sequence[tuple[str, str]] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The ingestions of these documents that were live at the stamp `k`, under any
    embedding model: each one's stamp, the user it was written for, the oldest write
    time of its chunks, `newest`, the newest such stamp of its document, and
    `read_by_legs`, whether a chunk of it live then is embedded under `model`, the one a
    search's legs read (a move copies a document's live chunks under every model to one
    stamp). The flag applies no request filter: an ingestion with a chunk under `model`
    is read under `model` alone, as `passages_at` reads it. No ingestion of a document
    `gone` lists is live then, as for `passages_at`. The label condition is applied
    after each document's newest ingestion is found, as `passages_at` applies it: a
    document whose newest ingestion live then the reader may not see has no row, and
    another person's kept revision is left out before (`label_scope.unkept_and`)."""
    if not source_uris:
        return []
    scope = await label_scope.scope(org, [namespace])
    params: dict[str, Any] = {
        "org": org,
        "nss": label_scope.read_names(scope),
        "em": model,
        "uris": source_uris,
        "k": k,
        "k_s": k_s,
        "gone": list(gone),
    }
    unkept = label_scope.unkept_and(scope, namespace, params)
    # `latest`: the newest ingestion's stamp, and whether a row of it is left out.
    return await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, doc_version, user_id, ingested_at, latest.1 AS newest, read_by_legs
        FROM (
            SELECT source_uri, doc_version, any(user_id) AS user_id,
                   min(ingested_at) AS ingested_at,
                   countIf(embedding_model = {{em:String}} AND embedding_dim > 0) > 0
                       AS read_by_legs,
                   min({label_scope.namespaces_sql(scope, params)}) AS admitted,
                   max((doc_version, NOT admitted)) OVER (PARTITION BY source_uri) AS latest
            FROM loom.chunks
            WHERE org = {{org:String}} AND {label_scope.key_sql(scope, params)}
              AND source_uri IN {{uris:Array(String)}} AND {_LIVE_AT_DOCS} AND {_NOT_GONE}{unkept}
            GROUP BY source_uri, doc_version
        )
        WHERE admitted AND NOT latest.2
        """,
        params=params,
    )


async def retirements(
    org: str,
    namespace: str,
    source_uris: list[str],
    versions: list[int] | None = None,
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int], datetime]:
    """When each ingestion of these documents was retired, by (source_uri, doc_version):
    the earliest time under any model. The retirements are read under the names a read
    at a past time takes chunks from, the namespace and the derived shadows the request
    may read (`label_scope.read_names`); a stamp is drawn for each write, so one
    ingestion is stored under one name. The retirement table holds no label column, so
    an ingestion of those names is answered whatever its label: a caller looks up only
    the ingestions of rows the label condition admitted (`passages_as_served` keeps only
    those). With `versions`, of those stamps alone. An ingestion that is live has no
    entry."""
    if not source_uris:
        return {}
    names = label_scope.read_names(await label_scope.scope(org, [namespace]))
    narrowed = "" if versions is None else " AND doc_version IN {vs:Array(UInt64)}"
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, doc_version, min(superseded_at) AS retired_at"
        f" FROM {SUPERSESSIONS_TABLE} WHERE {_NAMES} AND source_uri IN {{uris:Array(String)}}"
        f"{narrowed} GROUP BY source_uri, doc_version",
        params={"org": org, "nss": names, "uris": source_uris, "vs": versions or []},
    )
    return {(str(r["source_uri"]), int(r["doc_version"])): r["retired_at"] for r in rows}


async def retired_in_second(
    org: str,
    namespace: str,
    k_s: datetime,
    *,
    source_uri: str = "",
    besides: list[str] | None = None,
    ch: _CHClient | None = None,
) -> int:
    """How many documents of the namespace (or whether `source_uri`) have an ingestion
    retired in the second `k_s` that the request is served: a retirement is recorded to
    the second, so one made later in that second than the time asked counts as made by
    it. The retirements are read under the names the request reads (the namespace and
    the shadows it may read), and one counts only when the first chunk of the ingestion
    it retired, which carries the document's label columns as every chunk of it does,
    passes the request's label condition, the one the document reads take
    (`passages_at`); one whose chunks are gone or stamped by an erasure has no label to
    judge and counts for none. The condition is in the statement, so the statement sent
    is the same whatever rows it finds. The chunks are read by the retired ingestions'
    range of the table's key, the first chunk of each. The documents in `besides` are
    left out: the caller counted them. With no `source_uri` the count scans the namespace
    by its names, so the read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`), as it does at one address."""
    one = " AND source_uri = {uri:String}" if source_uri else ""
    rest = " AND source_uri NOT IN {besides:Array(String)}" if besides else ""
    params: dict[str, Any] = {"org": org, "uri": source_uri, "besides": besides or [], "k_s": k_s}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    admitted = label_scope.namespaces_sql(label, params)
    names = label_scope.key_sql(label, params)
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT uniqExact(source_uri) AS n FROM loom.chunks
        WHERE org = {{org:String}} AND {admitted}{one}{rest}
          AND chunk_idx = 0 AND doc_superseded_at IS NULL
          AND (namespace, embedding_model, source_uri, doc_version) IN (
              SELECT namespace, embedding_model, source_uri, doc_version
              FROM {SUPERSESSIONS_TABLE}
              WHERE org = {{org:String}} AND {names}{one}{rest}
                AND superseded_at = {{k_s:DateTime}}
          )
        """,
        params=params,
    )
    return int(row["n"]) if row else 0


async def other_model_ingestions(
    where: list[str], params: dict[str, Any], *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, int]]:
    """The first `limit` ingestions, by address and stamp, with a chunk under the
    caller's scope (`where` with its `params`), each as (source_uri, doc_version). A
    search at a record time builds that scope for the chunks its legs do not read: those
    live then inside its filters under any embedding model but its own
    (`search._where`). That model is in the table's sort key after the namespace, so a
    namespace written under one model reads no chunk row and no retirement. No text is
    read unless a filter matches on it. An ingestion stored under the search's model too
    is returned: `ingestions_at` says of each whether the legs read it."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT source_uri, doc_version FROM loom.chunks"
        f" WHERE {' AND '.join(where)} ORDER BY source_uri, doc_version LIMIT {{limit:UInt32}}",
        # The statement names no vector: the query's is not sent with it.
        params={**{k: v for k, v in params.items() if k not in ("q", "top_k")}, "limit": limit},
        **lexical.text_index_settings(where),
    )
    return [(str(r["source_uri"]), int(r["doc_version"])) for r in rows]


async def retained_from(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """The stamp of the oldest stored ingestion the request's label condition admits, under
    the namespace and the derived shadows it may read, the chunks a read at a past time
    takes; 0 when the condition admits no stored chunk there, the namespace storing none
    or none the caller may read. Its chunks carry the label columns, so a chunk the
    condition leaves out is not counted, but its rows are read: the request's store
    figures are held back by the scope first (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org}
    await request_work.withhold_store_parts_under(org, await label_scope.scope(org, [namespace]))
    names = await label_scope.where(params, org=org, targets=[namespace])
    row = await (ch or _default_client()).query_one(
        f"SELECT min(doc_version) AS v, count() AS n FROM loom.chunks"
        f" WHERE org = {{org:String}} AND {names} AND doc_superseded_at IS NULL",
        params=params,
    )
    return int(row["v"]) if row and int(row["n"]) else 0


async def holds_imported(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace, or a derived shadow of it the request reads, holds a document
    row of class `imported` the label condition admits, the class whose replaced versions
    the retired-version purge deletes under every name; a row the request may not read
    adds no gap. No `FINAL`: a row of that class a later write replaced counts until a
    merge drops it, which only adds a gap. The read scans the namespace by its names, so
    it holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params)
    row = await (ch or _default_client()).query_one(
        "SELECT 1 AS held FROM loom.documents WHERE org = {org:String} AND "
        f"{names} AND source_class = 'imported' LIMIT 1",
        params=params,
    )
    return row is not None


async def document_ingestions(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Each address's ingestions, newest first, at most `REVISIONS_LISTED + 1` under each
    name that stores them (one more means cut), with that name (the target's derived
    shadow for a labelled document): the stamp, the revision its chunks record (0 for
    chunks written before they recorded one) and its chunk count under the model it was
    written with. An ingestion with a chunk an erasure stamped is left out."""
    if not source_uris:
        return []
    params: dict[str, Any] = {"org": org, "uris": source_uris, "cap": REVISIONS_LISTED + 1}
    names = await label_scope.where(params, org=org, targets=[namespace])
    return await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, doc_version, max(revision) AS revision,
               max(n) AS passages
        FROM (
            SELECT namespace, source_uri, doc_version, embedding_model,
                   max({_REVISION}) AS revision, count() AS n,
                   countIf(doc_superseded_at IS NOT NULL) AS erased
            FROM loom.chunks
            WHERE org = {{org:String}} AND {names} AND source_uri IN {{uris:Array(String)}}
            GROUP BY namespace, source_uri, doc_version, embedding_model
        )
        GROUP BY namespace, source_uri, doc_version
        HAVING sum(erased) = 0
        ORDER BY source_uri, doc_version DESC
        LIMIT {{cap:UInt32}} BY namespace, source_uri
        """,
        params=params,
    )
