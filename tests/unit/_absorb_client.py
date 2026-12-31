"""Fakes for the absorb's tests: a ClickHouse client the absorb closes once it is done with
it, and the run that holds the absorb's lease for a pass a test drives itself."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest


class FakeClient:
    """Records whether it was closed."""

    closed = False

    def close(self) -> None:
        self.closed = True


def opening(opened: list[FakeClient]) -> Callable[[Any], FakeClient]:
    """A `move_ch.connect` that keeps each client it opens in `opened`."""

    def connect(endpoint: Any) -> FakeClient:
        opened.append(FakeClient())
        return opened[-1]

    return connect


class Runner:
    """The run holding the absorb's lease, as `instance_absorb.alone` records it, with the
    leases of the orgs (`org_admins.lease_name`) in memory: `steps` lists each take and
    release, a name in `busy` is held by another change, and the take of one in
    `unavailable` finds its store not answering."""

    def __init__(self, steps: list[str]) -> None:
        self.steps = steps
        self.busy: set[str] = set()
        self.unavailable: set[str] = set()

    async def take(self, name: str, **_: Any) -> Any:
        from server.core import leases

        if name in self.unavailable:
            raise leases.LeaseUnavailable("the lease store did not answer", operation=name)
        if name in self.busy:
            return None
        self.steps.append(f"take {name}")
        return _Lease(self, name)


class _Lease:
    def __init__(self, runner: Runner, name: str) -> None:
        self.runner = runner
        self.name = name
        self.renewed_at = time.monotonic()

    def let_expire(self) -> None:
        pass

    async def release(self) -> None:
        self.runner.steps.append(f"release {self.name}")


@contextlib.contextmanager
def absorb_runner(monkeypatch: pytest.MonkeyPatch, steps: list[str]) -> Iterator[Runner]:
    """A pass this thread runs finds the run holding the absorb's lease: a loop in a thread
    of its own, where the pass's step under its orgs' leases runs."""
    from server.cli import instance_absorb as ia
    from server.core import leases
    from tests.unit.claims_fake import keys_one_by_one

    runner = Runner(steps)
    monkeypatch.setattr(leases, "take", runner.take)
    keys_one_by_one(monkeypatch)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    recorded = ia._RUNNER.set((loop, None))
    try:
        yield runner
    finally:
        ia._RUNNER.reset(recorded)
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()
