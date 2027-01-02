"""The shard statements of a speaker erasure on content namespaces
(docs/architecture/content-shards.md#erasure): the documents whose turn maps carry one of a
person's keyed speaker keys, the turn map of each version asked, when a deleted version was
deleted, and the documents whose `derived_from` edges name one of the person's items. A shard's
`discussion_turns.speaker_keys` holds each speaker key as an HMAC under the org's speaker
key (`content_seal.speaker_hmacs`), so the keys bound here are those HMACs. Each statement
goes through the shard's writer client, which sends it under the decision settings and
sequential consistency. ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import ch, ch_params
from server.knowledge.store import vector_codes
from server.knowledge.store.content_postings import DOC_KEY8

# Before every document's key.
_START: Final = bytes(16)

_NAMES: Final = "hasAny(speaker_keys, {keys:Array(String)})"


def _naming_sql(mine: str) -> str:
    """The documents of the namespace past the key `after` with a turn row, of any version,
    that carries one of the keys, of the documents the shard owns where `mine` keeps them,
    in key order, each with its address."""
    return f"""/* content:speaker_naming */
SELECT hex(doc_key) AS doc_key_hex, any(source_uri) AS source_uri
FROM discussion_turns
WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
  AND doc_key > {{after:FixedString(16)}} AND {_NAMES}{mine}
GROUP BY doc_key
ORDER BY doc_key
LIMIT {{limit:UInt32}}"""


async def naming(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    keys: Sequence[str],
    limit: int,
    *,
    after: bytes | None = None,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> list[tuple[bytes, str]]:
    """Up to `limit` documents of `ns_id` on the shard behind `c` with a turn row that
    carries one of `keys`, in key order past `after` (None: from the first), of those the
    shard owns when `owned`
    names the namespace (`vector_codes.owned_term`): (doc_key, source_uri) each. An erased
    version's rows count until the masking pass deletes them; the caller reads the heads."""
    if not keys:
        return []
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns_id": ns_id,
        "keys": sorted(set(keys)),
        "after": _START if after is None else after,
        "limit": limit,
    }
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    rows = await c.query_all(_naming_sql(mine), params)
    return [(bytes.fromhex(str(r["doc_key_hex"])), str(r["source_uri"])) for r in rows]


# The columns a turn map is read back from (`discussion_turns.turn_map_of`), each sealed one
# under its `_enc` name.
_TURN_COLUMNS: Final = (
    "kind",
    "item_type",
    "item_time",
    "time_precision",
    "recording_start",
    "recording_link_enc",
    "recording_files",
    "topic_enc",
    "participants_enc",
    "participant_emails_enc",
    "confidence_available",
    "turn_speaker_enc",
    "turn_speaker_ref",
    "turn_start_ms",
    "turn_end_ms",
    "turn_file",
    "turn_said_at",
    "turn_char_start",
    "turn_char_end",
    "turn_permalink_enc",
    "turn_author_kind",
    "turn_kind",
    "turn_confidence",
    "low_confidence",
)
_TURNS: Final = f"""/* content:speaker_turns */
SELECT hex(doc_key) AS doc_key_hex, content_version, revision, {", ".join(_TURN_COLUMNS)}
FROM discussion_turns FINAL
WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
  AND (doc_key, content_version) IN {{versions:Array(Tuple(FixedString(16), UInt64))}}"""


async def turn_rows(
    c: ch.ContentShardClient, org_id: int, ns_id: int, versions: Sequence[tuple[bytes, int]]
) -> dict[tuple[bytes, int], dict[str, Any]]:
    """The turn row of each (doc_key, content_version) of `versions` that has one, its
    sealed columns as stored: the newest row of the version's revision."""
    found: dict[tuple[bytes, int], dict[str, Any]] = {}
    for part in ch_params.chunks(sorted(set(versions))):
        params = {"org_id": org_id, "ns_id": ns_id, "versions": part}
        for r in await c.query_all(_TURNS, params):
            doc_key = bytes.fromhex(str(r.pop("doc_key_hex")))
            found[(doc_key, int(r["content_version"]))] = r
    return found


_DELETED_AT: Final = """/* content:speaker_deleted_at */
SELECT hex(doc_key) AS doc_key_hex, content_version, ins_time
FROM heads FINAL
WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}
  AND (doc_key, content_version) IN {versions:Array(Tuple(FixedString(16), UInt64))}
  AND state = 'deleted'"""


async def deleted_at(
    c: ch.ContentShardClient, org_id: int, ns_id: int, versions: Sequence[tuple[bytes, int]]
) -> dict[tuple[bytes, int], datetime]:
    """When each deleted version of `versions` (doc_key, content_version) was deleted: the
    time its newest head row, the delete, was written."""
    found: dict[tuple[bytes, int], datetime] = {}
    for part in ch_params.chunks(sorted(set(versions))):
        params = {"org_id": org_id, "ns_id": ns_id, "versions": part}
        for r in await c.query_all(_DELETED_AT, params):
            found[(bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"]))] = r["ins_time"]
    return found


_TARGET_KEY: Final = "Tuple(UInt64, String, UInt64, FixedString(16))"


def _derived_from_sql(mine: str) -> str:
    """The documents of the namespaces past the key `after` with a live `derived_from` edge
    naming one of the targets, of the documents the shard owns where `mine` keeps them, in
    key order: one row a (namespace, target, document), with its address."""
    return f"""/* content:speaker_derived_from */
SELECT ns_id, target_namespace, target_key, hex(doc_key) AS doc_key_hex,
  any(source_uri) AS source_uri
FROM document_link_targets FINAL
WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns_ids:Array(UInt64)}}
  AND (target_namespace, target_key) IN {{targets:Array(Tuple(String, UInt64))}}
  AND kind = 'derived_from' AND tombstoned_at IS NULL
  AND (ns_id, target_namespace, target_key, doc_key) > {{after:{_TARGET_KEY}}}{mine}
GROUP BY ns_id, target_namespace, target_key, doc_key
ORDER BY ns_id, target_namespace, target_key, doc_key
LIMIT {{limit:UInt32}}"""


async def derived_from(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Sequence[int],
    targets: Sequence[tuple[str, int]],
    limit: int,
    *,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> list[tuple[int, str, tuple[str, int]]]:
    """Every document of `ns_ids` on the shard behind `c` with a live `derived_from` edge
    naming one of `targets` ((namespace, `document_links.target_key`) of an item), of those
    the shard owns when `owned` names the namespace: (ns_id, address, target) each, read
    `limit` a statement."""
    out: list[tuple[int, str, tuple[str, int]]] = []
    if not ns_ids:
        return out
    for part in ch_params.chunks(sorted(set(targets))):
        after: tuple[int, str, int, bytes] = (0, "", 0, _START)
        while True:
            params: dict[str, Any] = {
                "org_id": org_id,
                "ns_ids": sorted(set(ns_ids)),
                "targets": part,
                "after": after,
                "limit": limit,
            }
            mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
            rows = await c.query_all(_derived_from_sql(mine), params)
            for r in rows:
                target = (str(r["target_namespace"]), int(r["target_key"]))
                out.append((int(r["ns_id"]), str(r["source_uri"]), target))
            if len(rows) < limit:
                break
            last = rows[-1]
            after = (
                int(last["ns_id"]),
                str(last["target_namespace"]),
                int(last["target_key"]),
                bytes.fromhex(str(last["doc_key_hex"])),
            )
    return out


__all__ = ["deleted_at", "derived_from", "naming", "turn_rows"]
