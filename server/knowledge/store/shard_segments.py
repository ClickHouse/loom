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
`document_text.shard_text_at` answers a version's text columns from it. ClickHouse-only and
Loom Lite never call this module.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from server.core import ch, ch_params, content_directory, pg
from server.core.content_directory import Entry
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.content_seal import DocumentKey, SourceKey
from server.knowledge.domain.segments import Segment
from server.knowledge.store import shard_holds, source_keys

# The segments of the versions asked that start before character `before` (and chunk 0),
# each with its version's newest head row's source, key number, wrapped key and hidden-text
# columns, that row's sealed metadata on chunk 0's row alone, and `held`, how many distinct
# chunks of its version the shard holds, counted from the key columns alone: a preview
# opens only its first segments, and still knows whether its version is whole. Both tables
# are read by their keys, which name the versions. A row stored twice, by a retried insert
# or a replay, holds the same bytes and is read once.
_SEGMENTS = """
SELECT s.doc_key AS doc_key, s.content_version AS content_version, s.chunk AS chunk,
       s.chunk_count AS chunk_count, s.window_start AS window_start,
       s.window_end AS window_end, base64Encode(s.enc) AS enc, s.hidden AS hidden,
       s.hidden_reason AS hidden_reason, s.hidden_passage AS hidden_passage,
       h.source_id AS source_id, h.key_no AS key_no, hex(h.wrapped_key) AS wrapped_key,
       if(s.chunk = 0, h.head_enc, '') AS head_enc, h.hidden_checked AS hidden_checked,
       h.visible AS visible, h.reviewed AS reviewed, c.held AS held
FROM segments AS s
INNER JOIN (
    SELECT doc_key, content_version, argMax(source_id, head_version) AS source_id,
           argMax(key_no, head_version) AS key_no,
           argMax(wrapped_key, head_version) AS wrapped_key,
           argMax(enc, head_version) AS head_enc,
           argMax(hidden_checked, head_version) AS hidden_checked,
           argMax(hidden_visible, head_version) AS visible,
           argMax(hidden_reviewed, head_version) AS reviewed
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


@dataclass(frozen=True)
class Version:
    """A version as `versions_at` reads it: its segments, in chunk order, and its newest
    head row's sealed metadata (only when asked, else empty), whether that row's hidden
    passages were checked and the passages it shows and the ones it reviewed, by id."""

    segments: list[Segment]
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
    out: dict[str, Version] = {}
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
        out[uris[doc_key]] = Version(
            found,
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
