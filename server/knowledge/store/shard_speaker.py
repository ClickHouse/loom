"""The shard statements of a speaker erasure on content namespaces
(docs/architecture/content-shards.md#erasure): the documents whose turn maps carry one of a
person's keyed speaker keys, the turn map of each version asked, and the turn rows a speaker
erasure leaves. A shard's `discussion_turns.speaker_keys` holds each speaker key as an HMAC
under the org's speaker key (`content_seal.speaker_hmacs`), so the keys bound here are those
HMACs. Each statement goes through the shard's writer client, which sends it under the
decision settings and sequential consistency. ClickHouse-only and Loom Lite never call this
module.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core import ch, ch_params
from server.knowledge.store import vector_codes
from server.knowledge.store.content_postings import DOC_KEY8

# Before every document's key.
START: Final = bytes(16)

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
    after: bytes = START,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> list[tuple[bytes, str]]:
    """Up to `limit` documents of `ns_id` on the shard behind `c` with a turn row that
    carries one of `keys`, in key order past `after`, of those the shard owns when `owned`
    names the namespace (`vector_codes.owned_term`): (doc_key, source_uri) each. An erased
    version's rows count until the masking pass deletes them; the caller reads the heads."""
    if not keys:
        return []
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns_id": ns_id,
        "keys": sorted(set(keys)),
        "after": after,
        "limit": limit,
    }
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    rows = await c.query_all(_naming_sql(mine), params)
    return [(bytes.fromhex(str(r["doc_key_hex"])), str(r["source_uri"])) for r in rows]


# The columns a turn map is read back from (`discussion_turns.turn_map_of`), each sealed one
# under its `_enc` name.
TURN_COLUMNS: Final = (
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
SELECT hex(doc_key) AS doc_key_hex, content_version, revision, {", ".join(TURN_COLUMNS)}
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


def _left_sql(mine: str) -> str:
    """The turn rows of the namespace that carry one of the keys, of the documents the shard
    owns where `mine` keeps them, whose version's newest head is not `erased` or
    `withdrawn`: those the masking pass does not take."""
    return f"""/* content:speaker_left */
SELECT count() AS n FROM discussion_turns
WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} AND {_NAMES}{mine}
  AND (doc_key, content_version) NOT IN (
      SELECT doc_key, content_version FROM heads
      WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}
        AND (doc_key, content_version) IN (
            SELECT doc_key, content_version FROM discussion_turns
            WHERE org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}} AND {_NAMES})
      GROUP BY doc_key, content_version
      HAVING argMax(state, head_version) IN ('erased', 'withdrawn'))"""


async def left(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    keys: Sequence[str],
    *,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> int:
    """How many turn rows of `ns_id` on the shard behind `c` carry one of `keys` in a
    version no erasure ended, of the documents the shard owns when `owned` names the
    namespace."""
    if not keys:
        return 0
    params: dict[str, Any] = {"org_id": org_id, "ns_id": ns_id, "keys": sorted(set(keys))}
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    row = await c.query_one(_left_sql(mine), params)
    return int(row["n"]) if row else 0


__all__ = ["START", "TURN_COLUMNS", "left", "naming", "turn_rows"]
