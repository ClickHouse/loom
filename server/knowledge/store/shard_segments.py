"""A content namespace's document versions, read from its shard's segments under the
Postgres authority (docs/architecture/content-shards.md#segments).

`versions_at` reads the segments of each document version asked, beside the wrapped document
key and the hidden-text columns of the version's newest head row, in one keyed statement on
each shard that holds them (more when their keys pass what one statement's parameters
carry), on the shard's search service, and the source keys those heads name in one Postgres
statement; it unwraps each document key and opens the segments, and on request the head's
sealed metadata. A version the shard does not hold, whose newest head holds no key (an
erased one), whose source key was deleted and which neither a legal hold's kept source key
nor a document hold's `held_keys` row opens, or whose segments are not all there, even past
the ones a preview opens, is left out, and its caller answers it as missing. A wrapped key
or a sealed value that does not open is an internal error (`content_seal.SealBroken`).
`text_at` answers a version's text columns from it, as `document_text.text_at` answers
them, for the content tier's cutover to point that function's readers at. ClickHouse-only
and Loom Lite never call this module.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from server.core import ch, ch_params, content_directory, pg
from server.core.content_directory import Entry
from server.knowledge.domain import content_seal, hidden_text, segments
from server.knowledge.domain.content_seal import DocumentKey, SourceKey
from server.knowledge.domain.sealed_documents import PREVIEW_BYTES
from server.knowledge.domain.segments import Segment
from server.knowledge.store import shard_holds, source_keys
from server.knowledge.store.document_text import TEXT_COLUMNS
from server.knowledge.store.pg_documents import decode_row


def _segments_sql(sealed: bool) -> str:
    """The segments of the versions asked that start before character `before` (and chunk
    0), each with its version's newest head row's source, key number, wrapped key and
    hidden-text columns, with `sealed` that row's sealed metadata on chunk 0's row alone
    (else ''), and `held`, how many distinct chunks of its version the shard holds, counted
    from the key columns alone: a preview opens only its first segments, and still knows
    whether its version is whole. Both tables are read by their keys, which name the
    versions. A row stored twice, by a retried insert or a replay, holds the same bytes and
    is read once."""
    head_enc = "if(s.chunk = 0, h.head_enc, '')" if sealed else "''"
    newest_enc = "argMax(enc, head_version) AS head_enc," if sealed else ""
    return f"""
SELECT s.doc_key AS doc_key, s.content_version AS content_version, s.chunk AS chunk,
       s.chunk_count AS chunk_count, s.window_start AS window_start,
       s.window_end AS window_end, base64Encode(s.enc) AS enc, s.hidden AS hidden,
       s.hidden_reason AS hidden_reason, s.hidden_passage AS hidden_passage,
       h.source_id AS source_id, h.key_no AS key_no, hex(h.wrapped_key) AS wrapped_key,
       {head_enc} AS head_enc, h.hidden_checked AS hidden_checked,
       h.visible AS visible, h.reviewed AS reviewed, c.held AS held
FROM segments AS s
INNER JOIN (
    SELECT doc_key, content_version, argMax(source_id, head_version) AS source_id,
           argMax(key_no, head_version) AS key_no,
           argMax(wrapped_key, head_version) AS wrapped_key, {newest_enc}
           argMax(hidden_checked, head_version) AS hidden_checked,
           argMax(hidden_visible, head_version) AS visible,
           argMax(hidden_reviewed, head_version) AS reviewed
    FROM heads
    WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
      AND (doc_key, content_version) IN {{versions:Array(Tuple(FixedString(16), UInt64))}}
    GROUP BY doc_key, content_version
) AS h ON h.doc_key = s.doc_key AND h.content_version = s.content_version
INNER JOIN (
    SELECT doc_key, content_version, uniqExact(chunk) AS held
    FROM segments
    WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
      AND (doc_key, content_version) IN {{versions:Array(Tuple(FixedString(16), UInt64))}}
    GROUP BY doc_key, content_version
) AS c ON c.doc_key = s.doc_key AND c.content_version = s.content_version
WHERE s.org_id = {{org_id:UInt64}} AND s.ns_id = {{ns_id:UInt64}}
  AND (s.doc_key, s.content_version) IN {{versions:Array(Tuple(FixedString(16), UInt64))}}
  AND (s.chunk = 0 OR s.window_start < {{before:UInt32}})
LIMIT 1 BY s.doc_key, s.content_version, s.chunk
"""


_SEGMENTS = _segments_sql(sealed=False)
_SEALED_SEGMENTS = _segments_sql(sealed=True)
# Past every window's start, which is a UInt32: a read of the whole text takes every row.
_EVERY = 2**32 - 1

# A version's address on its shard: its document key and content version.
_Version = tuple[bytes, int]


async def _rows(
    shard: int, entry: Entry, versions: list[_Version], before: int, sealed: bool
) -> list[dict[str, Any]]:
    client = await content_directory.search_client(shard)
    sql = _SEALED_SEGMENTS if sealed else _SEGMENTS
    found: list[dict[str, Any]] = []
    with ch.namespaces_tag([entry.ns_id]):
        for part in ch_params.chunks(versions):
            params = {
                "org_id": entry.org_id,
                "ns_id": entry.ns_id,
                "versions": part,
                "before": before,
            }
            found += await client.query_all(sql, params)
    return found


@dataclass(frozen=True)
class Version:
    """A version as `versions_at` reads it: its segments, in chunk order, its document key,
    which opens its other sealed rows, and its newest head row's sealed metadata (only when
    asked, else empty), whether that row's hidden passages were checked and the passages it
    shows and the ones it reviewed, by id."""

    segments: list[Segment]
    key: DocumentKey
    sealed: Mapping[str, Any] = field(default_factory=dict)
    hidden_checked: bool = False
    visible: tuple[int, ...] = ()
    reviewed: tuple[int, ...] = ()


def _head_metadata(
    entry: Entry, rows: list[dict[str, Any]], key: DocumentKey, doc_key: bytes, version: int
) -> dict[str, Any]:
    """The sealed metadata the version's newest head row holds, opened under its document
    key, which chunk 0's row carries; empty when it holds none."""
    sealed = next((str(r["head_enc"]) for r in rows if int(r["chunk"]) == 0), "")
    if not sealed:
        return {}
    at = content_seal.place("heads", "enc", entry.org_id, entry.ns_id, doc_key, version)
    return dict(content_seal.unseal(sealed, key, at))


async def versions_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    chars: int | None = None,
    sealed: bool = False,
) -> dict[str, Version]:
    """Each source of `at` at exactly the content version `at` gives it, under `org`, the
    token's org; the owed flag beside it means nothing on a shard, where a batch's rows are
    in place once it is acknowledged. Each document is read on the shard its writer bucket
    names (`Entry.shard_of`). `chars`: only the segments from chunk 0 that hold the text's
    first `chars` characters (all of a shorter text, chunk 0 alone for 0), as a preview
    needs; None for every segment. `sealed`: open the head's sealed metadata too. A source
    left out answers as missing."""
    found = await versions_of(
        org, namespace, [(u, int(v)) for u, (v, _owed) in at.items()], chars=chars, sealed=sealed
    )
    return {uri: v for (uri, _version), v in found.items()}


async def versions_of(
    org: str,
    namespace: str,
    at: Collection[tuple[str, int]],
    *,
    chars: int | None = None,
    sealed: bool = False,
) -> dict[tuple[str, int], Version]:
    """`versions_at` of each (source, content version) of `at`, several versions of a
    source among them, by (source, content version)."""
    if not at:
        return {}
    entry = (await content_directory.resolve(org, [namespace])).placed.get(namespace)
    if entry is None:
        return {}
    uris = {content_seal.doc_address(u): u for u, _v in at}
    by_shard: dict[int, list[_Version]] = {}
    for uri, version in sorted(set(at)):
        doc_key = content_seal.doc_address(uri)
        by_shard.setdefault(entry.shard_of(doc_key), []).append((doc_key, version))
    before = _EVERY if chars is None else chars
    read = await asyncio.gather(*(_rows(s, entry, v, before, sealed) for s, v in by_shard.items()))
    by_version: dict[_Version, list[dict[str, Any]]] = {}
    for rows in read:
        for r in rows:
            by_version.setdefault((bytes(r["doc_key"]), int(r["content_version"])), []).append(r)
    heads = [rows[0] for rows in by_version.values()]
    refs = {(namespace, h["source_id"], int(h["key_no"])) for h in heads if h["wrapped_key"]}
    if not refs:
        return {}
    async with pg.connection() as conn:
        keys = await source_keys.read_keys(conn, org, refs)
    held = await _held(entry, by_version, keys)
    out: dict[tuple[str, int], Version] = {}
    for (doc_key, version), rows in by_version.items():
        head = rows[0]
        source_key = keys.get((namespace, head["source_id"], int(head["key_no"])))
        if not head["wrapped_key"]:
            continue
        if source_key is None:
            document_key = held.get((doc_key, version))
            if document_key is None:
                continue
        else:
            wrap_key, _ = content_seal.subkeys(source_key)
            document_key = content_seal.unwrap(wrap_key, bytes.fromhex(head["wrapped_key"]))
        opened = [{**r, "enc": base64.b64decode(r["enc"])} for r in rows]
        found = segments.opened(opened, document_key, entry.org_id, entry.ns_id, doc_key, version)
        # A version its write left short is missing, as one never written is: one such
        # version leaves the rest of the page readable.
        if not segments.whole(found, int(head["held"]), chars):
            continue
        out[(uris[doc_key], version)] = Version(
            found,
            document_key,
            _head_metadata(entry, rows, document_key, doc_key, version) if sealed else {},
            bool(head["hidden_checked"]),
            tuple(int(p) for p in head["visible"] or ()),
            tuple(int(p) for p in head["reviewed"] or ()),
        )
    return out


async def _held(
    entry: Entry,
    by_version: Mapping[_Version, list[dict[str, Any]]],
    keys: Mapping[source_keys.SourceKeyRef, SourceKey],
) -> dict[_Version, DocumentKey]:
    """The document keys `held_keys` rows keep for each version whose head holds a key that
    was not read: a version a document hold keeps once its source key is gone."""
    missing: dict[int, set[_Version]] = {}
    for version, rows in by_version.items():
        head = rows[0]
        if (
            head["wrapped_key"]
            and (entry.namespace, head["source_id"], int(head["key_no"])) not in keys
        ):
            missing.setdefault(entry.shard_of(version[0]), set()).add(version)
    found: dict[_Version, DocumentKey] = {}
    for shard_id, versions in missing.items():
        c = await content_directory.search_client(shard_id)
        found |= await shard_holds.held_document_keys(entry, c, versions)
    return found


# The columns only a version's whole set of segments answers: its text, and the hidden
# passages, each kept by the segment it starts in.
_WHOLE = frozenset({"content", "hidden_json", "hidden_visible", "hidden_reviewed"})
# The columns its head's sealed metadata holds.
_SEALED = frozenset({"description", "change_note"})


async def text_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    columns: tuple[str, ...] = TEXT_COLUMNS,
    metadata: bool = False,
) -> dict[str, dict[str, Any]]:
    """`document_text.text_at` for a content namespace: the `columns` (of `TEXT_COLUMNS`)
    of each source of `at` at exactly the version `at` gives it, the owed flag meaning
    nothing on a shard, read from its segments and its newest head row (`versions_at`).
    With `metadata`, beside them the fields of main's row that the head's sealed metadata
    holds (`content_cutover.sealed_fields`), as `pg_documents.decode_row` reads them.

    - `content` is its segments joined, `content_preview` the first `PREVIEW_BYTES` bytes of
      that; a read of the preview alone opens only the segments those bytes are in.
    - `description` and `change_note` are in the head's sealed metadata, '' when it holds
      none.
    - `hidden_json` lists the hidden passages its segments carry, as a write stores them
      (`hidden_text.spans_json`), and `hidden_visible` and `hidden_reviewed` name the head's
      passages by hash, as main's rows do: a passage the text does not hold is left out.
    - A source left out is missing.
    """
    unknown = set(columns) - set(TEXT_COLUMNS)
    if unknown:
        raise ValueError(f"not a text column: {sorted(unknown)}")
    asked = set(columns)
    chars = None if asked & _WHOLE else PREVIEW_BYTES if "content_preview" in asked else 0
    found = await versions_at(
        org, namespace, at, chars=chars, sealed=metadata or bool(asked & _SEALED)
    )
    out = {}
    for uri, version in found.items():
        row = _text_row(version, columns)
        if metadata:
            sealed = {k: v for k, v in version.sealed.items() if k not in TEXT_COLUMNS}
            row = {**decode_row(sealed), **row}
        out[uri] = row
    return out


def _text_row(version: Version, columns: tuple[str, ...]) -> dict[str, Any]:
    text = segments.join(version.segments)
    spans = [span for s in version.segments for span in s.spans]
    by_id = {segments.passage_id(s.passage_sha256): s.passage_sha256 for s in spans}
    row: dict[str, Any] = {}
    for c in columns:
        if c == "content":
            row[c] = text
        elif c == "content_preview":
            # As `sealed_documents.preview` cuts text kept in base64: a lone surrogate the
            # text may hold is encoded, not refused, and a character cut at the end reads as
            # U+FFFD.
            row[c] = text.encode("utf-8", "surrogatepass")[:PREVIEW_BYTES].decode(
                "utf-8", "replace"
            )
        elif c in _SEALED:
            row[c] = str(version.sealed.get(c) or "")
        elif c == "hidden_json":
            row[c] = hidden_text.spans_json(spans, checked=version.hidden_checked)
        else:
            ids = version.visible if c == "hidden_visible" else version.reviewed
            row[c] = [by_id[p] for p in ids if p in by_id]
    return row
