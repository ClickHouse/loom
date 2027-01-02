"""The joined reads of `discussion_turns` (`server/knowledge/store/discussion_turns.py`)
on a content namespace's shard, each answering as main's does under the Postgres
authority: the maps of a source's documents and its live transcripts' state, each map read
beside its document's newest landed head (`shard_tables`). No op, worker, boot step or CLI
command calls them until the content tier's switch routes those reads here.

A map's recording link and a document's metadata are sealed on a shard, so a read that
filters on them opens every map or head of the source's documents it reads and filters
in the process; main filters in ClickHouse.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from server.core import request_work
from server.knowledge.domain.discussion import discussion_kind
from server.knowledge.store import shard_tables
from server.knowledge.store.discussion_turns import PendingDoc, UnlinkedKey
from server.knowledge.store.shard_tables import Joined, LiveHead

_TABLE = "discussion_turns"
# A document of the source: its head carries the source's tag.
_TAGGED = " AND has(h.tags, {tag:String})"
_PAST = " AND h.source_uri > {after:String}"


def _metadata(head: LiveHead) -> dict[str, Any]:
    """The head's metadata as main's row holds it, parsed; {} for none."""
    try:
        found = json.loads(str(head.sealed.get("metadata") or "{}"))
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _text(metadata: Mapping[str, Any], key: str) -> str:
    """`JSONExtractString(metadata, key)`: the value when it is text, else ''."""
    value = metadata.get(key)
    return value if isinstance(value, str) else ""


async def _maps(
    org: str, namespace: str, tag: str, columns: Sequence[str], *, deleted: bool = False
) -> list[Joined]:
    """The maps of the source's documents (`tag`) whose document is live (or deleted too),
    each with `columns` beside its source_uri, revision and version."""
    return await shard_tables.joined(
        org,
        [namespace],
        _TABLE,
        ("source_uri", "revision", "version", *columns),
        head_where=_TAGGED,
        params={"tag": tag},
        deleted=deleted,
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
    return [h for h in heads if _text(_metadata(h), "ingested_format") == "transcript"]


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
    maps = await _maps(org, namespace, tag, ("recording_link_enc", "time_precision"))
    heads = await shard_tables.live_heads(
        org, [namespace], where=_TAGGED + _PAST, params={"tag": tag, "after": after}, sealed=True
    )
    item_ids = {str(h.head["source_uri"]): _text(_metadata(h), "ingested_from") for h in heads}
    found = [
        UnlinkedKey(uri, int(m.row["revision"]), int(m.row["version"]), item_ids[uri])
        for m in maps
        if (uri := str(m.row["source_uri"])) in item_ids
        and int(m.row["revision"]) == int(m.head["revision"])
        and not m.row["recording_link"]
        and m.row["time_precision"] != "section"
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
    mapped = {
        (str(m.row["source_uri"]), int(m.row["revision"]))
        for m in await _maps(org, namespace, tag, ())
    }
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
        if (str(h.head["source_uri"]), int(h.head["revision"])) not in mapped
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


# When the newest head row of the source's documents landed, in nanoseconds: every write,
# delete and restore lands a head row, and a merge keeps the newest of a version's rows.
_LAST_LANDED = (
    "SELECT 1 AS found, ns_id, toUnixTimestamp64Nano(max(ins_time)) AS v FROM heads "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND has(tags, {tag:String}){owned} GROUP BY ns_id"
)


async def source_max_version(org: str, namespace: str, tag: str) -> int:
    """`discussion_turns.source_max_version`'s change mark: when the newest head row of the
    source's documents (`tag`) landed, in nanoseconds, 0 for none. A write, a delete and a
    restore each land a head row, so an unchanged answer says none of them happened. The
    number is not main's, whose rows carry their version: a caller that kept main's mark
    reads the source once more after the switch."""
    found = await shard_tables.read(
        org, [namespace], f"{shard_tables.HEADS} {_LAST_LANDED}", {"tag": tag}
    )
    return max((int(r["v"]) for r in found.all_rows()), default=0)


async def _precisions(
    org: str, namespace: str, heads: Sequence[LiveHead], where: str, params: Mapping[str, Any]
) -> dict[str, str]:
    """source_uri -> the precision of the map at the live revision of each of `heads`, ''
    for a revision with no map; the maps read are those of the documents `where` keeps."""
    maps = await shard_tables.joined(
        org,
        [namespace],
        _TABLE,
        ("source_uri", "revision", "time_precision"),
        head_where=where,
        params=params,
    )
    at = {
        str(m.row["source_uri"]): str(m.row["time_precision"])
        for m in maps
        if int(m.row["revision"]) == int(m.head["revision"])
    }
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
    discussions = [h for h in heads if discussion_kind(_metadata(h))]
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
    revision, '' for none, for each of `uris` with a live document. No uri, no read."""
    if not uris:
        return {}
    where, params = " AND h.source_uri IN {uris:Array(String)}", {"uris": sorted(set(uris))}
    heads = await shard_tables.live_heads(org, [namespace], where=where, params=params)
    return await _precisions(org, namespace, heads, where, params)


__all__ = [
    "linked_keys",
    "pending_count",
    "pending_documents",
    "precision_counts",
    "precisions_of",
    "source_document_count",
    "source_max_version",
    "unlinked_keys",
]
