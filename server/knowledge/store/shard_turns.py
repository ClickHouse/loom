"""The joined reads of `discussion_turns` (`server/knowledge/store/discussion_turns.py`)
on a content namespace's shard, each answering as main's does under the Postgres
authority: the maps of a source's documents and its live transcripts' state, each map read
beside its document's newest landed head (`shard_tables`). No op, worker, boot step or CLI
command calls them until the content tier's switch routes those reads here.

A map's recording link and a document's metadata are sealed on a shard, so a read that
filters on them opens every map or head of the source's documents it reads (past the page's
address) and filters in the process; main filters in ClickHouse. Every filter on a plain
column runs on the shard.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.core import request_work
from server.knowledge.domain.discussion import TurnMap, discussion_kind
from server.knowledge.store import shard_tables
from server.knowledge.store.discussion_turns import MapKey, PendingDoc, UnlinkedKey, turn_map_of
from server.knowledge.store.shard_tables import Joined, LiveHead

_TABLE = "discussion_turns"
# A document of the source: its head carries the source's tag.
_TAGGED = " AND has(h.tags, {tag:String})"
_PAST = " AND h.source_uri > {after:String}"
# A map past the page's address, of its document's live revision.
_PAST_MAP = " AND source_uri > {after:String}"
_AT_REVISION = " AND t.revision = h.revision"
# The maps asked for by key, each (namespace, source_uri, revision).
_KEYED = " AND (namespace, source_uri, revision) IN {keys:Array(Tuple(String, String, UInt64))}"
# A map's header and its turns as `discussion_turns.turn_map_of` reads them, a sealed column
# by its stored name.
_HEADER = (
    "namespace",
    "source_uri",
    "revision",
    "kind",
    "item_type",
    "item_time",
    "time_precision",
    "recording_start",
    "recording_link_enc",
    "recording_files",
    "topic_enc",
    "participants_enc",
    "confidence_available",
)
_TURNS = (
    "turn_speaker_enc",
    "turn_speaker_ref",
    "turn_start_ms",
    "turn_end_ms",
    "turn_file",
    "turn_said_at",
    "turn_char_start",
    "turn_char_end",
    "turn_permalink_enc",
    "turn_confidence",
    "turn_author_kind",
    "turn_kind",
    "low_confidence",
)


def _metadata(sealed: Mapping[str, Any]) -> dict[str, Any]:
    """The metadata a head seals (`sealed`) as main's row holds it, parsed; {} for none."""
    try:
        found = json.loads(str(sealed.get("metadata") or "{}"))
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _text(metadata: Mapping[str, Any], key: str) -> str:
    """`JSONExtractString(metadata, key)`: the value when it is text, else ''."""
    value = metadata.get(key)
    return value if isinstance(value, str) else ""


async def _maps(
    org: str,
    namespace: str,
    tag: str,
    columns: Sequence[str],
    *,
    deleted: bool = False,
    where: str = "",
    matched: str = "",
    params: Mapping[str, Any] | None = None,
    head_sealed: bool = False,
) -> list[Joined]:
    """The maps of the source's documents (`tag`) whose document is live (or deleted too)
    that `where` and `matched` keep (`shard_tables.joined_sql`), each with `columns` beside
    its source_uri, revision and version."""
    return await shard_tables.joined(
        org,
        [namespace],
        _TABLE,
        ("source_uri", "revision", "version", *columns),
        where=where,
        head_where=_TAGGED,
        matched=matched,
        params={"tag": tag, **(params or {})},
        deleted=deleted,
        head_sealed=head_sealed,
    )


async def _transcripts(
    org: str, namespace: str, tag: str, *, after: str | None = None
) -> list[LiveHead]:
    """The source's live documents (`tag`), past `after` when given, whose metadata names
    a transcript, with their sealed fields."""
    heads = await shard_tables.live_heads(
        org,
        [namespace],
        where=_TAGGED + (_PAST if after is not None else ""),
        params={"tag": tag, "after": after or ""},
        sealed=True,
    )
    return [h for h in heads if _text(_metadata(h.sealed), "ingested_format") == "transcript"]


async def linked_keys(
    org: str, namespace: str, tag: str, *, limit: int
) -> list[tuple[str, int, int]]:
    """`discussion_turns.linked_keys`: (source_uri, revision, version) of up to `limit`
    maps of the source's documents (`tag`) that hold a recording link, any revision, in
    address and revision order; a deleted document's maps count, as main's do."""
    maps = await _maps(org, namespace, tag, ("recording_link_enc",), deleted=True)
    found = sorted(
        (str(m.row["source_uri"]), int(m.row["revision"]), int(m.row["version"]))
        for m in maps
        if m.row["recording_link"]
    )
    return found[:limit]


async def unlinked_keys(
    org: str, namespace: str, tag: str, *, after: str, limit: int
) -> list[UnlinkedKey]:
    """`discussion_turns.unlinked_keys`: up to `limit` maps at the live revision of the
    source's documents (`tag`) past `after` by address, in address order, that hold no
    link and place their turns; each with the instance id its document was read from."""
    maps = await _maps(
        org,
        namespace,
        tag,
        ("recording_link_enc",),
        where=_PAST_MAP + " AND time_precision != 'section'",
        matched=_AT_REVISION,
        params={"after": after},
        head_sealed=True,
    )
    found = [
        UnlinkedKey(
            str(m.row["source_uri"]),
            int(m.row["revision"]),
            int(m.row["version"]),
            _text(_metadata(m.sealed), "ingested_from"),
        )
        for m in maps
        if not m.row["recording_link"]
    ]
    found.sort(key=lambda k: (k.source_uri, k.revision))
    return found[:limit]


async def source_document_count(org: str, namespace: str, tag: str) -> int:
    """`discussion_turns.source_document_count`: how many live transcripts the source's
    documents (`tag`) hold."""
    return len(await _transcripts(org, namespace, tag))


async def _pending(org: str, namespace: str, tag: str, after: str) -> list[PendingDoc]:
    """The source's live transcripts (`tag`) past `after` whose revision no map names, in
    address order."""
    heads = await _transcripts(org, namespace, tag, after=after)
    maps = await _maps(
        org, namespace, tag, (), where=_PAST_MAP, matched=_AT_REVISION, params={"after": after}
    )
    mapped = {str(m.row["source_uri"]) for m in maps}
    out = [
        PendingDoc(
            org,
            namespace,
            str(h.head["source_uri"]),
            int(h.head["revision"]),
            str(h.sealed.get("doc_id") or ""),
            str(h.head["agent"]),
            str(h.head["user_id"]),
            str(h.head["session_id"]),
            str(h.sealed.get("metadata") or ""),
            int(h.head["content_version"]),
        )
        for h in heads
        if str(h.head["source_uri"]) not in mapped
    ]
    out.sort(key=lambda d: d.source_uri)
    return out


async def pending_documents(
    org: str, namespace: str, tag: str, *, after: str, limit: int
) -> list[PendingDoc]:
    """`discussion_turns.pending_documents`: up to `limit` of the source's live transcripts
    (`tag`) past `after` by address, in address order, whose revision has no map."""
    return (await _pending(org, namespace, tag, after))[:limit]


async def pending_count(org: str, namespace: str, tag: str) -> int:
    """`discussion_turns.pending_count`: how many of the source's live transcripts (`tag`)
    have no map for their revision."""
    return len(await _pending(org, namespace, tag, ""))


# The change mark of the source's documents: their head rows' hashes, summed, and the count
# of those rows. A write, a delete and a restore each land a head row, and a merge drops a
# version's older rows; any of them changes the mark, whatever the shard's clock.
CHANGES_SQL = (
    "SELECT 1 AS found, ns_id, count() AS n, "
    "sum(cityHash64(doc_key, content_version, head_version)) AS hashes FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND has(tags, {tag:String}){owned} GROUP BY ns_id"
)
_MARK_BITS = 2**63  # a mark a signed 64-bit column holds


async def source_max_version(org: str, namespace: str, tag: str) -> int:
    """`discussion_turns.source_max_version`'s change mark: a number that each head row
    landing for the source's documents (`tag`) changes, 0 for none. A write, a delete and a
    restore each land a head row, so an unchanged answer says none of them happened; a merge
    changes it too, which costs a caller one more read. The number is not main's, whose rows
    carry their version, and only equality compares two: a caller that kept main's mark
    reads the source once more after the switch."""
    found = await shard_tables.read(
        org, [namespace], f"{shard_tables.HEADS} {CHANGES_SQL}", {"tag": tag}
    )
    mark = 0
    for r in found.all_rows():
        mark += int(r["hashes"]) + int(r["n"])
    return mark % _MARK_BITS


async def _precisions(
    org: str,
    namespace: str,
    heads: Sequence[LiveHead],
    where: str,
    params: Mapping[str, Any],
    *,
    addresses: Collection[str] = (),
) -> dict[str, str]:
    """source_uri -> the precision of the map at the live revision of each of `heads`, ''
    for a revision with no map; the maps read are those of the documents `where` keeps (at
    `addresses` alone, when given)."""
    bound = dict(params)
    keys = shard_tables.addressed(bound, addresses) if addresses else ""
    maps = await shard_tables.joined(
        org,
        [namespace],
        _TABLE,
        ("source_uri", "revision", "time_precision"),
        where=keys,
        head_where=where,
        matched=_AT_REVISION,
        params=bound,
    )
    at = {str(m.row["source_uri"]): str(m.row["time_precision"]) for m in maps}
    return {str(h.head["source_uri"]): at.get(str(h.head["source_uri"]), "") for h in heads}


async def precision_counts(org: str, namespace: str, tag: str) -> dict[str, int]:
    """`discussion_turns.precision_counts`: the source's live meeting and chat documents
    (`tag`) by their map's precision: `turn`, `marker`, `section`, and `pending` for a
    revision with no map. The request's store figures are held back as main's read holds
    them (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    heads = await shard_tables.live_heads(
        org, [namespace], where=_TAGGED, params={"tag": tag}, sealed=True
    )
    discussions = [h for h in heads if discussion_kind(_metadata(h.sealed))]
    found = await _precisions(org, namespace, discussions, _TAGGED, {"tag": tag})
    counts = {"turn": 0, "marker": 0, "section": 0, "pending": 0}
    for precision in found.values():
        if precision == "":
            counts["pending"] += 1
        elif precision in counts:
            counts[precision] += 1
    return counts


async def precisions_of(org: str, namespace: str, uris: Sequence[str]) -> dict[str, str]:
    """`discussion_turns.precisions_of`: source_uri -> the precision of the map at its live
    revision, '' for none, for each of `uris` with a live document, read by key. No uri, no
    read."""
    if not uris:
        return {}
    wanted = sorted(set(uris))
    where, params = " AND h.source_uri IN {uris:Array(String)}", {"uris": wanted}
    heads = await shard_tables.live_heads(
        org, [namespace], where=where, addresses=wanted, params=params
    )
    return await _precisions(org, namespace, heads, where, params, addresses=wanted)


async def _keyed(org: str, keys: Sequence[MapKey], columns: Sequence[str]) -> list[Joined]:
    """The maps of `keys` that are stored, of documents whose newest landed head is live or
    deleted, as main reads them whatever their document's state, each with `columns`."""
    params: dict[str, Any] = {"keys": sorted(set(keys))}
    where = shard_tables.addressed(params, [uri for _, uri, _ in keys]) + _KEYED
    return await shard_tables.joined(
        org,
        sorted({ns for ns, _, _ in keys}),
        _TABLE,
        columns,
        where=where,
        params=params,
        deleted=True,
    )


async def turn_maps_many(
    org: str, keys: Sequence[MapKey], *, with_turns: bool = True
) -> dict[MapKey, TurnMap]:
    """`discussion_turns.turn_maps_many`: the map of each of `keys` that has one, read by
    key; without `with_turns` the turn arrays are not read. No key, no read."""
    if not keys:
        return {}
    columns = (*_HEADER, *_TURNS) if with_turns else _HEADER
    maps = await _keyed(org, keys, columns)
    return {
        (m.entry.namespace, str(m.row["source_uri"]), int(m.row["revision"])): turn_map_of(
            m.row, with_turns=with_turns
        )
        for m in maps
    }


async def turn_maps(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> dict[tuple[str, int], TurnMap]:
    """`discussion_turns.turn_maps`: (source_uri, revision) -> the map of each of `pairs` in
    `namespace` that has one."""
    found = await turn_maps_many(org, [(namespace, uri, revision) for uri, revision in pairs])
    return {(uri, revision): tm for (_ns, uri, revision), tm in found.items()}


async def topics(org: str, keys: Sequence[MapKey]) -> dict[MapKey, str]:
    """`discussion_turns.topics`: the topic of each map of `keys` that has one. No key, no
    read."""
    if not keys:
        return {}
    maps = await _keyed(org, keys, ("source_uri", "revision", "topic_enc"))
    return {
        (m.entry.namespace, str(m.row["source_uri"]), int(m.row["revision"])): str(m.row["topic"])
        for m in maps
        if m.row["topic"]
    }


__all__ = [
    "CHANGES_SQL",
    "linked_keys",
    "pending_count",
    "pending_documents",
    "precision_counts",
    "precisions_of",
    "source_document_count",
    "source_max_version",
    "topics",
    "turn_maps",
    "turn_maps_many",
    "unlinked_keys",
]
