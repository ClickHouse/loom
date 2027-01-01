"""A content namespace's document heads, read from its shards under the Postgres authority
(docs/architecture/content-shards.md#heads-by-address): `heads`, `head_lists`,
`head_revisions`, `head_hashes`, `head_page` and `serving`, with the signatures and answers
of their `pg_documents` twins, and `head_counts`, for the content tier's cutover to point
their readers at.

A read by address sends one statement to each shard holding one of its sources, which reads
the sources' head rows by key beside the namespace's `placement` row
(`shard_reads.read_shards`); a read of a whole namespace sends one to each shard it spans,
which keeps the documents the shard owns. A head is the document's newest landed row,
deleted ones included. An erased document has none, as an erasure deletes its twin's head,
nor has a taken-back one. A shard keeps no owed delivery, so no head is owed.
ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import ch, content_directory
from server.core.content_directory import Entry
from server.core.datetimes import as_aware_utc
from server.knowledge.domain import access_groups as groups_domain
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.serving import Serving
from server.knowledge.store import shard_reads, vector_codes
from server.knowledge.store.content_postings import DOC_KEY8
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
    "hidden_checked",
    "hidden_visible_by",
    "hidden_visible_at",
    "published_by",
    "protected_by",
    "protected_at",
    "protected_channel",
)
COLUMNS: Final = frozenset({*_PLAIN, "version", "deleted"})

# A `withdrawn` row closes a batch that did not land and names no state; an erased or
# taken-back newest row leaves its document with no head.
_HEADS = (
    "SELECT 1 AS found, ns_id, hex(doc_key) AS doc_key_hex, "
    + ", ".join(
        f"argMax({c}, {shard_reads.NEWEST}) AS {c}"
        for c in ("content_version", "access_group", "access_checked_at", *_PLAIN)
    )
    + f", toString(argMax(state, {shard_reads.NEWEST})) AS state "
    "FROM heads PREWHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
    "AND doc_key IN {keys:Array(FixedString(16))} WHERE heads.state != 'withdrawn' "
    "GROUP BY ns_id, doc_key HAVING state NOT IN ('erased', 'taken_back')"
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
        with ch.namespaces_tag([entry.ns_id]):
            return await shard_reads.run(
                client, f"{HEADS} {shard_reads.placed(sql)}", params, shard_reads.keyed()
            )

    resolution = await content_directory.resolve(org, [namespace])
    read = await shard_reads.read_shards(org, resolution, statement, shards=shards)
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
    shard head does not answer, the text among them, which the segments hold."""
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


async def serving(org: str, sources: Sequence[tuple[str, str]]) -> dict[tuple[str, str], Serving]:
    """What the heads of these (namespace, source_uri) pairs serve, as
    `pg_documents.serving` answers it: a head serves its own version's segments, so the
    revision and version of its chunks are its own. One read of each namespace's heads, the
    namespaces at once; a pair with no head is absent."""
    by_namespace: dict[str, list[str]] = {}
    for namespace, uri in sorted(set(sources)):
        by_namespace.setdefault(namespace, []).append(uri)
    found = await asyncio.gather(*(_newest(org, n, u) for n, u in by_namespace.items()))
    out = {}
    for namespace, rows in zip(by_namespace, found, strict=True):
        for uri, r in rows.items():
            revision = int(r["revision"])
            deleted = r["state"] != "live"
            out[(namespace, uri)] = Serving(deleted, revision, revision, int(r["content_version"]))
    return out


async def _scan(
    org: str, namespace: str, data: Callable[[str], str], params: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The rows of `data(owned)` on every shard the namespace spans: `owned` is the term
    that keeps the documents the shard owns (`vector_codes.owned_term`), bound in the
    statement's parameters beside `params`. A namespace being restored or dropped refuses."""

    async def statement(shard: int, entries: Sequence[Entry]) -> ShardRows:
        [entry] = entries
        sent = {**params, "org_id": entry.org_id, "ns": [entry.ns_id]}
        owned = content_directory.owned_keys(entries, shard)
        sql = data(vector_codes.owned_term(sent, owned, DOC_KEY8.format("doc_key")))
        client = await content_directory.search_client(shard)
        with ch.namespaces_tag([entry.ns_id]):
            return await shard_reads.run(
                client, f"{HEADS} {shard_reads.placed(sql)}", sent, shard_reads.keyed(in_order=True)
            )

    resolution = await content_directory.resolve(org, [namespace])
    read = await shard_reads.read_shards(org, resolution, statement)
    read.refuse_left_out()
    return read.all_rows()


def _docs(columns: str, terms: str, tail: str = "") -> str:
    """Each document's newest landed row of the namespace, past the key term `terms`, that
    has a head, as `columns`, which alias its newest `state` as `state`."""
    return (
        f"SELECT ns_id, doc_key, {columns} FROM heads "
        f"PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{terms} "
        "WHERE heads.state != 'withdrawn' GROUP BY ns_id, doc_key "
        f"HAVING state NOT IN ('erased', 'taken_back'){tail}"
    )


_PAGE_COLUMNS: Final = ", ".join(
    f"argMax({c}, {shard_reads.NEWEST}) AS {c}"
    for c in ("source_uri", "content_version", "ins_time", "state")
)


async def _page(
    org: str, namespace: str, after: bytes | None, limit: int, since: datetime | None
) -> list[dict[str, Any]]:
    """Up to `limit` heads of one namespace past the document key `after`, in key order,
    each one's key and version; with `since`, of those whose newest row was written after
    it."""
    params: dict[str, Any] = {"limit": limit}
    past = tail = ""
    if after is not None:
        params["p_key"] = after
        past = " AND doc_key > {p_key:FixedString(16)}"
    if since is not None:
        params["since"] = as_aware_utc(since)
        tail = " AND ins_time > {since:DateTime64(3)}"

    def data(owned: str) -> str:
        docs = _docs(
            _PAGE_COLUMNS, past + owned, f"{tail} ORDER BY ns_id, doc_key LIMIT {{limit:UInt32}}"
        )
        return (
            "SELECT 1 AS found, ns_id, hex(doc_key) AS doc_key_hex, source_uri, "
            f"content_version FROM ({docs})"
        )

    rows = sorted(await _scan(org, namespace, data, params), key=lambda r: str(r["doc_key_hex"]))
    return [
        {
            "org": org,
            "namespace": namespace,
            "source_uri": str(r["source_uri"]),
            "version": int(r["content_version"]),
        }
        for r in rows[:limit]
    ]


# The directory rows `head_page` reads at once.
_NAMESPACES: Final = 64


async def head_page(
    after: tuple[str, str, str] | None, limit: int, *, committed_after: datetime | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` heads of every content namespace, deleted ones included, in key order
    after `after` (org, namespace, source_uri), as `pg_documents.head_page` answers them:
    each one's key and version. The key order is the directory's (org, namespace), then
    the namespace's document keys, a hash of the address, so `after` is the last head of
    the page before. With `committed_after`, only the heads whose newest row was written
    after it. A namespace is read one statement a shard it spans, the namespaces one after
    another; one being restored or dropped refuses."""
    out: list[dict[str, Any]] = []
    at: tuple[str, str] | None = None
    if after is not None:
        at = (after[0], after[1])
        out += await _page(*at, doc_address(after[2]), limit, committed_after)
    while len(out) < limit:
        names = await content_directory.names_after(at, _NAMESPACES)
        for org, namespace in names:
            out += await _page(org, namespace, None, limit - len(out), committed_after)
            if len(out) == limit:
                return out
        if len(names) < _NAMESPACES:
            break
        at = names[-1]
    return out


# A mirrored copy's address ends in `#<source id>` (`sources.mirror_uri`): 37 characters.
_COPY_END: Final = 37


async def mirror_copies(
    org: str,
    bindings: Sequence[tuple[str, str]],
    originals: Sequence[str],
    after: tuple[str, str, str, str],
    limit: int,
) -> list[dict[str, str]]:
    """Up to `limit` live mirrored copies of the bound sources, each binding a (mirror
    namespace, source id) whose copies `originals` names the public namespace of, past
    `after` in (public_namespace, public_uri, namespace, source_uri) order, as the
    Postgres listing of `source_documents.list_candidates` pages them: each with those four
    keys, `public_uri` its address without the `#<source id>` end. One statement a shard
    holding a bound mirror, each reading the mirrors' heads it owns."""
    if not bindings:
        return []
    resolution = await content_directory.resolve(org, sorted({m for m, _ in bindings}))
    ids = {name: e.ns_id for name, e in resolution.placed.items()}
    bound = [(ids[m], s) for m, s in bindings if m in ids]
    kept = [o for (m, _), o in zip(bindings, originals, strict=True) if m in ids]
    columns = (
        f"argMax(source_uri, {shard_reads.NEWEST}) AS source_uri, "
        f"argMax(state, {shard_reads.NEWEST}) AS state, any(namespace) AS namespace"
    )
    order = "public_namespace, public_uri, namespace, source_uri"

    async def statement(shard: int, entries: Sequence[Entry]) -> ShardRows:
        sent: dict[str, Any] = {
            "org_id": entries[0].org_id,
            "ns": [e.ns_id for e in entries],
            "m_bound": bound,
            "m_originals": kept,
            "m_after": after,
            "limit": limit,
        }
        owned = content_directory.owned_keys(entries, shard)
        docs = _docs(
            columns,
            vector_codes.owned_term(sent, owned, DOC_KEY8.format("doc_key")),
            " AND state = 'live'",
        )
        data = (
            f"SELECT 1 AS found, ns_id, {order} FROM (SELECT ns_id, namespace, source_uri, "
            "indexOf({m_bound:Array(Tuple(UInt64, String))}, (ns_id, right(source_uri, 36))) "
            "AS binding, arrayElement({m_originals:Array(String)}, binding) AS public_namespace, "
            f"left(source_uri, length(source_uri) - {_COPY_END}) AS public_uri FROM ({docs}) "
            f"WHERE length(source_uri) > {_COPY_END} "
            f"AND substring(source_uri, -{_COPY_END}, 1) = '#') "
            f"WHERE binding > 0 AND ({order}) > {{m_after:Tuple(String, String, String, String)}} "
            f"ORDER BY {order} LIMIT {{limit:UInt32}}"
        )
        client = await content_directory.search_client(shard)
        with ch.namespaces_tag(sent["ns"]):
            return await shard_reads.run(
                client, f"{HEADS} {shard_reads.placed(data)}", sent, shard_reads.keyed()
            )

    read = await shard_reads.read_shards(org, resolution, statement)
    read.refuse_left_out()
    keys = ("public_namespace", "public_uri", "namespace", "source_uri")
    rows = sorted(
        ({k: str(r[k]) for k in keys} for r in read.all_rows()),
        key=lambda r: tuple(r[k] for k in keys),
    )
    return [
        {k: r[k] for k in ("namespace", "source_uri", "public_namespace", "public_uri")}
        for r in rows[:limit]
    ]


class HeadCounts(NamedTuple):
    """A namespace's heads: the live ones and the deleted ones."""

    live: int
    deleted: int


async def head_counts(org: str, namespace: str) -> HeadCounts:
    """How many documents of the namespace have a live head and how many a deleted one:
    one statement a shard it spans, each counting the documents it owns."""

    def data(owned: str) -> str:
        docs = _docs(f"argMax(state, {shard_reads.NEWEST}) AS state", owned)
        return (
            "SELECT 1 AS found, ns_id, countIf(state = 'live') AS live, "
            f"countIf(state = 'deleted') AS deleted FROM ({docs}) GROUP BY ns_id"
        )

    rows = await _scan(org, namespace, data, {})
    return HeadCounts(sum(int(r["live"]) for r in rows), sum(int(r["deleted"]) for r in rows))


__all__ = [
    "COLUMNS",
    "HEADS",
    "HeadCounts",
    "head_counts",
    "head_hashes",
    "head_lists",
    "head_page",
    "head_revisions",
    "heads",
    "mirror_copies",
    "serving",
]
