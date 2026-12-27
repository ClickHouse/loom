"""A content namespace's document text, read from its shard's segments under the Postgres
authority (docs/architecture/content-shards.md#segments): the read `document_text.text_at`
takes once a namespace's documents live on content shards.

`segments_at` reads every segment of each document version asked, beside the wrapped
document key of the version's newest head row, in one keyed statement on each shard that
holds them (more when their keys pass what one statement's parameters carry), and the source
keys those heads name in one Postgres statement; it unwraps each document key and opens the
segments. `text_at` joins them. A version the shard does not hold, whose newest head holds
no key (an erased one) or whose source key was deleted is left out, and its caller answers
it as missing. A wrapped key or a segment that does not open is an internal error
(`content_seal.SealBroken`). ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Any

from server.core import ch_params, content_directory, pg
from server.core.ch import ContentShardClient
from server.core.content_directory import Entry
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.sealed_documents import preview
from server.knowledge.domain.segments import Segment
from server.knowledge.store import source_keys

# The text a reader asks for: the document's text, and the list's preview of it.
TEXT_COLUMNS = ("content", "content_preview")

# Every segment of the versions asked, each with its version's newest head row's source, key
# number and wrapped key. Both tables are read by their keys, which name the versions.
_SEGMENTS = """
SELECT s.doc_key AS doc_key, s.content_version AS content_version, s.chunk AS chunk,
       s.window_start AS window_start, s.window_end AS window_end,
       base64Encode(s.enc) AS enc, s.hidden AS hidden, s.hidden_reason AS hidden_reason,
       s.hidden_passage AS hidden_passage,
       h.source_id AS source_id, h.key_no AS key_no, hex(h.wrapped_key) AS wrapped_key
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
WHERE s.org_id = {org_id:UInt64} AND s.ns_id = {ns_id:UInt64}
  AND (s.content_version, s.org_id, s.ns_id, s.doc_key)
      IN {keys:Array(Tuple(UInt64, UInt64, UInt64, FixedString(16)))}
"""

# A version's address on its shard: its document key and content version.
_Version = tuple[bytes, int]


def _shard_of(entry: Entry, doc_key: bytes) -> int:
    # A writer bucket is a range of the 64-bit key `content_directory.bucket_of` takes: the
    # document key's first 8 bytes, big-endian.
    return entry.shard_of(int.from_bytes(doc_key[:8], "big"))


async def _rows(
    client: ContentShardClient, entry: Entry, versions: list[_Version]
) -> list[dict[str, Any]]:
    def key(v: _Version) -> tuple[int, int, int, bytes]:
        return v[1], entry.org_id, entry.ns_id, v[0]

    def widths(v: _Version) -> tuple[int, int]:
        return ch_params.rendered_width(v), ch_params.rendered_width(key(v))

    found: list[dict[str, Any]] = []
    for part in ch_params.chunks_multi(versions, widths=widths):
        params = {
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "versions": part,
            "keys": [key(v) for v in part],
        }
        found += await client.query_all(_SEGMENTS, params)
    return found


async def segments_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    ch: ContentShardClient | None = None,
) -> dict[str, list[Segment]]:
    """The segments, in chunk order, of each source of `at` at exactly the content version
    `at` gives it, under `org`, the token's org; the owed flag beside it means nothing on a
    shard, where a batch's rows are in place once it is acknowledged. `ch`: the client of
    the namespace's one shard, for a caller that holds it; None reads each document on the
    shard its writer bucket names (`content_directory.resolve`). A source left out answers
    as missing."""
    if not at:
        return {}
    entry = (await content_directory.resolve(org, [namespace])).placed.get(namespace)
    if entry is None:
        return {}
    uris = {content_seal.doc_address(u): u for u in at}
    versions = [(d, int(at[u][0])) for d, u in sorted(uris.items())]
    if ch is not None:
        found = await _rows(ch, entry, versions)
    else:
        by_shard: dict[int, list[_Version]] = {}
        for v in versions:
            by_shard.setdefault(_shard_of(entry, v[0]), []).append(v)
        found = []
        for shard, held in by_shard.items():
            found += await _rows(await content_directory.client(shard), entry, held)
    by_version: dict[_Version, list[dict[str, Any]]] = {}
    for r in found:
        by_version.setdefault((bytes(r["doc_key"]), int(r["content_version"])), []).append(r)
    refs = {(namespace, r["source_id"], int(r["key_no"])) for r in found if r["wrapped_key"]}
    if not refs:
        return {}
    async with pg.connection() as conn:
        keys = await source_keys.read_keys(conn, org, refs)
    out: dict[str, list[Segment]] = {}
    for (doc_key, version), rows in by_version.items():
        head = rows[0]
        source_key = keys.get((namespace, head["source_id"], int(head["key_no"])))
        if not head["wrapped_key"] or source_key is None:
            continue
        wrap_key, _ = content_seal.subkeys(source_key)
        document_key = content_seal.unwrap(wrap_key, bytes.fromhex(head["wrapped_key"]))
        sealed = [{**r, "enc": base64.b64decode(r["enc"])} for r in rows]
        out[uris[doc_key]] = segments.opened(
            sealed, document_key, entry.org_id, entry.ns_id, doc_key, version
        )
    return out


async def text_at(
    org: str,
    namespace: str,
    at: Mapping[str, tuple[int, bool]],
    *,
    columns: tuple[str, ...] = TEXT_COLUMNS,
    ch: ContentShardClient | None = None,
) -> dict[str, dict[str, Any]]:
    """The `columns` (of `TEXT_COLUMNS`) of each source of `at` at exactly the content
    version `at` gives it, as `document_text.text_at` answers them: the text its segments
    join to (`segments_at`), and its preview. A source left out answers as missing."""
    unknown = set(columns) - set(TEXT_COLUMNS)
    if unknown:
        raise ValueError(f"not a text column of a content shard: {sorted(unknown)}")
    out: dict[str, dict[str, Any]] = {}
    for uri, found in (await segments_at(org, namespace, at, ch=ch)).items():
        text = segments.join(found)
        row = {"content": text, "content_preview": preview(text)}
        out[uri] = {c: row[c] for c in columns}
    return out
