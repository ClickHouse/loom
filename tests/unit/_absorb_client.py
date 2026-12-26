"""A ClickHouse client fake for the absorb's tests: the absorb closes each client it opens
once it is done with it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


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
