"""The last of a shutdown (`server.boot.leave_deployment`) fits its deadline whatever
stalls, and the process exits right after it: Docker's stop grace kills a process
that waits on a stalled settle, a client close or the heartbeat's thread."""

from __future__ import annotations

import asyncio
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from server import boot
from server.core import rmt_carry
from server.insights.app import provider_barrier as barrier
from tests._inner_run import run_inner

ROOT = Path(__file__).resolve().parents[2]


class _StalledCH:
    """Every statement hangs: a KILL QUERY … SYNC, the acknowledgement insert, the close."""

    def __init__(self) -> None:
        self.inserted: list[Any] = []
        self.closed = False

    async def execute(self, *_a: Any, **_k: Any) -> None:
        await asyncio.sleep(30)

    async def query_all(self, *_a: Any, **_k: Any) -> Any:
        await asyncio.sleep(30)

    async def insert(self, table: str, rows: Any, **_k: Any) -> None:
        self.inserted.append(rows)
        await asyncio.sleep(30)

    async def disconnect(self) -> None:
        self.closed = True
        await asyncio.sleep(30)


@pytest.fixture
def _cut_off_write(monkeypatch: pytest.MonkeyPatch):
    rmt_carry.reset_for_tests()
    rmt_carry._published = ("{}", time.monotonic())
    pin = rmt_carry._Pin(rmt_carry._gen, ["q-cut"], time.time() + 60, time.time() + 120)
    rmt_carry._pinned.append(pin)
    rmt_carry._inflight[pin.gen] += 1
    yield
    rmt_carry.reset_for_tests()


async def _not_settled(ch: Any, *, end: float) -> bool:
    assert isinstance(ch, _StalledCH)
    assert 0 < end - time.monotonic() <= 0.3
    return False


@pytest.mark.usefixtures("_cut_off_write")
async def test_retirement_then_withdrawal_then_close_share_one_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(barrier, "retire_process", _not_settled)
    ch = _StalledCH()
    started = time.monotonic()
    await boot.leave_deployment(ch, budget_s=0.3)
    assert time.monotonic() - started < 1.0
    assert ch.inserted == [], "the acknowledgement is left to expire, not withdrawn"
    assert ch.closed


async def test_a_stalled_instance_stop_write_still_leaves_time_for_the_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse stops answering at SIGTERM: the instance row's stop write is cut off
    at its own bound, inside the drains' budget, and the drains and the final cleanup
    still run."""
    from server import main
    from server.core import instances

    ran: list[str] = []

    async def _drains(*_a: Any) -> None:
        ran.append("drains")

    async def _leave(ch: Any, *, budget_s: float) -> None:
        ran.append(f"leave {budget_s:.1f}")

    monkeypatch.setattr(instances, "STOP_S", 0.1)
    monkeypatch.setattr(main, "_shutdown_drains", _drains)
    monkeypatch.setattr(boot, "leave_deployment", _leave)
    monkeypatch.setattr(instances, "SHUTDOWN_DRAIN_BUDGET_S", 1.0)
    started = time.monotonic()
    await main._shut_down(_StalledCH(), None, None, None)
    assert time.monotonic() - started < 0.6
    assert ran[0] == "drains" and ran[1].startswith("leave ")
    assert float(ran[1].split()[1]) > barrier.SHUTDOWN_RETIRE_S  # the unused drain time


_EXIT = """
import asyncio, os, sys, threading, traceback
from unittest.mock import AsyncMock
from server.insights.app import provider_barrier as barrier
from server.core import pg_profile, retirement
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time
from uuid import UUID

class _AuthorityCH:
    reads = 0
    async def query_one(self, sql):
        assert sql == pg_profile._CH_RECORD
        self.reads += 1
        return {"authority": "clickhouse", "deployment_id": str(UUID(int=1)), "epoch": 1}

stuck, release = threading.Event(), threading.Event()

class _Hangs:
    calls = 0
    def query(self, *a, **k):
        self.calls += 1
        if self.calls > 1:
            stuck.set()
            release.wait()  # a beat stuck on a ClickHouse that stopped answering
        return type("R", (), {"result_rows": [(0,)]})()
    def insert(self, *a, **k): pass
    def close(self): pass

barrier.HEARTBEAT_S = 0.05
beat = barrier._Heartbeat(lambda: _Hangs())
barrier._HEARTBEAT = beat
beat.start()
stuck.wait()  # the second beat is stuck from here
join = threading.Thread.join

def no_join_on_the_beat(thread, timeout=None):
    if thread is beat.thread:
        # A join on the stuck beat can outlast the shutdown: the child ends here, as a failure.
        print("the thread of the stuck beat is joined:", file=sys.stderr)
        traceback.print_stack()
        sys.stderr.flush()
        os._exit(3)
    return join(thread, timeout)

threading.Thread.join = no_join_on_the_beat
barrier.drain_task_sets = AsyncMock(return_value=True)
barrier._server_side_settled = AsyncMock(return_value=True)
barrier.record_retirement = AsyncMock()
barrier.flush_registered_buffers = AsyncMock(return_value=True)
settings.storage_authority = "clickhouse"
gate = retirement.get_gate()
gate.install("server")
gate.enrolled = True
gate.stopped()
ch = _AuthorityCH()
clock = ManualClock(t=1000.0)

async def retire():
    # The loop waits on the manual clock: a wait under the deadline would move it.
    with idle_time(asyncio.get_running_loop(), clock):
        return await barrier.retire_process(ch, end=clock() + 1)

try:
    assert not asyncio.run(retire())
    assert clock() == 1000.0, clock()
    assert ch.reads == 1 and gate.pg_sealed
    barrier.record_retirement.assert_not_awaited()
    # The interpreter's exit waits for every thread that is no daemon: for none here,
    # with the beat's thread alive.
    waited_for = [
        t.name for t in threading.enumerate()
        if not t.daemon and t is not threading.main_thread()
    ]
    assert beat.running and not waited_for, (beat.running, waited_for)
except BaseException:
    release.set()  # the beat ends: the failure is the child's output, not its bound
    raise
"""


def test_the_process_exits_without_waiting_on_a_stuck_heartbeat() -> None:
    """In a child process, whose own exit is part of the claim. `retire_process` answers
    with the second beat stuck, and without a wait: the clock its loop runs on does not
    move, and nothing joins the beat's thread, up to the child's exit. No thread is left
    that the interpreter's exit waits for, and the child ends with the beat stuck, inside
    the bound of `run_inner`."""
    done = run_inner([sys.executable, "-c", textwrap.dedent(_EXIT)], cwd=ROOT)
    assert done.returncode == 0, done.stderr[-2000:]
