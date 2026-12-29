"""Where the content shards stand, for the operator
(docs/architecture/content-directory.md#dedicated-shards): each shard's load as placement
reads it (`content_directory.loads`), and each org whose chunks pass a tenth of a shard's
(`content_shard_chunks`) while it holds chunks on pooled shards. Such an org takes dedicated
shards (`loom content shard add --dedicated --org <org>`), where its new namespaces then
start. `loom content status` prints it all, and `loom doctor` warns of those orgs that have
no dedicated shard yet. Loads and chunks are what the metering worker last wrote, once an
hour, so a status is as old as each shard's newest metered hour. Postgres authority only.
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
class Status:
    """Every shard no restore replaced, the chunks past which an org takes dedicated
    shards, the orgs past them, the most chunks first, and the shards that did not
    answer."""

    shards: list[ShardStatus]
    dedicated_chunks: int
    due: list[OrgChunks]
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


async def _org_chunks(shard: Shard) -> dict[str, int]:
    """Each org's chunks on the shard, on its writer service, which the metering worker
    writes them on."""
    async with asyncio.timeout(_PROBE_S):
        return await store.org_chunks(await content_directory.writer_client(shard.shard))


async def status() -> Status:
    """Every shard no restore replaced, with the totals recorded on its row, and each org's
    chunks on it, read side by side for at most `_PROBE_S`."""
    registry = await content_directory.registry()
    loads = await content_directory.loads()
    shards = [s for _, s in sorted(registry.shards.items()) if s.state != REPLACED]
    found = await asyncio.gather(*(_org_chunks(s) for s in shards), return_exceptions=True)
    chunks: dict[int, dict[str, int]] = {}
    unread: list[int] = []
    for shard, read in zip(shards, found, strict=True):
        if isinstance(read, BaseException):
            log.info("content capacity: shard %d not read: %r", shard.shard, read)
            unread.append(shard.shard)
        else:
            chunks[shard.shard] = read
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
    return Status(rows, dedicated_chunks(), due(chunks, shards), unread)


async def findings() -> list[str]:
    """What `loom doctor` warns of: each org past `dedicated_chunks()` with chunks on pooled
    shards and no dedicated shard yet, and the shards that did not answer. An org with
    dedicated shards is left out: its new namespaces start there, and `loom content status`
    names its chunks still on pooled shards."""
    found = await status()
    lines = [
        f"org {o.org} holds {o.chunks} chunks, past a tenth of a shard's "
        f"({found.dedicated_chunks}), {o.pooled_chunks} of them on pooled shards: it takes "
        f"dedicated shards (`loom content shard add --dedicated --org {o.org}`), where its "
        "new namespaces start"
        for o in found.due
        if not o.dedicated_shards
    ]
    if found.unread:
        unread = ", ".join(str(s) for s in found.unread)
        lines.append(f"content shards {unread} did not answer: their chunks are not counted")
    return lines
