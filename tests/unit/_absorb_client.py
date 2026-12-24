"""A ClickHouse client fake for the absorb's tests: the absorb closes each client it opens
once it is done with it."""

from __future__ import annotations


class FakeClient:
    """Records whether it was closed."""

    closed = False

    def close(self) -> None:
        self.closed = True
