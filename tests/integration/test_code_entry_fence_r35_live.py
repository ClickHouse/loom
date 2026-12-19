"""R35 live: the seeder's entry-lease fence (`write_fence`, set by `entry_lock.fenced`) holds over
a driver resend. The first send of a state row is not forwarded, the lease ends, and
`aiohttp.ConnectionTimeoutError` makes clickhouse-connect send again: the resend is refused,
the row stays absent and the lease error comes out of the write."""

from __future__ import annotations

from typing import Any

import aiohttp
import pytest

from server.core.leases import LeaseLost
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


async def _run(monkeypatch: pytest.MonkeyPatch, *, lease_ends: bool) -> tuple[Any, int, int]:
    from server.code.store.index import CodeRepo
    from server.code.store.index.base import write_fence
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    org, ns, key = unique_org("fence35"), "trunk", "git_head"
    state = {"ended": False, "timed_out": 0, "answered": 0}

    def check() -> None:
        if state["ended"]:
            raise LeaseLost("injected")

    original = aiohttp.ClientSession.request

    async def _request(session: Any, method: str, url: Any, **kw: Any) -> Any:
        # The one insert the call sends: its body is a stream, a read carries bytes or a form.
        if not hasattr(kw.get("data"), "__aiter__"):
            return await original(session, method, url, **kw)
        if state["timed_out"] == 0:
            state["timed_out"] = 1
            state["ended"] = lease_ends
            raise aiohttp.ConnectionTimeoutError("injected before the first send")
        response = await original(session, method, url, **kw)
        state["answered"] += 1
        return response

    token = write_fence.set(check)
    monkeypatch.setattr(aiohttp.ClientSession, "request", _request)
    try:
        repo = CodeRepo()
        try:
            await repo.set_state(org, ns, key, "abc123")
            error = None
        except LeaseLost as e:
            error = e
        monkeypatch.setattr(aiohttp.ClientSession, "request", original)
        write_fence.reset(token)
        row = await repo.get_state_or_none(org, ns, key)
        return (error, state["answered"], 0 if row is None else 1)
    finally:
        await client.disconnect()


async def test_a_lease_that_ends_before_the_first_send_refuses_the_driver_resend_of_a_state_row(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    error, answered, row = await _run(monkeypatch, lease_ends=True)
    assert isinstance(error, LeaseLost)
    assert answered == 0, "the resend was sent"
    assert row == 0


async def test_a_lease_still_held_lets_the_resend_land_the_state_row_once(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    error, answered, row = await _run(monkeypatch, lease_ends=False)
    assert error is None
    assert answered == 1
    assert row == 1
