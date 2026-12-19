"""R35: the HTTP send fence of `server.core.ch` (`_install_send_fence`, `_wire_fence`): the hook
is on the driver's session and on each session the driver builds later; it runs the block's
check at each send and only for a statement sent through `_wire_fence`; where the driver's
private names are gone a fenced write refuses (naming the driver version) and an unfenced
statement does not."""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

from server.core import ch
from server.core.errors import LoomServerError


class _Session:
    def __init__(self) -> None:
        self.trace_configs: list[aiohttp.TraceConfig] = []


class _Backend:
    def __init__(self) -> None:
        self.session = _Session()
        self.built = 0

    def _new_session(self) -> _Session:
        self.built += 1
        return _Session()


class _Driver:
    def __init__(self) -> None:
        self._backend = _Backend()


async def _send(session: _Session) -> None:
    """What aiohttp does at the start of a request: every trace config's on_request_start."""
    for trace in session.trace_configs:
        for cb in trace.on_request_start:
            await cb(session, object(), object())


def _hooked() -> _Driver:
    d = _Driver()
    ch._install_send_fence(d)
    return d


def test_the_hook_is_on_the_session_the_driver_holds_and_on_each_it_builds_later() -> None:
    d = _hooked()
    assert len(d._backend.session.trace_configs) == 1
    rotated = d._backend._new_session()
    assert len(rotated.trace_configs) == 1
    assert rotated.trace_configs[0] is d._backend.session.trace_configs[0]
    assert not hasattr(d, ch._SEND_FENCE_MISSING)


def test_a_driver_without_the_hook_point_is_marked_with_its_version(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bare = type("D", (), {})()
    ch._install_send_fence(bare)
    assert getattr(bare, ch._SEND_FENCE_MISSING) == ch._driver_version()

    no_session = _Driver()
    no_session._backend.session = None  # type: ignore[assignment]
    ch._install_send_fence(no_session)
    assert getattr(no_session, ch._SEND_FENCE_MISSING)


async def test_the_check_runs_at_each_send_of_a_fenced_statement_and_stops_it() -> None:
    d = _hooked()
    calls: list[int] = []

    def check() -> None:
        calls.append(1)
        if len(calls) > 2:
            raise LoomServerError("lease moved")

    with ch.checked_attempts(check), ch._wire_fence(d):
        await _send(d._backend.session)
        await _send(d._backend.session)
        with pytest.raises(LoomServerError, match="lease moved"):
            await _send(d._backend.session)  # the driver's resend


async def test_a_send_outside_a_fenced_statement_runs_no_check() -> None:
    d = _hooked()

    def check() -> None:
        raise AssertionError("must not run")

    await _send(d._backend.session)  # no block
    with ch.checked_attempts(check):
        await _send(d._backend.session)  # a read inside the block: not a fenced send
    with ch._wire_fence(d):  # no block: the fence arms nothing
        await _send(d._backend.session)


async def test_the_check_is_the_callers_in_the_task_that_sends() -> None:
    d = _hooked()
    seen: list[str] = []

    async def other() -> None:
        await _send(d._backend.session)
        seen.append("other")

    def check() -> None:
        seen.append("check")

    with ch.checked_attempts(check), ch._wire_fence(d):
        await asyncio.create_task(other())
    assert seen == ["check", "other"]


def test_a_fenced_write_refuses_where_the_hook_is_missing_and_an_unfenced_one_does_not() -> None:
    bare = type("D", (), {})()
    ch._install_send_fence(bare)
    with ch.checked_attempts(lambda: None):
        with pytest.raises(ch.SendFenceUnavailable, match=ch._driver_version()):
            with ch._wire_fence(bare):
                raise AssertionError("not sent")
    with ch._wire_fence(bare):  # a statement outside a block, a read, an ordinary write
        pass


async def test_a_refusal_leaves_the_fence_unarmed_for_the_next_statement() -> None:
    d = _hooked()

    def check() -> None:
        raise LoomServerError("refused")

    for _ in range(100):
        with pytest.raises(LoomServerError), ch.checked_attempts(check), ch._wire_fence(d):
            await _send(d._backend.session)
    assert ch._wire_check.get() is None
    await _send(d._backend.session)  # nothing armed: sends again


def test_the_hook_is_installed_by_every_driver_builder() -> None:
    """`_make_driver` (the main client, each coordination channel, a reconnect) and the record
    database's own `connect` are the only places a driver is built; both install the fence."""
    import inspect

    src = inspect.getsource(ch)
    assert src.count("clickhouse_connect.get_async_client(") == 2
    assert inspect.getsource(ch._make_driver).count("_install_send_fence(driver)") == 1
    assert inspect.getsource(ch.ExternalCHClient.connect).count("_install_send_fence(client)") == 1
    assert "_install_send_fence" in inspect.getsource(ch._make_driver)
