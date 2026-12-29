"""Where the content shards stand, for the operator
(docs/architecture/content-directory.md#dedicated-shards): each shard's load as placement
reads it (`content_load`), and each org whose chunks pass a tenth of a shard's
(`content_shard_chunks`) while it holds chunks on pooled shards. Such an org takes dedicated
shards (`loom content shard add --dedicated --org <org>`), where its new namespaces then
start. `loom content status` prints it all, and `loom doctor` warns of those orgs. Chunks
are the `metering` rows the worker writes once an hour, so a status is as old as each
shard's newest metered hour. Postgres authority only.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Final

from server.core import content_directory, content_load
from server.core.content_directory import REPLACED, Shard
from server.knowledge.store import content_metering as store
from server.settings import settings

log = logging.getLogger(__name__)

WARN: Final = "WARN"
_PROBE_S: Final = 10.0  # not a setting: a bound on one diagnostic read, not on serving


@dataclass(frozen=True)
class ShardStatus:
    """A registered shard, and its newest totals; None for a shard that did not answer."""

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
    """An org's chunks over the shards that answered, and how many of them pooled shards
    hold."""

    org: str
    chunks: int
    pooled_chunks: int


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


def due(chunks: Mapping[int, Mapping[str, int]], pooled: Sequence[int]) -> list[OrgChunks]:
    """The orgs past `dedicated_chunks()` with chunks on a `pooled` shard, from each shard's
    chunks by org (`chunks`), the most chunks first."""
    total: dict[str, int] = {}
    on_pooled: dict[str, int] = {}
    for shard, by_org in chunks.items():
        for org, n in by_org.items():
            total[org] = total.get(org, 0) + n
            if shard in pooled:
                on_pooled[org] = on_pooled.get(org, 0) + n
    past = dedicated_chunks()
    found = [
        OrgChunks(org, n, on_pooled[org])
        for org, n in total.items()
        if n > past and on_pooled.get(org, 0) > 0
    ]
    return sorted(found, key=lambda o: (-o.chunks, o.org))


async def _read(shard: Shard) -> tuple[content_load.Load, dict[str, int]]:
    """The shard's newest totals and each org's chunks there, on its writer service, which
    the metering worker writes them on."""
    async with asyncio.timeout(_PROBE_S):
        c = await content_directory.writer_client(shard.shard)
        return await content_load.read(c), await store.org_chunks(c)


async def status() -> Status:
    """Every shard no restore replaced, each read side by side for at most `_PROBE_S`."""
    registry = await content_directory.registry()
    shards = [s for _, s in sorted(registry.shards.items()) if s.state != REPLACED]
    found = await asyncio.gather(*(_read(s) for s in shards), return_exceptions=True)
    rows: list[ShardStatus] = []
    chunks: dict[int, dict[str, int]] = {}
    unread: list[int] = []
    for shard, read in zip(shards, found, strict=True):
        load = None
        if isinstance(read, BaseException):
            log.info("content capacity: shard %d not read: %r", shard.shard, read)
            unread.append(shard.shard)
        else:
            load, chunks[shard.shard] = read
        rows.append(
            ShardStatus(
                shard.shard,
                shard.kind,
                shard.org,
                shard.warehouse,
                shard.database,
                shard.state,
                shard.target_bytes,
                load,
            )
        )
    pooled = [s.shard for s in shards if s.kind == "pooled"]
    return Status(rows, dedicated_chunks(), due(chunks, pooled), unread)


async def findings() -> list[tuple[str, str]]:
    """What `loom doctor` warns of, each as (WARN, text): each org past `dedicated_chunks()`
    with chunks on pooled shards, and the shards that did not answer."""
    found = await status()
    lines = [
        (
            WARN,
            f"org {o.org} holds {o.chunks} chunks, past a tenth of a shard's "
            f"({found.dedicated_chunks}), {o.pooled_chunks} of them on pooled shards: it "
            f"takes dedicated shards (`loom content shard add --dedicated --org {o.org}`), "
            "where its new namespaces start",
        )
        for o in found.due
    ]
    if found.unread:
        unread = ", ".join(str(s) for s in found.unread)
        lines.append(
            (WARN, f"content shards {unread} did not answer: their chunks are not counted")
        )
    return lines
