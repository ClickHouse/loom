"""The cursor step of `list_changes` that reads through the sync engine: turns of the
engine over a recorded epoch against a Loom held in memory (`fake_loom`). The harness,
which the readers reach, imports no engine, so the engine's side hands it this step
(`STEPS`): the turn's qualification and the `qualify` command."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from .. import sync
from ..sync_binding import SyncBinding
from ..sync_types import SourceReader
from .criteria import Bench, Check, ids_of, walk
from .fake_loom import MemoryLoom
from .fixtures import IDS_MAX
from .harness import Subject
from .spec import Word


@dataclass(frozen=True, slots=True)
class _Replayed:
    """`SyncBackend` whose every binding reads one epoch of the recording."""

    bench: Bench
    epoch: int

    async def bind(self, binding: SyncBinding) -> SourceReader:
        return await self.bench.reader(self.epoch)

    async def still_bound(self, binding: SyncBinding) -> bool:
        return True

    def qualification_plan(self, binding: SyncBinding) -> Subject | None:
        return None

    def declared_contract(self, binding: SyncBinding) -> None:
        return None

    def link_pattern(self, binding: SyncBinding) -> str:
        return ""


async def _watermark(bench: Bench) -> str:
    """With `watermark`: sync turns against a Loom held in memory. When a walk of `e0`
    has a second page, a turn over `e0` whose puts of that page's last document fail
    stores the first page's checkpoint and no later one, so a fresh reader resumed from
    what it stored lists the rest of the walk, and a second turn, the puts restored,
    goes on from there. The turns over `e0` hold every recorded id (`watermark`). A
    changed-since turn over `e1` then puts `boundary_edited`, edited at the newest
    second the first turns read (`skew`)."""
    expect = bench.expect
    if not expect.watermark:
        return ""
    pages = await walk(bench, await bench.reader(0))
    boundary = len(pages) > 1 and bool(pages[1].items)
    loom = MemoryLoom(turn_ends_in_s=0, fail_put=pages[1].items[-1].id if boundary else None)
    limits = sync.SyncLimits(documents_per_turn=IDS_MAX)
    loop = asyncio.get_running_loop()

    async def turn(epoch: int) -> None:
        # The engine stops reading COMMIT_RESERVE_S before the claim ends: at the deadline
        # or within the second after it, so the step's own deadline ends a turn that
        # runs out of time, never the engine's.
        remaining = max(0, math.ceil(bench.deadline - loop.time()))
        loom.turn_ends_in_s = remaining + sync.COMMIT_RESERVE_S
        backend = _Replayed(bench, epoch)
        digests = [bench.subject.spec_digest]
        await sync.run_turn(
            loom, backend, readers=["conformance"], digests=digests, limits=limits, now=loop.time
        )
        if loop.time() >= bench.deadline:
            raise TimeoutError

    await turn(0)
    if boundary:
        rest = await walk(bench, await bench.reader(0), loom.checkpoint or None)
        if ids_of(rest) != ids_of(pages[1:]):
            return "watermark"
        loom.fail_put = None
        await turn(0)
    if not loom.held.keys() >= set(expect.ids):
        return "watermark"
    loom.full, done = False, len(loom.commits)
    await turn(1)
    put = {one for commit in loom.commits[done:] for one in commit.put}
    return "" if expect.boundary_edited in put else "skew"


# The checks each word's criterion is followed by once it holds.
STEPS: Final[Mapping[Word, Check]] = MappingProxyType({"list_changes": _watermark})
