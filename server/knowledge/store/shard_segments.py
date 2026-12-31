"""A content namespace's document text, read from its shard's segments under the Postgres
authority (docs/architecture/content-shards.md#segments).

`segments_at` reads the segments of each document version asked, beside the wrapped document
key of the version's newest head row, in one keyed statement on each shard that holds them
(more when their keys pass what one statement's parameters carry), on the shard's search
service, and the source keys those heads name in one Postgres statement; it unwraps each
document key and opens the segments. `text_at` joins them. A version the shard does not
hold, whose newest head holds no key (an erased one), whose source key was deleted and which
neither a legal hold's kept source key nor a document hold's `held_keys` row opens, or whose
segments are not all there, even past the ones a preview opens, is left out, and its caller
answers it as missing. A wrapped key or a segment that does not open is an internal error
(`content_seal.SealBroken`). ClickHouse-only and Loom Lite never call this module.

`text_at` answers the text and its preview only. It takes the arguments of
`document_text.text_at`, but not every column that function answers: pointing a content
namespace's reads at it also needs the description, the hidden-text columns and the change
note from where a content shard keeps them.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from typing import Any

from server.core import ch, ch_params, content_directory, pg
from server.core.content_directory import Entry
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.content_seal import DocumentKey, SourceKey
from server.knowledge.domain.sealed_documents import PREVIEW_BYTES
from server.knowledge.domain.segments import Segment
from server.knowledge.store import shard_holds, source_keys

# The text a reader asks for: the document's text, and the list's preview of it.
TEXT_COLUMNS = ("content", "content_preview")

# The segments of the versions asked that start before character `before` (and chunk 0),
# each with its version's newest head row's source, key number and wrapped key, and `held`,
# how many distinct chunks of its version the shard holds, counted from the key columns
# alone: a preview opens only its first segments, and still knows whether its version is
# whole. Both tables are read by their keys, which name the versions. A row stored twice,
# by a retried insert or a replay, holds the same bytes and is read once.
_SEGMENTS = """
SELECT s.doc_key AS doc_key, s.content_version AS content_version, s.chunk AS chunk,
       s.chunk_count AS chunk_count, s.window_start AS window_start,
       s.window_end AS window_end, base64Encode(s.enc) AS enc, s.hidden AS hidden,
       s.hidden_reason AS hidden_reason, s.hidden_passage AS hidden_passage,
       h.source_id AS source_id, h.key_no AS key_no, hex(h.wrapped_key) AS wrapped_key,
       c.held AS held
FROM segments AS s
INNER JOIN (
    SELECT doc_key, content_version, argMax(source_id, head_version) AS source_id,
           argMax(key_no, head_version) AS key_no,
           argMax(wrapped_key, head_version) AS wrapped_key
    FROM heads
    WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
      AND (doc_key, content_version) IN {versions:Array(Tuple(FixedString(16), UInt64))}
    GROUP BY doc_key, content_version
) AS h ON h.doc_key = s.doc_key AND h.content_version = s.content_version
INNER JOIN (
    SELECT doc_key, content_version, uniqExact(chunk) AS held
    FROM segments
    WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
      AND (doc_key, content_version) IN {versions:Array(Tuple(FixedString(16), UInt64))}
    GROUP BY doc_key, content_version
) AS c ON c.doc_key = s.doc_key AND c.content_version = s.content_version
WHERE s.org_id = {org_id:UInt64} AND s.ns_id = {ns_id:UInt64}
  AND (s.doc_key, s.content_version) IN {versions:Array(Tuple(FixedString(16), UInt64))}
  AND (s.chunk = 0 OR s.window_start < {before:UInt32})
LIMIT 1 BY s.doc_key, s.content_version, s.chunk
"""
# Past every window's start, which is a UInt32: a read of the whole text takes every row.
_EVERY = 2**32 - 1

# A version's address on its shard: its document key and content version.
_Version = tuple[bytes, int]


async def _rows(
    shard: int, entry: Entry, versions: list[_Version], before: int
) -> list[dict[str, Any]]:
    client = await content_directory.search_client(shard)
    found: list[dict[str, Any]] = []
    with ch.namespaces_tag([entry.ns_id]):
        for part in ch_params.chunks(versions):
            params = {
                "org_id": entry.org_id,
                "ns_id": entry.ns_id,
                "versions": part,
                "before": before,
            }
            found += await client.query_all(_SEGMENTS, params)
    return found


async def segments_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    chars: int | None = None,
) -> dict[str, list[Segment]]:
    """The segments, in chunk order, of each source of `at` at exactly the content version
    `at` gives it, under `org`, the token's org; the owed flag beside it means nothing on a
    shard, where a batch's rows are in place once it is acknowledged. Each document is read
    on the shard its writer bucket names (`Entry.shard_of`). `chars`: only the segments
    from chunk 0 that hold the text's first `chars` characters (all of a shorter text), as
    a preview needs; None for every segment. A source left out answers as missing."""
    if not at:
        return {}
    entry = (await content_directory.resolve(org, [namespace])).placed.get(namespace)
    if entry is None:
        return {}
    uris = {content_seal.doc_address(u): u for u in at}
    by_shard: dict[int, list[_Version]] = {}
    for doc_key, uri in sorted(uris.items()):
        by_shard.setdefault(entry.shard_of(doc_key), []).append((doc_key, int(at[uri][0])))
    before = _EVERY if chars is None else chars
    read = await asyncio.gather(*(_rows(s, entry, v, before) for s, v in by_shard.items()))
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
    out: dict[str, list[Segment]] = {}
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
        sealed = [{**r, "enc": base64.b64decode(r["enc"])} for r in rows]
        found = segments.opened(sealed, document_key, entry.org_id, entry.ns_id, doc_key, version)
        # A version its write left short is missing, as one never written is: one such
        # version leaves the rest of the page readable.
        if segments.whole(found, int(head["held"]), chars):
            out[uris[doc_key]] = found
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


def _preview(text: str) -> str:
    # As `sealed_documents.preview` cuts text kept in base64: a lone surrogate the text may
    # hold is encoded, not refused, and a character cut at the end reads as U+FFFD.
    return text.encode("utf-8", "surrogatepass")[:PREVIEW_BYTES].decode("utf-8", "replace")


async def text_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    columns: tuple[str, ...] = TEXT_COLUMNS,
) -> dict[str, dict[str, Any]]:
    """The `columns` (of `TEXT_COLUMNS`) of each source of `at` at exactly the content
    version `at` gives it: the text its segments join to (`segments_at`), and its first
    `PREVIEW_BYTES` bytes. A read of the preview alone opens only the segments those bytes
    are in: a character takes at least one byte. A source left out answers as missing."""
    unknown = set(columns) - set(TEXT_COLUMNS)
    if unknown:
        raise ValueError(f"not a text column of a content shard: {sorted(unknown)}")
    chars = None if "content" in columns else PREVIEW_BYTES
    out: dict[str, dict[str, Any]] = {}
    for uri, found in (await segments_at(org, namespace, at, chars=chars)).items():
        text = segments.join(found)
        row: dict[str, Any] = {}
        if "content" in columns:
            row["content"] = text
        if "content_preview" in columns:
            row["content_preview"] = _preview(text)
        out[uri] = row
    return out
