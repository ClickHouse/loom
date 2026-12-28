"""Document versions written on a content shard as a writer's batch writes their postings
and term counts (`server.knowledge.domain.content_postings`): the postings and the `term_df`
delta first, then the head. A version's access group gets its `access_groups` row, and a
namespace-wide group its index in principal 0's bitmap, as interning writes them. The fault
gate's recount case and the integration tests share it."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from server.core import ch
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain.content_postings import Chunk, Posting
from server.knowledge.store import content_postings as store

# The principal whose bitmap holds a source's namespace-wide groups.
WIDE = bytes(16)
NIL_SOURCE = "00000000-0000-0000-0000-000000000000"


@dataclass(frozen=True)
class Ns:
    org: str
    namespace: str
    org_id: int
    ns_id: int


def doc_key(address: str) -> bytes:
    return hashlib.sha256(address.encode()).digest()[:16]


def group_id(name: str) -> bytes:
    """An access group's id; "" is group 0, the direct writes' namespace-wide group."""
    return hashlib.sha256(name.encode()).digest()[:16] if name else bytes(16)


async def group(
    c: ch.ContentShardClient, ns: Ns, name: str, index: int, *, wide: bool, bucket: int = 0
) -> None:
    """Access group `name` interned at `index` on writer bucket `bucket`; a namespace-wide
    one also in principal 0's bitmap."""
    await c.insert(
        "access_groups",
        [
            {
                "org_id": ns.org_id,
                "ns_id": ns.ns_id,
                "access_group": group_id(name),
                "bucket": bucket,
                "group_index": index,
                "source_id": NIL_SOURCE,
                "org": ns.org,
                "namespace": ns.namespace,
            }
        ],
    )
    if wide:
        await c.execute(
            "INSERT INTO access_principal_groups (org_id, ns_id, principal, source, groups, "
            "row_count) SELECT {org_id:UInt64}, {ns_id:UInt64}, toFixedString('', 16), "
            "toUUID({source:String}), groupBitmapState(toUInt32({index:UInt32})), 1",
            {"org_id": ns.org_id, "ns_id": ns.ns_id, "source": NIL_SOURCE, "index": index},
        )


async def head(
    c: ch.ContentShardClient,
    ns: Ns,
    key: bytes,
    version: int,
    *,
    head_version: int = 1,
    state: str = "live",
    group_name: str = "",
    label_set_id: int = 0,
    bucket: int = 0,
) -> None:
    await c.insert(
        "heads",
        [
            {
                "org_id": ns.org_id,
                "ns_id": ns.ns_id,
                "doc_key": key,
                "content_version": version,
                "head_version": head_version,
                "state": state,
                "org": ns.org,
                "namespace": ns.namespace,
                "writer_bucket": bucket,
                "source_uri": key.hex(),
                "access_group": group_id(group_name),
                "label_set_id": label_set_id,
            }
        ],
    )


async def write(
    c: ch.ContentShardClient,
    ns: Ns,
    address: str,
    chunks: Sequence[Chunk | str],
    *,
    version: int = 1,
    head_version: int = 1,
    group_name: str = "",
    group_index: int = 0,
    counted: bool = True,
    label_set_id: int = 0,
) -> list[Posting]:
    """A new live version of `address`: its postings and its `term_df` delta, under the
    token a batch gives it, then its head. `counted`: the document is namespace-wide with no
    label restriction."""
    key = doc_key(address)
    rows = postings.postings(
        org_id=ns.org_id,
        ns_id=ns.ns_id,
        doc_key=key,
        content_version=version,
        group_index=group_index,
        chunks=[Chunk(i, x) if isinstance(x, str) else x for i, x in enumerate(chunks)],
    )
    await store.insert_postings(c, rows)
    delta = postings.term_counts(rows, chunk_sign=int(counted), posting_sign=1)
    token = postings.dedup_token(ns.org_id, ns.ns_id, key, version, f"add@{head_version}")
    await store.insert_term_counts(c, delta, token)
    await head(
        c,
        ns,
        key,
        version,
        head_version=head_version,
        group_name=group_name,
        label_set_id=label_set_id,
    )
    return rows


async def end(
    c: ch.ContentShardClient,
    ns: Ns,
    address: str,
    rows: Sequence[Posting],
    *,
    version: int = 1,
    head_version: int = 2,
    state: str = "deleted",
    counted: bool = True,
) -> None:
    """End a version: its negative counts under the batch's token, then its head."""
    key = doc_key(address)
    delta = postings.term_counts(rows, chunk_sign=-int(counted), posting_sign=-1)
    token = postings.dedup_token(ns.org_id, ns.ns_id, key, version, f"end@{head_version}")
    await store.insert_term_counts(c, delta, token)
    await head(c, ns, key, version, head_version=head_version, state=state)


async def term_df(c: ch.ContentShardClient, ns: Ns) -> dict[tuple[int, int], tuple[int, int]]:
    """The namespace's summed `term_df` rows that are not zero, by (term, bucket)."""
    rows = await c.query_all(
        "SELECT term, bucket, sum(chunks) AS c, sum(postings) AS p FROM term_df "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY term, bucket "
        "HAVING c != 0 OR p != 0",
        {"org_id": ns.org_id, "ns_id": ns.ns_id},
    )
    return {(int(r["term"]), int(r["bucket"])): (int(r["c"]), int(r["p"])) for r in rows}


def expected(
    *versions: tuple[Sequence[Posting], bool],
) -> dict[tuple[int, int], tuple[int, int]]:
    """The `term_df` that live versions' postings give, by (term, bucket), each version with
    whether it counts (`write`'s `counted`)."""
    chunks: Counter[tuple[int, int]] = Counter()
    found: Counter[tuple[int, int]] = Counter()
    for rows, counted in versions:
        for r in postings.term_counts(rows, chunk_sign=int(counted), posting_sign=1):
            chunks[r.term, r.bucket] += r.chunks
            found[r.term, r.bucket] += r.postings
    keys = {k for k in chunks.keys() | found.keys() if chunks[k] or found[k]}
    return {k: (chunks[k], found[k]) for k in keys}
