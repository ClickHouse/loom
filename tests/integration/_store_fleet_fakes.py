"""Stand-ins for the fleet's answers (`server.code.app.index.store_control.keeper.fleet`) in the
store drills: a test that has one process says what the fleet it would be part of has read."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any


def reached(flag: bool | Callable[[], bool]) -> Callable[[Any, str, int], Awaitable[bool]]:
    """`store_fleet.reached` answering `flag`: whether every live process has read the key at
    the revision asked."""

    async def _reached(_repo: Any, _key: str, _rev: int) -> bool:
        return flag() if callable(flag) else flag

    return _reached


def reads(flag: bool | Callable[[], bool]) -> Callable[[Any], Awaitable[bool]]:
    """`store_fleet.fleet_reads_stores` answering `flag`."""

    async def _reads(_ch: Any) -> bool:
        return flag() if callable(flag) else flag

    return _reads
