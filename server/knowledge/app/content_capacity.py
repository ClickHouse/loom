"""Where the content shards stand, for the operator
(docs/architecture/content-directory.md#dedicated-shards): each shard's load as placement
reads it (`content_directory.loads`), and each org whose chunks pass a tenth of a shard's
(`content_shard_chunks`) while it holds chunks on pooled shards. Such an org takes dedicated
shards (`loom content shard add --dedicated --org <org>`), where its new namespaces then
start. It names each namespace that holds more chunks on one shard than a shard holds,
which spreads over shards by a split (`loom content move --buckets`,
docs/architecture/content-shards.md#a-namespace-larger-than-a-shard). It also names each
set placement draws from, the pooled shards or one org's dedicated ones, when no shard of
it that placement reads is under its target size: placement then takes one past it, so the
set needs another shard. And it names each active shard whose totals trail the newest in
its set by more than an hour, which placement leaves out until the metering worker records
it again. It lists each shard that did not answer, whose chunks are in no org's count.
`loom content status` prints it all, and `loom doctor` warns of those orgs that have no
dedicated shard yet, of those namespaces, of those sets and of both kinds of shard. Loads
and chunks are what the metering worker last wrote, once an hour, so a status is as old as
each shard's newest metered hour. Postgres authority only.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Final

from server.core import content_directory, content_load
from server.core.content_directory import REPLACED, Shard
from server.knowledge.store import content_metering as store
from server.settings import settings

log = logging.getLogger(__name__)

_PROBE_S: Final = 10.0  # not a setting: a bound on one diagnostic read, not on serving
WARN: Final = "WARN"  # the grade of every doctor finding here


@dataclass(frozen=True)
class ShardStatus:
    """A registered shard, and its newest totals; None for a shard never metered."""

    shard: int
    kind: str
    org: str
    warehouse: str
    database: str
    state: str
    target_bytes: int
    load: content_load.Load | None


@dataclass(frozen=True)
class OrgChunks:
    """An org's chunks over the shards that answered, how many of them pooled shards hold,
    and the active dedicated shards it has."""

    org: str
    chunks: int
    pooled_chunks: int
    dedicated_shards: int = 0


@dataclass(frozen=True)
class NamespaceChunks:
    """A namespace's chunks on one shard."""

    org: str
    namespace: str
    shard: int
    chunks: int


@dataclass(frozen=True)
class Status:
    """Every shard no restore replaced, the chunks past which an org takes dedicated
    shards, the orgs past them, the most chunks first, the namespaces that hold more
    chunks on one shard than a shard holds (`content_shard_chunks`), the most first,
    whether the pooled shards are full, the orgs whose dedicated shards are full, the
    shards that placement leaves out as `stale`, and the shards that did not answer."""

    shards: list[ShardStatus]
    dedicated_chunks: int
    due: list[OrgChunks]
    spread: list[NamespaceChunks]
    pooled_full: bool
    full: list[str]
    stale: list[int]
    unread: list[int]

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def dedicated_chunks() -> int:
    """The chunks past which an org takes dedicated shards: a tenth of a shard's."""
    return settings.content_shard_chunks // 10


def due(chunks: Mapping[int, Mapping[str, int]], shards: Sequence[Shard]) -> list[OrgChunks]:
    """The orgs past `dedicated_chunks()` with chunks on a pooled shard of `shards`, from
    each shard's chunks by org (`chunks`), with the active dedicated shards each has, the
    most chunks first."""
    pooled = {s.shard for s in shards if s.kind == "pooled"}
    dedicated = Counter(s.org for s in shards if s.kind == "dedicated" and s.state == "active")
    total: Counter[str] = Counter()
    on_pooled: Counter[str] = Counter()
    for shard, by_org in chunks.items():
        total.update(by_org)
        if shard in pooled:
            on_pooled.update(by_org)
    past = dedicated_chunks()
    found = [
        OrgChunks(org, n, on_pooled[org], dedicated[org])
        for org, n in total.items()
        if n > past and on_pooled[org] > 0
    ]
    return sorted(found, key=lambda o: (-o.chunks, o.org))


def spread(chunks: Mapping[int, Mapping[tuple[str, str], int]]) -> list[NamespaceChunks]:
    """The namespaces that hold more chunks on one shard than a shard holds, from each
    shard's chunks by (org, namespace), the most first: each spreads over shards by a
    split."""
    past = settings.content_shard_chunks
    found = [
        NamespaceChunks(org, namespace, shard, n)
        for shard, by_namespace in chunks.items()
        for (org, namespace), n in by_namespace.items()
        if n > past
    ]
    return sorted(found, key=lambda c: (-c.chunks, c.org, c.namespace, c.shard))


def _sets(shards: Sequence[ShardStatus]) -> dict[str, list[content_load.Candidate[int]]]:
    """The active shards by the set placement draws from: an org's dedicated shards under
    its org, the pooled ones under ''."""
    sets: dict[str, list[content_load.Candidate[int]]] = {}
    for s in shards:
        if s.state == "active":
            sets.setdefault(s.org, []).append((s.shard, s.target_bytes, s.load))
    return sets


def full(shards: Sequence[ShardStatus]) -> list[str]:
    """The sets of `_sets` whose `content_load.current` shards, those placement draws from,
    have no `content_load.room`: placement then takes one past its target size."""
    return sorted(
        org
        for org, found in _sets(shards).items()
        if not content_load.room(content_load.current(found))
    )


def stale(shards: Sequence[ShardStatus]) -> list[int]:
    """The active shards placement leaves out: their totals trail the newest in their set
    by more than an hour (`content_load.current`)."""
    left: list[int] = []
    for found in _sets(shards).values():
        kept = {shard for shard, _, _ in content_load.current(found)}
        left += [shard for shard, _, _ in found if shard not in kept]
    return sorted(left)


async def _namespace_chunks(shard: Shard) -> dict[tuple[str, str], int]:
    """Each namespace's chunks on the shard, by (org, namespace), on its writer service,
    which the metering worker writes them on."""
    async with asyncio.timeout(_PROBE_S):
        return await store.namespace_chunks(await content_directory.writer_client(shard.shard))


async def status() -> Status:
    """Every shard no restore replaced, with the totals recorded on its row, and each
    namespace's chunks on it, read side by side for at most `_PROBE_S`."""
    registry = await content_directory.registry()
    loads = await content_directory.loads()
    shards = [s for _, s in sorted(registry.shards.items()) if s.state != REPLACED]
    found = await asyncio.gather(*(_namespace_chunks(s) for s in shards), return_exceptions=True)
    chunks: dict[int, dict[tuple[str, str], int]] = {}
    by_org: dict[int, Counter[str]] = {}
    unread: list[int] = []
    for shard, read in zip(shards, found, strict=True):
        if isinstance(read, BaseException):
            log.info("content capacity: shard %d not read: %r", shard.shard, read)
            unread.append(shard.shard)
            continue
        chunks[shard.shard] = read
        by_org[shard.shard] = Counter()
        for (org, _), n in read.items():
            by_org[shard.shard][org] += n
    rows = [
        ShardStatus(
            s.shard,
            s.kind,
            s.org,
            s.warehouse,
            s.database,
            s.state,
            s.target_bytes,
            loads.get(s.shard),
        )
        for s in shards
    ]
    full_sets = full(rows)
    return Status(
        shards=rows,
        dedicated_chunks=dedicated_chunks(),
        due=due(by_org, shards),
        spread=spread(chunks),
        pooled_full="" in full_sets,
        full=[org for org in full_sets if org],
        stale=stale(rows),
        unread=unread,
    )


async def findings() -> list[tuple[str, str]]:
    """What `loom doctor` warns of, as (WARN, text) pairs: each org past
    `dedicated_chunks()` with chunks on pooled shards and no dedicated shard yet, each
    namespace past a shard's chunks on one shard, the pooled shards or an org's dedicated
    ones when no shard of the set that placement draws from is under its target size, the
    shards that placement leaves out as stale, and the shards that did not answer. An org
    with dedicated shards is left out of the first: its new namespaces start there, and
    `loom content status` names its chunks still on pooled shards."""
    found = await status()
    lines = [
        f"org {o.org} holds {o.chunks} chunks, past a tenth of a shard's "
        f"({found.dedicated_chunks}), {o.pooled_chunks} of them on pooled shards: it takes "
        f"dedicated shards (`loom content shard add --dedicated --org {o.org}`), where its "
        "new namespaces start"
        for o in found.due
        if not o.dedicated_shards
    ]
    lines += [
        f"namespace {c.org}/{c.namespace} holds {c.chunks} chunks on shard {c.shard}, more "
        f"than a shard holds ({settings.content_shard_chunks}): spread it over shards "
        f"(`loom content move --namespace {c.org}/{c.namespace} --buckets <first>-<last>`)"
        for c in found.spread
    ]
    if found.pooled_full:
        lines.append(
            "no pooled shard that placement draws from is under its target size, so new "
            "namespaces start on shards past theirs: add one (`loom content shard add`)"
        )
    lines += [
        f"none of the dedicated shards of org {org} that placement draws from is under its "
        "target size, so its new namespaces start on shards past theirs: add one "
        f"(`loom content shard add --dedicated --org {org}`)"
        for org in found.full
    ]
    hours = {s.shard: s.load.hour for s in found.shards if s.load is not None}
    lines += [
        f"content shard {shard}'s totals are from {hours[shard]:%Y-%m-%d %H:%M %Z}, more "
        "than an hour behind the newest in its set: placement leaves it out until the "
        "metering worker records it again"
        for shard in found.stale
    ]
    if found.unread:
        unread = ", ".join(str(s) for s in found.unread)
        lines.append(f"content shards {unread} did not answer: their chunks are not counted")
    return [(WARN, line) for line in lines]
