"""A ClickHouse client fake whose close a test scripts, and the events each close records."""

from __future__ import annotations

import asyncio
from typing import Literal


class ClientClose:
    """A client whose close records `start <name>`, then `end <name>`, fails, or waits until
    it is cut, recording `cut <name>`."""

    def __init__(
        self, name: str, events: list[str], how: Literal["ends", "fails", "hangs"] = "ends"
    ) -> None:
        self.name, self.events, self.how, self.connected = name, events, how, True

    async def disconnect(self) -> None:
        self.events.append(f"start {self.name}")
        if self.how == "fails":
            raise OSError("closing failed")
        if self.how == "hangs":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.events.append(f"cut {self.name}")
                raise
        self.events.append(f"end {self.name}")
