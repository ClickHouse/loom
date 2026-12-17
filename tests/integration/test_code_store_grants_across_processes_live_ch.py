"""A grant written by one process reaches the others (real ClickHouse, two processes).

A grant added after a member was built moves every serving process to isolated rows or to a
fail-closed answer, not only the process that saw the grant. Process P (this test) writes
the grant through the grant path; process Q is a second Python process on the same
ClickHouse (`_store_reader_process`) that had read the member as eligible before and shares
nothing with P but the database. Q's kept share-rule answer is keyed on the org's grants
watermark, so Q stops serving shared rows within `acl_watermark_poll_seconds` of the write,
and its sweep withdraws a pinned member (which skips the check on reads) that has become
ineligible.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator

import pytest

from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.store.index import content_store
from server.core.errors import IndexingError
from server.settings import settings
from tests.integration import _store_world as sw
from tests.integration.test_code_store_outside_grant_live_ch import _grant, world  # noqa: F401

pytestmark = pytest.mark.asyncio

_ANSWER_S = 30.0


class _Q:
    """The second process: one line in, one line out."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc

    @classmethod
    async def start(cls, w: sw.World) -> _Q:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.integration._store_reader_process",
            w.org,
            w.store,
            *w.members,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=os.getcwd(),
        )
        q = cls(proc)
        assert await q._line() == "ready"
        return q

    async def _line(self) -> str:
        assert self._proc.stdout is not None
        try:
            raw = await asyncio.wait_for(self._proc.stdout.readline(), _ANSWER_S)
        except TimeoutError:
            self._proc.kill()
            raise
        line = raw.decode().strip()
        if not line:
            err = (await self._proc.stderr.read()).decode()[-2000:] if self._proc.stderr else ""
            raise AssertionError(f"the second process ended: {err}")
        return line

    async def ask(self, command: str) -> str:
        assert self._proc.stdin is not None
        self._proc.stdin.write(f"{command}\n".encode())
        await self._proc.stdin.drain()
        return await self._line()

    async def stop(self) -> None:
        if self._proc.returncode is None:
            if self._proc.stdin is not None:
                self._proc.stdin.write(b"quit\n")
                await self._proc.stdin.drain()
            try:
                await asyncio.wait_for(self._proc.wait(), 10)
            except TimeoutError:
                self._proc.kill()


@pytest.fixture
async def other_process(world: sw.World) -> AsyncIterator[_Q]:  # noqa: F811
    q = await _Q.start(world)
    try:
        yield q
    finally:
        await q.stop()


async def _until(q: _Q, command: str, want: str, within_s: float) -> float:
    """Seconds until process Q answers `want` to `command`; the test fails after `within_s`."""
    started = time.monotonic()
    while True:
        got = await q.ask(command)
        if got == want:
            return time.monotonic() - started
        assert time.monotonic() - started < within_s, f"{command}: still {got!r}, wanted {want!r}"
        await asyncio.sleep(0.1)


async def test_a_grant_written_by_one_process_stops_the_store_reads_of_another(
    world: sw.World,  # noqa: F811
    other_process: _Q,
) -> None:
    w, q = world, other_process
    member = w.members[0]
    # Q reads the member through the store, and keeps that answer.
    assert await q.ask(f"reads {member}") == "reads serving"
    assert await q.ask(f"reads {member}") == "reads serving"
    search = f"search {member} {w.embedder.model_name} sharednugget"
    assert await q.ask(search) == "search served 1"

    await _grant(w, member, "bob@other.test")  # P: a principal of another org

    # In P the next read is refused at once (the grant path dropped its answer).
    with pytest.raises(IndexingError):
        await content_store.chunk_source(w.org, member)
    # In Q only the watermark tells: it refuses within a few polls, never serving past them.
    bound = 4 * float(settings.acl_watermark_poll_seconds) + 5.0
    await _until(q, f"reads {member}", "reads refused", bound)
    # The op a caller sends is refused too, not only the source lookup under it.
    assert await q.ask(search) == "search refused"
    # A sibling the grant does not reach is served throughout.
    assert await q.ask(f"reads {w.members[1]}") == "reads serving"
    sibling_search = f"search {w.members[1]} {w.embedder.model_name} sharednugget"
    assert await q.ask(sibling_search) == "search served 1"


async def test_a_pinned_member_one_process_made_ineligible_is_withdrawn_by_the_sweep_of_another(
    world: sw.World,  # noqa: F811
) -> None:
    """A pinned member never asks on a read; its siblings could read what it published. Q's
    sweep had found it eligible before the grant, and withdraws it within the watermark poll."""
    w = world
    pinned, sibling = w.members
    await store_pin.pin(w.org, pinned, repo=w.repo)
    own = await sw.own_ids(w, pinned)
    assert await sw.named_ids(w, pinned) == own

    q = await _Q.start(w)
    try:
        assert await q.ask("sweep") == "sweep withdraw=[] ineligible=[]"  # eligible: kept as such
        await _grant(w, pinned, "bob@other.test")  # P
        bound = 4 * float(settings.acl_watermark_poll_seconds) + 5.0
        await _until(q, "sweep", f"sweep withdraw={[pinned]} ineligible=[]", bound)
    finally:
        await q.stop()

    assert await sw.named_ids(w, pinned) == set(), "its member rows were released"
    assert await sw.own_ids(w, pinned) == own, "its own rows still serve it"
    # the sibling's rows are all still there; the member's own unique rows leave with the
    # next reclaim, once their intents are older than the grace (Q runs the default one)
    assert await sw.named_ids(w, sibling) <= await sw.store_ids(w)
