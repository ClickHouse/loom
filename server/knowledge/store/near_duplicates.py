"""The statements of the near-duplicate rule of the document check, over `loom.chunks`.

Every read is of one namespace and one embedding model, the prefix of the table's sort
key, under the namespace condition of the label scope, and of live chunks only
(`live_chunk_sql`); a placeholder chunk (`embedding_dim = 0`) and a chunk of a passage the
original hid (`hidden = 1`) are never compared. The vectors are read as fixed-width
RowBinary rows (`server.knowledge.domain.near_duplicates.decode_rows`), never decoded into
Python lists: pages of chunks as BFloat16 for the projection, and the full vectors of the
candidate sections alone, summed as Float32, for the verification. With `copy` the
vectors come from the namespace's coded copy, joined to the chunks the comparison selects
by key, and those of a readable shadow, whose copy may lack rows until its fill, from its
chunks beside; the caller asks for it for every namespace but a derived shadow. Every
list a statement binds is cut to what one form field carries (`server.core.ch_params`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from server.core import ch_params, label_scope
from server.core.repo_base import _default_client
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.near_duplicates import VectorPage
from server.knowledge.domain.vector_copy import TABLE as COPY_TABLE
from server.knowledge.store import document_parses
from server.knowledge.store.lexical import IN_SHADOWS, KEY

# not a setting: the documents one count reads; past it a report is partial
COUNTS_MAX = 200_000

_LIVE = f"{live_chunk_sql(namespace='ns', model='model')} AND hidden = 0"
_SECTION_IDX = "toUInt32(JSONExtractUInt(chunk_metadata, 'section_idx'))"
_PATH_RAW = "JSONExtractRaw(chunk_metadata, 'section_path')"
_START = "JSONExtractUInt(chunk_metadata, 'char_start')"
# The chunks of a page of `section_vectors_page`, and the documents `section_vectors` reads.
_PAGE_AT = """source_uri >= {first:String} AND source_uri <= {last:String}
  AND (source_uri, doc_version) IN {versions:Array(Tuple(String, UInt64))}
  AND chunk_idx >= {from_idx:UInt32} AND chunk_idx < {to_idx:UInt32}"""
_SECTIONS_AT = """source_uri IN {uris:Array(String)}
  AND (source_uri, doc_version) IN {versions:Array(Tuple(String, UInt64))}"""


def _copied(at: str) -> str:
    """The copy rows of the compared namespace's chunks at the addresses `at` names, one row
    of a key: the copy holds a row for every version no erasure stamped whose write carried
    a vector the copy can hold, though the chunk row may store it empty, so the chunks' side
    of the join decides which are compared. Every copy row holds the model's width."""
    return f"""
    SELECT {KEY}, embedding FROM {COPY_TABLE}
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND embedding_model = {{model:String}}
      AND {at}
    LIMIT 1 BY {KEY}"""


async def _compared(params: dict[str, Any], org: str, namespace: str) -> str:
    """The chunks a comparison reads of the namespace under the model bound as `model`:
    those the request reads (`label_scope.where`), live and not hidden."""
    names = await label_scope.where(params, org=org, targets=[namespace])
    return f"org = {{org:String}} AND {names} AND embedding_model = {{model:String}} AND {_LIVE}"


async def _beside_copy(params: dict[str, Any], org: str, namespace: str, compared: str) -> str:
    """The compared chunks whose vectors a read of the namespace's copy reads from the
    chunks: those of its readable shadow, whose copy may lack rows until its fill, bound
    in `params` as `shadows`; '' when the request reads none."""
    shadows = label_scope.reads_shadows(await label_scope.scope(org, [namespace]), [namespace])
    if not shadows:
        return ""
    params["shadows"] = shadows
    return f"{compared} AND {IN_SHADOWS}"


def _page_keys(where: str) -> str:
    """The key and section, and no vector, of each chunk row of a page of
    `section_vectors_page` that `where` selects and that carries a vector: the page takes
    the vector from its copy row."""
    return f"""
                SELECT {KEY}, {_SECTION_IDX} AS section_idx FROM loom.chunks
                WHERE {where} AND {_PAGE_AT} AND embedding_dim = {{dim:UInt16}}"""


def _section_keys(where: str) -> str:
    """The key, section and section path, and no vector, of each chunk row of the
    sections `section_vectors` reads that `where` selects and that carries a vector: the
    sum takes the vector from its copy row."""
    return f"""
                SELECT {KEY}, JSONExtractUInt(chunk_metadata, 'section_idx') AS section_idx,
                       {_PATH_RAW} AS path_raw
                FROM loom.chunks
                WHERE {where} AND {_SECTIONS_AT} AND embedding_dim = {{dim:UInt16}}
                  AND (source_uri, section_idx, path_raw)
                      IN {{sections:Array(Tuple(String, UInt64, String))}}"""


def _page_chunks(where: str) -> str:
    """The chunk rows of a page of `section_vectors_page` that `where` selects, each with
    its vector from the chunk row."""
    return f"""
        SELECT source_uri, chunk_idx, {_SECTION_IDX} AS section_idx,
               CAST(embedding AS Array(BFloat16)) AS v
        FROM loom.chunks
        WHERE {where} AND {_PAGE_AT}
          AND embedding_dim = {{dim:UInt16}} AND length(embedding) = {{dim:UInt16}}"""


def _section_chunks(where: str) -> str:
    """The chunk rows of the sections `section_vectors` reads that `where` selects, each
    with its vector from the chunk row."""
    return f"""
        SELECT source_uri, JSONExtractUInt(chunk_metadata, 'section_idx') AS section_idx,
               {_PATH_RAW} AS path_raw, CAST(embedding AS Array(Float32)) AS v
        FROM loom.chunks
        WHERE {where}
          AND embedding_dim = {{dim:UInt16}} AND length(embedding) = {{dim:UInt16}}
          AND {_SECTIONS_AT}"""


def _checked_out(names: str, keys: str) -> str:
    """The (namespace, source_uri) of the documents a person or an agent kept out of the
    content checks: by its own switch, among the documents the label condition `names`
    (`namespaces_sql`) keeps, or by `loom-check: false` frontmatter, in a record current for
    one of them (`document_parses.current_of_live`) among the records of the namespaces
    `keys` (`key_sql` under the alias `p`) names. Matched by namespace and address, as a
    target and its shadow can each hold a document at one address, so neither a document
    the reader does not read nor a version hidden from it keeps another one out."""
    return f"""
    SELECT namespace, source_uri FROM loom.documents FINAL
    WHERE org = {{org:String}} AND {names} AND check_off = 1
    UNION ALL
    SELECT p.namespace, p.source_uri FROM loom.document_parses AS p FINAL
    WHERE p.org = {{org:String}} AND {keys} AND p.tombstoned_at IS NULL AND p.fm_check = 0
      AND {document_parses.current_of_live("", names)}"""


class SectionCount(TypedDict):
    """A document's live chunks under the model: its newest live version, its sections,
    one past its highest chunk_idx (of every live version) and the vectors' width."""

    source_uri: str
    doc_version: int
    sections: int
    idx_end: int  # what `nd.vector_pages` cuts by: hidden chunks leave gaps below it
    dim: int


async def section_counts(
    org: str, namespace: str, *, model: str, ch: Any = None
) -> list[SectionCount]:
    """Each live document of the namespace with chunks embedded by `model`, in source_uri
    order, at most COUNTS_MAX, documents kept out of the content checks left out. Reads
    no text and no vector."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "n": COUNTS_MAX}
    scope = await label_scope.scope(org, [namespace])
    names = label_scope.namespaces_sql(scope, params)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, max(doc_version) AS newest_version,
               uniqExact({_SECTION_IDX}, {_PATH_RAW}) AS sections,
               max(chunk_idx) + 1 AS idx_end, max(embedding_dim) AS dim
        FROM loom.chunks
        WHERE org = {{org:String}} AND {names} AND embedding_model = {{model:String}}
          AND {_LIVE} AND embedding_dim > 0
          AND (namespace, source_uri)
              NOT IN ({_checked_out(names, label_scope.key_sql(scope, params, alias="p"))})
        GROUP BY source_uri
        ORDER BY source_uri
        LIMIT {{n:UInt32}}
        """,
        params,
    )
    return [
        SectionCount(
            source_uri=str(r["source_uri"]),
            doc_version=int(r["newest_version"]),
            sections=int(r["sections"]),
            idx_end=int(r["idx_end"]),
            dim=int(r["dim"]),
        )
        for r in rows
    ]


class SectionSpan(TypedDict):
    """One section of a compared document, as its chunks hold it: its index and heading
    path in the chunks' metadata, where it starts and how many characters its chunks
    cover."""

    source_uri: str
    section_idx: int
    path_raw: str  # the chunks' `section_path` as JSON text; '' for none
    char_start: int
    chars: int


async def section_spans(
    org: str,
    namespace: str,
    *,
    model: str,
    versions: Sequence[tuple[str, int]],
    min_chars: int,
    limit: int,
    ch: Any = None,
) -> list[SectionSpan]:
    """The sections whose compared chunks cover at least `min_chars` characters, of the
    documents `versions` names, each (source_uri, doc_version) in source_uri order: at most
    `limit`, in (source_uri, section_idx, path) order. Overlapping windows count once, and
    a hidden passage between two chunks not at all. Reads no vector; one statement for the
    versions one parameter carries."""
    client = ch or _default_client()
    scoped: dict[str, Any] = {"org": org, "ns": namespace, "model": model}
    compared = await _compared(scoped, org, namespace)
    rows: list[dict[str, Any]] = []
    for part in ch_params.chunks([(u, int(v)) for u, v in versions]):
        if len(rows) >= limit:
            break
        rows += await client.query_all(
            f"""
            SELECT source_uri, {_SECTION_IDX} AS section_idx, {_PATH_RAW} AS path_raw,
                   min({_START}) AS char_start,
                   intervalLengthSum({_START}, {_START} + lengthUTF8(content)) AS chars
            FROM loom.chunks
            WHERE {compared} AND embedding_dim > 0
              AND source_uri >= {{first:String}} AND source_uri <= {{last:String}}
              AND (source_uri, doc_version) IN {{versions:Array(Tuple(String, UInt64))}}
            GROUP BY source_uri, section_idx, path_raw
            HAVING chars >= {{min_chars:UInt32}}
            ORDER BY source_uri, section_idx, path_raw
            LIMIT {{n:UInt32}}
            """,
            {
                **scoped,
                "first": part[0][0],
                "last": part[-1][0],
                "versions": part,
                "min_chars": int(min_chars),
                "n": limit - len(rows),
            },
        )
    return [
        SectionSpan(
            source_uri=str(r["source_uri"]),
            section_idx=int(r["section_idx"]),
            path_raw=str(r["path_raw"]),
            char_start=int(r["char_start"]),
            chars=int(r["chars"]),
        )
        for r in rows
    ]


def page_widths(uri: str, version: int) -> tuple[int, int]:
    """The bytes one document adds to `section_vectors_page`'s `uris` and `versions`
    parameters (`nd.vector_pages` cuts a page before either passes a form field)."""
    return ch_params.rendered_width(uri), ch_params.rendered_width((uri, version))


async def section_vectors_page(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    page: VectorPage,
    copy: bool = False,
    ch: Any = None,
) -> bytes:
    """The chunk vectors of one page as RowBinary rows (page-local document ordinal
    UInt16, section_idx UInt32, the vector as Array(BFloat16) of `dim`), in (source_uri,
    chunk_idx) order, from the copy with `copy` (a readable shadow's from its chunks
    beside). BFloat16 is the type of both columns: a cast to Float32 would double the
    bytes and take most of the statement's time."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model}
    compared = await _compared(params, org, namespace)
    if copy:
        rows = f"""
            SELECT source_uri, chunk_idx, section_idx, cp.embedding AS v
            FROM ({_page_keys(compared)}
            ) AS c
            INNER JOIN ({_copied(_PAGE_AT)}) AS cp USING ({KEY})"""
        if beside := await _beside_copy(params, org, namespace, compared):
            rows += f"\n        UNION ALL{_page_chunks(beside)}"
    else:
        rows = _page_chunks(compared)
    sql = f"""
        SELECT toUInt16(indexOf({{uris:Array(String)}}, source_uri) - 1) AS doc_ord,
               section_idx, v
        FROM ({rows})
        ORDER BY source_uri, chunk_idx
        LIMIT {{n:UInt32}}
        FORMAT RowBinary
        """
    return bytes(
        await ch.raw_bytes(
            sql,
            {
                **params,
                "uris": list(page.uris),
                "first": page.uris[0],
                "last": page.uris[-1],
                "versions": list(zip(page.uris, page.versions, strict=True)),
                "from_idx": page.from_idx,
                "to_idx": page.to_idx,
                "dim": int(dim),
                "n": int(page.rows),
            },
        )
    )


async def section_vectors(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    sections: Sequence[tuple[str, int, str]],
    versions: Mapping[str, int],
    copy: bool = False,
    ch: Any = None,
) -> bytes:
    """The full vector (the sum of its live chunks' vectors) of each of `sections`, each a
    (source_uri, section_idx, path_raw) of a document whose compared version `versions`
    gives, as RowBinary rows: the section's ordinal in `sections` (UInt16) and the vector
    as Array(Float32) of `dim`, in ordinal order, from the copy with `copy` (a readable
    shadow's from its chunks beside). A section with no live chunk has no row. One
    statement for the sections one parameter carries."""
    ch = ch or _default_client()
    scoped: dict[str, Any] = {"org": org, "ns": namespace, "model": model}
    compared = await _compared(scoped, org, namespace)
    if copy:
        # The copy rows of the documents stream through the join, whose table holds the
        # keys of the candidate sections' chunks alone, never a vector.
        chunk_vectors = f"""
            SELECT source_uri, section_idx, path_raw, CAST(cp.embedding AS Array(Float32)) AS v
            FROM ({_copied(_SECTIONS_AT)}) AS cp
            INNER JOIN ({_section_keys(compared)}
            ) AS c USING ({KEY})"""
        if beside := await _beside_copy(scoped, org, namespace, compared):
            chunk_vectors += f"\n        UNION ALL{_section_chunks(beside)}"
    else:
        chunk_vectors = _section_chunks(compared)
    out: list[bytes] = []
    offset = 0
    for part in ch_params.chunks_multi(
        [(u, int(i), p) for u, i, p in sections],
        widths=lambda s: (
            ch_params.rendered_width(s),
            ch_params.rendered_width(s[0]),
            ch_params.rendered_width((s[0], versions[s[0]])),
        ),
    ):
        uris = sorted({s[0] for s in part})
        out.append(
            await ch.raw_bytes(
                f"""
                SELECT toUInt16(indexOf({{sections:Array(Tuple(String, UInt64, String))}},
                                        (source_uri, section_idx, path_raw))
                                - 1 + {{offset:UInt32}}) AS sec_ord,
                       CAST(sumForEach(v) AS Array(Float32)) AS vector
                FROM ({chunk_vectors})
                WHERE (source_uri, section_idx, path_raw)
                      IN {{sections:Array(Tuple(String, UInt64, String))}}
                GROUP BY source_uri, section_idx, path_raw
                ORDER BY sec_ord
                LIMIT {{n:UInt32}}
                FORMAT RowBinary
                """,
                {
                    **scoped,
                    "dim": int(dim),
                    "uris": uris,
                    "versions": [(u, int(versions[u])) for u in uris],
                    "sections": part,
                    "offset": offset,
                    "n": len(part),
                },
            )
        )
        offset += len(part)
    return b"".join(out)


async def other_model_documents(org: str, namespace: str, *, model: str, ch: Any = None) -> int:
    """How many of the namespace's documents have live chunks under another model, hidden
    passages' chunks left out as the comparison leaves them."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model}
    names = await label_scope.where(params, org=org, targets=[namespace])
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT uniqExact(source_uri) AS documents FROM loom.chunks
        WHERE org = {{org:String}} AND {names}
          AND embedding_model != {{model:String}} AND {live_chunk_sql(namespace="ns")}
          AND hidden = 0
        LIMIT 1
        """,
        params,
    )
    return int(row["documents"]) if row else 0
