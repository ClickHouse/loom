"""The shard statements of legal holds on content namespaces
(docs/architecture/legal-holds.md#holds-on-content-shards; the SQL is
`server.knowledge.domain.content_holds`'s): the source keys a hold keeps, the `held_keys`
rows a document target lacks and their read-back, the holds that name a document, the hold
rule's `erased` heads, the waiting `hold_waits` rows with their erasure's scope, the
decision keys a wait written again keeps, and the done rows the release leg writes. The
writer writes the `held_keys` rows and the waits (`content_batch.Op.CARRY`), so they reach
the batch log a restore replays. Each goes through the client its caller resolved, the
writer's for every write and every read a step decides by, which sends it under the
decision settings. ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

import base64
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from server.core import ch, ch_params, pg
from server.core.content_directory import Entry
from server.knowledge.domain import content_holds as domain
from server.knowledge.domain import content_seal
from server.knowledge.domain.content_holds import ShardHolds
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.store import hold_keys, vector_codes
from server.knowledge.store.content_postings import DOC_KEY8
from server.knowledge.store.legal_holds import hold_owners

WAITS: Final = "/* content:hold_waits */"

_WAIT_KEY = "Tuple(UInt32, UUID, FixedString(16))"
# The waiting rows of the namespace past the key `after` and up to the key `upto`, each
# one's newest row: a done row outranks its wait. The shard compares the keys: it orders a
# UUID by its second half first, which a comparison in Python does not.
_WAITING = (
    f"{WAITS} SELECT hold, erasure, hex(doc_key) AS doc_key_hex, user_id, scope_type, versions, "
    "decision_keys FROM hold_waits FINAL "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND done = 0 "
    f"AND (hold, erasure, doc_key) > {{after:{_WAIT_KEY}}} "
    f"AND (hold, erasure, doc_key) <= {{upto:{_WAIT_KEY}}} "
    "ORDER BY hold, erasure, doc_key LIMIT {limit:UInt32}"
)
# Those of the documents with a row of the erasure that still waits, whatever its scope:
# the table keeps one row per (hold, erasure, document), the newest step's, as the cell's
# `erasure_hold_waits` does.
_WAITED = (
    f"{WAITS} SELECT DISTINCT hex(doc_key) AS doc_key_hex FROM hold_waits FINAL "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND erasure = {erasure:UUID} "
    "AND doc_key IN {doc_keys:Array(FixedString(16))} AND done = 0"
)
# The decision keys of the erasure's rows of the documents, done or waiting, of any scope:
# a wait written again keeps them.
_DECISION_KEYS = (
    f"{WAITS} SELECT hold, hex(doc_key) AS doc_key_hex, decision_keys FROM hold_waits FINAL "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND erasure = {erasure:UUID} "
    "AND doc_key IN {doc_keys:Array(FixedString(16))} AND notEmpty(decision_keys)"
)
# Those of the erasures with a wait still waiting in one of the org's namespaces, of a scope
# that keeps its erasure waiting.
_ERASURES_WAITING = (
    f"{WAITS} SELECT DISTINCT erasure FROM hold_waits FINAL "
    "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns_ids:Array(UInt64)} "
    "AND erasure IN {erasures:Array(UUID)} AND done = 0 "
    "AND scope_type NOT IN {apart:Array(String)}"
)
# Of the erasures' waits in the org's namespaces, of the scopes of `scopes` or of every other
# one (`within`): one row a document, with whether one of its rows still waits and the holds
# those rows name. Each keeps the documents the shard owns where `{mine}` says so.
_ERASURE_WAITS = (
    f"{WAITS} SELECT ns_id, erasure, hex(doc_key) AS doc_key_hex, max(done = 0) AS waiting, "
    "arraySort(groupUniqArrayIf(hold, done = 0)) AS holds FROM hold_waits FINAL "
    "WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns_ids:Array(UInt64)}} "
    "AND erasure IN {{erasures:Array(UUID)}} "
    "AND (scope_type IN {{scopes:Array(String)}}) = {{within:Bool}}{mine} "
    "GROUP BY ns_id, erasure, doc_key"
)
# The waits still waiting in the namespaces, of any scope: one row a hold, erasure and
# document.
_HOLDS_WAITING = (
    f"{WAITS} SELECT ns_id, hold, erasure, hex(doc_key) AS doc_key_hex FROM hold_waits FINAL "
    "WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns_ids:Array(UInt64)}} AND done = 0{mine}"
)
# The documents of the namespaces whose every wait of the erasure, of the scopes of
# `scopes`, is done: those whose hold's release ran.
_RELEASED = (
    f"{WAITS} SELECT ns_id, hex(doc_key) AS doc_key_hex FROM hold_waits FINAL "
    "WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns_ids:Array(UInt64)}} "
    "AND erasure = {{erasure:UUID}} AND scope_type IN {{scopes:Array(String)}}{mine} "
    "GROUP BY ns_id, doc_key HAVING min(done) = 1"
)
# Before every wait's key, and the last key a wait can have.
WAIT_START: Final = (0, UUID(int=0), bytes(16))
WAIT_END: Final = (2**32 - 1, UUID(int=2**128 - 1), b"\xff" * 16)

# The namespaces with a waiting row on the shard, each with the count of its waiting rows
# and the key of one of them, which `salt` picks.
_WAITING_NAMESPACES = (
    f"{WAITS} SELECT org_id, ns_id, any(org) AS org, count() AS waits, "
    "argMin(hold, pick) AS hold, argMin(erasure, pick) AS erasure, "
    "hex(argMin(doc_key, pick)) AS doc_key_hex FROM ("
    "SELECT org_id, ns_id, org, hold, erasure, doc_key, "
    "cityHash64(hold, erasure, doc_key, {salt:UInt64}) AS pick "
    "FROM hold_waits FINAL WHERE done = 0) GROUP BY org_id, ns_id ORDER BY org_id, ns_id"
)

_DONE_KEY = "Tuple(UInt64, UInt64, UInt32, UUID, FixedString(16))"
# The keys past `after` whose newest row is done and was written before `before`.
_DONE = (
    f"{WAITS} SELECT org_id, ns_id, hold, erasure, hex(doc_key) AS doc_key_hex "
    "FROM hold_waits FINAL WHERE done = 1 AND ins_time < {before:DateTime64(3)} "
    f"AND (org_id, ns_id, hold, erasure, doc_key) > {{after:{_DONE_KEY}}} "
    "ORDER BY org_id, ns_id, hold, erasure, doc_key LIMIT {limit:UInt32}"
)
# Every row of the keys given written before `before`: a wait written again since stays.
_FORGET_DONE = (
    "/* content:hold_waits_done */ DELETE FROM hold_waits WHERE ins_time < {before:DateTime64(3)} "
    f"AND (org_id, ns_id, hold, erasure, doc_key) IN {{keys:Array({_DONE_KEY})}}"
)


@dataclass(frozen=True)
class Lacking:
    """A version a document target names whose `held_keys` row of `hold_no` is not on the
    shard, with its document's address and the key its newest head records."""

    doc_key: bytes
    content_version: int
    source_uri: str
    source_id: UUID
    key_no: int
    wrapped_key: bytes
    hold_no: int


@dataclass(frozen=True)
class Waiting:
    """A `hold_waits` row not done: the erasure `erasure` of scope `scope_type` skipped
    `doc_key` under `hold`; a user erasure's for the user `user_id`, another's for the
    versions `versions`, and a speaker erasure's with the decisions `decision_keys` its
    release purges."""

    hold: int
    erasure: UUID
    doc_key: bytes
    user_id: str
    scope_type: str
    versions: tuple[int, ...]
    decision_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class ErasureWait:
    """A document of the namespace `ns_id` the erasure `erasure` waited on: still waiting,
    on rows naming the holds `holds`, or done."""

    ns_id: int
    erasure: UUID
    doc_key: bytes
    waiting: bool
    holds: tuple[int, ...]


@dataclass(frozen=True)
class WaitingNamespace:
    """A namespace with `count` waiting rows on a shard, and the key (hold, erasure, doc_key)
    of one of them, `drawn` at random."""

    org_id: int
    ns_id: int
    org: str
    count: int
    drawn: tuple[int, UUID, bytes]


def _ids(org_id: int, ns_id: int) -> dict[str, Any]:
    return {"org_id": org_id, "ns_id": ns_id}


async def source_keys(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    holds: ShardHolds,
    bucket: int,
    writer_buckets: int,
) -> list[tuple[UUID, int, int]]:
    """(source_id, key_no, hold_no) of each source key that seals a version of writer
    bucket `bucket` of `writer_buckets` that a source or repository target of `holds`
    names, on the shard behind `c`. The document targets change none of its rows, so it
    binds none."""
    if not holds.key_holds:
        return []
    targets = replace(holds, docs=()).bound()
    bounds = domain.bucket_params(bucket, writer_buckets)
    params = {**_ids(org_id, ns_id), **targets.params, **bounds}
    rows = await c.query_all(domain.source_keys_sql(targets), params)
    return [(r["source_id"], int(r["key_no"]), int(r["hold_no"])) for r in rows]


async def lacking(
    c: ch.ContentShardClient, org_id: int, ns_id: int, holds: ShardHolds
) -> list[Lacking]:
    """Each version a document target of `holds` names whose `held_keys` row of that hold is
    not on the shard behind `c`, read a part of the document targets at a time. A part binds
    its own targets alone: the rows it reads are its documents' versions under the holds
    that name them by those targets, so the source and repository targets change none."""
    found: list[Lacking] = []
    for part in ch_params.chunks(holds.docs):
        targets = ShardHolds(docs=tuple(part)).bound()
        keys = sorted({k for k, _ in part})
        params = {**_ids(org_id, ns_id), **targets.params, "doc_keys": keys}
        for r in await c.query_all(domain.lacking_sql(targets), params):
            found.append(
                Lacking(
                    bytes.fromhex(str(r["doc_key_hex"])),
                    int(r["content_version"]),
                    str(r["source_uri"]),
                    r["source_id"],
                    int(r["key_no"]),
                    base64.b64decode(str(r["wrapped_key_base64"])),
                    int(r["hold_no"]),
                )
            )
    return found


async def held_keys(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    versions: Iterable[tuple[bytes, int]],
    holds: Iterable[int],
) -> dict[tuple[bytes, int], dict[int, bytes]]:
    """The `held_keys` rows of `versions` of the holds `holds` on the shard behind `c`: each
    version's wrapped document key by hold."""
    wanted, numbers = sorted(set(versions)), sorted(set(holds))
    found: dict[tuple[bytes, int], dict[int, bytes]] = {}
    if not wanted or not numbers:
        return found
    for part in ch_params.chunks(wanted):
        params = {**_ids(org_id, ns_id), "versions": list(part), "holds": numbers}
        for r in await c.query_all(domain.HELD_KEYS_READ, params):
            version = (bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"]))
            wrapped = base64.b64decode(str(r["wrapped_key_base64"]))
            found.setdefault(version, {})[int(r["hold_no"])] = wrapped
    return found


async def named(
    c: ch.ContentShardClient, org_id: int, ns_id: int, holds: ShardHolds, doc_keys: Iterable[bytes]
) -> dict[bytes, tuple[int, ...]]:
    """The numbers of the holds of `holds` that name each of `doc_keys` that one names."""
    found: dict[bytes, tuple[int, ...]] = {}
    wanted = sorted(set(doc_keys))
    if holds.empty() or not wanted:
        return found
    for part in ch_params.chunks(wanted):
        targets = holds.of_docs(set(part)).bound()
        params = {**_ids(org_id, ns_id), **targets.params, "doc_keys": part}
        for r in await c.query_all(domain.named_read_sql(targets), params):
            numbers = {int(h) for h in (*r["by_key"], *r["by_doc"])}
            found[bytes.fromhex(str(r["doc_key_hex"]))] = tuple(sorted(numbers))
    return found


async def apply_rule(c: ch.ContentShardClient, sql: str, params: Mapping[str, Any]) -> int:
    """The hold rule over one writer bucket (`content_holds.rule_statement` with the
    bucket's `bucket_params`): the `erased` heads written. Its retry selects again what a
    cut attempt left, so it goes without a deduplication token."""
    return await c.execute(sql, dict(params), form_params=True, dedup=False)


async def insert_waits(c: ch.ContentShardClient, rows: Sequence[Mapping[str, Any]]) -> None:
    """`hold_waits` done rows, each outranking its wait."""
    if rows:
        await c.insert("hold_waits", [dict(r) for r in rows])


async def waiting(
    c: ch.ContentShardClient,
    org_id: int,
    ns_id: int,
    limit: int,
    *,
    after: tuple[int, UUID, bytes],
    upto: tuple[int, UUID, bytes],
) -> list[Waiting]:
    """Up to `limit` waiting rows of the namespace on the shard behind `c`, in key order
    past `after` and up to `upto` (hold, erasure, doc_key)."""
    params = {**_ids(org_id, ns_id), "limit": limit, "after": after, "upto": upto}
    rows = await c.query_all(_WAITING, params)
    return [
        Waiting(
            int(r["hold"]),
            _uuid(r["erasure"]),
            bytes.fromhex(str(r["doc_key_hex"])),
            str(r["user_id"]),
            str(r["scope_type"]),
            tuple(int(v) for v in r["versions"]),
            tuple(str(k) for k in r["decision_keys"]),
        )
        for r in rows
    ]


async def waited(
    c: ch.ContentShardClient, org_id: int, ns_id: int, erasure: UUID, doc_keys: Collection[bytes]
) -> set[bytes]:
    """Those of `doc_keys` with a row of `erasure`, of any scope, still waiting on the shard
    behind `c`."""
    found: set[bytes] = set()
    for part in ch_params.chunks(sorted(set(doc_keys))):
        params = {**_ids(org_id, ns_id), "erasure": erasure, "doc_keys": part}
        rows = await c.query_all(_WAITED, params)
        found |= {bytes.fromhex(str(r["doc_key_hex"])) for r in rows}
    return found


async def decision_keys(
    c: ch.ContentShardClient, org_id: int, ns_id: int, erasure: UUID, doc_keys: Collection[bytes]
) -> dict[tuple[int, bytes], tuple[str, ...]]:
    """The decision keys each row of `erasure` of `doc_keys` holds on the shard behind `c`,
    by (hold, doc_key); a row with none is absent."""
    found: dict[tuple[int, bytes], tuple[str, ...]] = {}
    for part in ch_params.chunks(sorted(set(doc_keys))):
        params = {**_ids(org_id, ns_id), "erasure": erasure, "doc_keys": part}
        for r in await c.query_all(_DECISION_KEYS, params):
            key = (int(r["hold"]), bytes.fromhex(str(r["doc_key_hex"])))
            found[key] = tuple(str(k) for k in r["decision_keys"])
    return found


async def erasures_waiting(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Collection[int],
    erasures: Collection[UUID],
    *,
    apart: Collection[str],
) -> set[UUID]:
    """Those of `erasures` with a row still waiting in one of the namespaces `ns_ids` on the
    shard behind `c`, of any scope but those of `apart`."""
    if not ns_ids or not erasures:
        return set()
    params = {
        "org_id": org_id,
        "ns_ids": sorted(ns_ids),
        "erasures": sorted(erasures),
        "apart": sorted(apart),
    }
    return {_uuid(r["erasure"]) for r in await c.query_all(_ERASURES_WAITING, params)}


async def erasure_waits(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Collection[int],
    erasures: Collection[UUID],
    *,
    scopes: Collection[str],
    within: bool,
    owned: Mapping[int, tuple[int, int]],
) -> list[ErasureWait]:
    """Each document the erasures `erasures` waited on in the namespaces `ns_ids` on the
    shard behind `c`, of those the shard owns where `owned` names the namespace
    (`vector_codes.owned_term`), whatever its state: of the scopes of `scopes`, or `within`
    false of every other one."""
    if not ns_ids or not erasures:
        return []
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns_ids": sorted(ns_ids),
        "erasures": sorted(erasures),
        "scopes": sorted(scopes),
        "within": within,
    }
    mine = vector_codes.owned_term(params, owned, DOC_KEY8.format("doc_key"))
    return [
        ErasureWait(
            int(r["ns_id"]),
            _uuid(r["erasure"]),
            bytes.fromhex(str(r["doc_key_hex"])),
            bool(r["waiting"]),
            tuple(int(h) for h in r["holds"]),
        )
        for r in await c.query_all(_ERASURE_WAITS.format(mine=mine), params)
    ]


async def holds_waiting(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Collection[int],
    owned: Mapping[int, tuple[int, int]],
) -> list[tuple[int, int, UUID, bytes]]:
    """(ns_id, hold, erasure, doc_key) of each row still waiting in the namespaces `ns_ids`
    on the shard behind `c`, of the documents the shard owns where `owned` names the
    namespace: the documents each hold keeps from each erasure."""
    if not ns_ids:
        return []
    params: dict[str, Any] = {"org_id": org_id, "ns_ids": sorted(ns_ids)}
    mine = vector_codes.owned_term(params, owned, DOC_KEY8.format("doc_key"))
    return [
        (int(r["ns_id"]), int(r["hold"]), _uuid(r["erasure"]), bytes.fromhex(str(r["doc_key_hex"])))
        for r in await c.query_all(_HOLDS_WAITING.format(mine=mine), params)
    ]


async def released(
    c: ch.ContentShardClient,
    org_id: int,
    ns_ids: Collection[int],
    erasure: UUID,
    scopes: Collection[str],
    owned: Mapping[int, tuple[int, int]],
) -> list[tuple[int, bytes]]:
    """(ns_id, doc_key) of each document of the namespaces `ns_ids` on the shard behind `c`
    with a wait of `erasure` of one of `scopes`, every one done, of those the shard owns
    where `owned` names the namespace."""
    if not ns_ids:
        return []
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns_ids": sorted(ns_ids),
        "erasure": erasure,
        "scopes": sorted(scopes),
    }
    mine = vector_codes.owned_term(params, owned, DOC_KEY8.format("doc_key"))
    return [
        (int(r["ns_id"]), bytes.fromhex(str(r["doc_key_hex"])))
        for r in await c.query_all(_RELEASED.format(mine=mine), params)
    ]


async def waiting_namespaces(c: ch.ContentShardClient, salt: int) -> list[WaitingNamespace]:
    """Each namespace with a waiting row on the shard behind `c`, in (org_id, ns_id) order,
    with the key of one of its waiting rows, which `salt` (below 2^64) picks: another
    `salt` draws another."""
    rows = await c.query_all(_WAITING_NAMESPACES, {"salt": salt})
    return [
        WaitingNamespace(
            int(r["org_id"]),
            int(r["ns_id"]),
            str(r["org"]),
            int(r["waits"]),
            (int(r["hold"]), _uuid(r["erasure"]), bytes.fromhex(str(r["doc_key_hex"]))),
        )
        for r in rows
    ]


async def forget_done(c: ch.ContentShardClient, before: datetime, page: int) -> int:
    """Delete every row of each wait whose done row was written before `before`, `page`
    keys a read: the keys deleted. A wait written again since keeps its rows."""
    after: tuple[Any, ...] = (0, 0, 0, UUID(int=0), bytes(16))
    forgotten = 0
    while True:
        rows = await c.query_all(_DONE, {"before": before, "after": after, "limit": page})
        keys = [
            (
                int(r["org_id"]),
                int(r["ns_id"]),
                int(r["hold"]),
                _uuid(r["erasure"]),
                bytes.fromhex(str(r["doc_key_hex"])),
            )
            for r in rows
        ]
        for part in ch_params.chunks(keys):
            await c.execute(_FORGET_DONE, {"before": before, "keys": part})
        forgotten += len(keys)
        if len(keys) < page:
            return forgotten
        after = keys[-1]


def _uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


async def held_document_keys(
    entry: Entry, c: ch.ContentShardClient, versions: Collection[tuple[bytes, int]]
) -> dict[tuple[bytes, int], DocumentKey]:
    """The document key of each of `versions` (doc_key, content_version) of `entry` on the
    shard behind `c` that an active hold keeps in a `held_keys` row, unwrapped under the
    hold's key: how a read, a writer or the embedding drain opens a version a document hold
    keeps once its source key is gone. It sends one `held_keys` statement a part of
    `versions` (`ch_params.chunks`); when any rows come back, it reads a mirror's hold owner
    (`hold_owners`) and then the hold keys in one Postgres statement."""
    rows: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(versions))):
        params = {**_ids(entry.org_id, entry.ns_id), "versions": part}
        rows.extend(await c.query_all(domain.HELD_KEYS_ANY, params))
    if not rows:
        return {}
    owner = (await hold_owners(entry.org, [entry.namespace])).get(entry.namespace, entry.namespace)
    async with pg.connection() as conn:
        keys = await hold_keys.unwrapped(conn, entry.org, owner, {int(r["hold_no"]) for r in rows})
    opened: dict[tuple[bytes, int], DocumentKey] = {}
    for r in sorted(rows, key=lambda r: int(r["hold_no"])):
        version = (bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"]))
        key = keys.get(int(r["hold_no"]))
        if key is not None and version not in opened:
            wrapped = base64.b64decode(str(r["wrapped_key_base64"]))
            opened[version] = content_seal.unwrap(content_seal.hold_wrap_key(key), wrapped)
    return opened
