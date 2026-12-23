"""The cursor step of `list_changes` that reads through the sync engine: turns of the
engine over a recorded epoch against a Loom held in memory (`fake_loom`). The harness,
which the readers reach, imports no engine, so the engine's side hands it this step
(`STEPS`): the turn's qualification and the `qualify` command."""

from __future__ import annotations

import asyncio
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


async def _watermark(bench: Bench) -> str:
    """With `boundary_edited` and a walk of `e0` of two pages or more: sync turns against
    a Loom held in memory. A turn over `e0` whose put of the second page's last document
    fails stores the first page's checkpoint and no later one, so a fresh reader resumed
    from what it stored lists the rest of the walk; a second turn goes on from there and
    holds every recorded id (`watermark`). A changed-since turn over `e1` then puts
    `boundary_edited`, edited at the newest second the first turns read (`skew`)."""
    expect = bench.expect
    if expect.boundary_edited is None:
        return ""
    pages = await walk(bench, await bench.reader(0))
    if len(pages) < 2 or not pages[1].items:
        return ""
    loop = asyncio.get_running_loop()
    loom = MemoryLoom(
        turn_ends_in_s=max(0, int(bench.deadline - loop.time())) + sync.COMMIT_RESERVE_S,
        fail_put=pages[1].items[-1].id,
    )
    limits = sync.SyncLimits(documents_per_turn=IDS_MAX)

    async def turn(epoch: int) -> None:
        backend = _Replayed(bench, epoch)
        digests = [bench.subject.spec_digest]
        await sync.run_turn(
            loom, backend, readers=["conformance"], digests=digests, limits=limits, now=loop.time
        )
        if loop.time() >= bench.deadline:
            raise TimeoutError

    await turn(0)
    rest = await walk(bench, await bench.reader(0), loom.checkpoint or None)
    if ids_of(rest) != ids_of(pages[1:]):
        return "watermark"
    await turn(0)
    if not loom.held.keys() >= set(expect.ids):
        return "watermark"
    loom.full, done = False, len(loom.commits)
    await turn(1)
    put = {one for commit in loom.commits[done:] for one in commit.put}
    return "" if expect.boundary_edited in put else "skew"


# The checks each word's criterion is followed by once it holds.
STEPS: Final[Mapping[Word, Check]] = MappingProxyType({"list_changes": _watermark})
