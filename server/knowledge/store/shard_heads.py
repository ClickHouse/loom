"""A content namespace's document heads, read from its shards under the Postgres authority
(docs/architecture/content-shards.md#heads-by-address): `heads`, `head_lists`,
`head_revisions` and `head_hashes`, with the signatures and answers of their
`pg_documents` twins over the shard's `heads` rows, for the content tier's cutover to point
their readers at.

Each read resolves the namespace through the directory and sends one statement to each
shard holding one of its sources, the shard its writer bucket names, which reads the
sources' newest head rows by key beside the namespace's `placement` row
(`shard_reads.read_shards`): a namespace that moved is resolved again once, and a
restoring one refuses with 503 rather than answer without its heads. A head is the
document's newest row: its newest content version's highest `head_version`, deleted ones
included. A shard keeps no owed delivery, since a batch's rows are in place once its head
insert is acknowledged, so no head is owed. The heads answer their plain columns; the
sealed metadata, which needs the source keys, is opened by its readers. ClickHouse-only and
Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core import content_directory
from server.core.content_directory import Entry
from server.knowledge.domain import access_groups as groups_domain
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.store import shard_reads
from server.knowledge.store.pg_documents import Head, HeadHash, HeadRevision
from server.knowledge.store.shard_reads import ShardRows

HEADS: Final = "/* content:shard_heads */"

# A head's answer, by the names its Postgres twin's row uses: the head's plain columns, its
# content version as `version` and `deleted` for any state but live.
_PLAIN: Final = (
    "source_uri",
    "source_link",
    "title",
    "tags",
    "user_id",
    "agent",
    "session_id",
    "revision",
    "content_sha256",
    "source_class",
    "author_kind",
    "actor",
    "label_set_id",
    "reach_removed",
)
COLUMNS: Final = frozenset({*_PLAIN, "version", "deleted"})

_HEADS = (
    "SELECT 1 AS found, ns_id, hex(doc_key) AS doc_key_hex, "
    + ", ".join(
        f"argMax({c}, {shard_reads.NEWEST}) AS {c}"
        for c in ("content_version", "access_group", "access_checked_at", *_PLAIN)
    )
    + f", toString(argMax(state, {shard_reads.NEWEST})) AS state "
    "FROM heads PREWHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND doc_key IN {keys:Array(FixedString(16))} GROUP BY ns_id, doc_key"
)
# Each live head's group's stored list, beside the heads' rows: only the heads' groups.
_LISTS = (
    "SELECT h.*, g.access_json AS access_json FROM ({heads}) AS h "
    "LEFT JOIN (SELECT access_group, any(access_json) AS access_json FROM access_groups "
    "WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}} "
    "AND access_group IN (SELECT access_group FROM ({heads})) "
    "GROUP BY access_group) AS g ON g.access_group = h.access_group WHERE h.state = 'live'"
)


async def _newest(
    org: str, namespace: str, uris: Sequence[str], *, lists: bool = False
) -> dict[str, dict[str, Any]]:
    """The newest head row of each of `uris` that has one, by source address; with
    `lists`, of the live ones alone, each with its group's stored list."""
    wanted = {doc_address(u): u for u in uris}
    if not wanted:
        return {}

    def shards(entry: Entry) -> set[int]:
        return {entry.shard_of(k) for k in wanted}

    async def statement(shard: int, entries: Sequence[Entry]) -> ShardRows:
        [entry] = entries
        keys = sorted(k for k in wanted if entry.shard_of(k) == shard)
        sql = _LISTS.format(heads=_HEADS) if lists else _HEADS
        params = {"org_id": entry.org_id, "ns": [entry.ns_id], "keys": keys}
        client = await content_directory.search_client(shard)
        return await shard_reads.run(
            client, f"{HEADS} {shard_reads.placed(sql)}", params, shard_reads.get_settings()
        )

    read = await shard_reads.read_shards(org, [namespace], statement, shards=shards)
    read.refuse_left_out()
    return {wanted[bytes.fromhex(str(r["doc_key_hex"]))]: r for r in read.all_rows()}


def _answer(row: Mapping[str, Any], columns: Sequence[str]) -> dict[str, Any]:
    full: dict[str, Any] = {c: row[c] for c in _PLAIN}
    full["tags"] = list(full["tags"] or ())
    full["reach_removed"] = list(full["reach_removed"] or ())
    full["version"] = int(row["content_version"])
    full["deleted"] = int(row["state"] != "live")
    return {c: full[c] for c in columns} if columns else full


async def heads(
    org: str, namespace: str, uris: Sequence[str], *, columns: tuple[str, ...] = ()
) -> dict[str, Head]:
    """The heads of these sources (deleted ones included), as `pg_documents.heads` answers
    them: with `columns` each head's row holds those alone. ValueError for a column a
    shard head does not answer, the text among them: `shard_segments.text_at` reads it."""
    unknown = set(columns) - COLUMNS
    if unknown:
        raise ValueError(f"not a column of a shard head: {sorted(unknown)}")
    found = await _newest(org, namespace, uris)
    return {uri: Head(_answer(r, columns), False) for uri, r in found.items()}


async def head_lists(org: str, namespace: str, uris: Sequence[str]) -> dict[str, str]:
    """The permission list (`access_json`) of each live head among these sources, as
    `pg_documents.head_lists` answers it: its group's stored list with the time the head's
    source read it, '' for a namespace-wide group."""
    out = {}
    for uri, r in (await _newest(org, namespace, uris, lists=True)).items():
        form = str(r["access_json"] or "")
        out[uri] = groups_domain.copy_list(form, str(r["access_checked_at"])) if form else ""
    return out


async def head_revisions(
    org: str, namespace: str, held: Mapping[str, int]
) -> dict[str, HeadRevision]:
    """The identifiers of each head among the sources of `held` (deleted ones included), as
    `pg_documents.head_revisions` answers them. A shard keeps no plain measure of a
    version's text, so `text_bytes` is 0."""
    found = await _newest(org, namespace, list(held))
    return {
        uri: HeadRevision(int(r["content_version"]), int(r["revision"]), r["state"] != "live", 0)
        for uri, r in found.items()
    }


async def head_hashes(org: str, namespace: str, held: Mapping[str, int]) -> dict[str, HeadHash]:
    """The version, the user and the revision of each head among the sources of `held`
    (deleted ones included), as `pg_documents.head_hashes` answers them: the content hash
    and the removals only for a head newer than the version `held` gives its source, ''
    and () otherwise."""
    found = await _newest(org, namespace, list(held))
    out = {}
    for uri, r in found.items():
        version = int(r["content_version"])
        newer = version > int(held[uri])
        out[uri] = HeadHash(
            version,
            r["state"] != "live",
            str(r["content_sha256"]) if newer else "",
            str(r["user_id"]),
            int(r["revision"]),
            tuple(str(e) for e in r["reach_removed"] or ()) if newer else (),
        )
    return out


__all__ = ["COLUMNS", "HEADS", "head_hashes", "head_lists", "head_revisions", "heads"]
