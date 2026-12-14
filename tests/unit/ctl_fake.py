"""An in-memory control state (`server.core.control_state.ControlStore`) for unit tests: the
documents by key with their `rev`, the contract's compare-and-set semantics, and the writes
recorded."""

from __future__ import annotations

import copy
from typing import Any

from server.core.control_state import Versioned


class FakeControlState:
    def __init__(self) -> None:
        self.docs: dict[str, tuple[int, dict[str, Any]]] = {}
        self.writes: list[tuple[str, int, dict[str, Any]]] = []
        self.fail_writes = False  # a write raises, as a Keeper that is down does

    async def read(self, key: str) -> Versioned | None:
        hit = self.docs.get(key)
        return None if hit is None else Versioned(key, hit[0], "", copy.deepcopy(hit[1]))

    async def read_prefix(self, prefix: str) -> list[Versioned]:
        return [
            Versioned(k, rev, "", copy.deepcopy(body))
            for k, (rev, body) in sorted(self.docs.items())
            if k.startswith(prefix)
        ]

    async def create(self, key: str, body: dict[str, Any]) -> bool:
        if self.fail_writes:
            raise RuntimeError("keeper down")
        if key in self.docs:
            return False
        self.docs[key] = (1, copy.deepcopy(body))
        self.writes.append((key, 1, copy.deepcopy(body)))
        return True

    async def cas(self, key: str, rev: int, body: dict[str, Any]) -> bool:
        if self.fail_writes:
            raise RuntimeError("keeper down")
        hit = self.docs.get(key)
        if hit is None or hit[0] != rev:
            return False
        self.docs[key] = (rev + 1, copy.deepcopy(body))
        self.writes.append((key, rev + 1, copy.deepcopy(body)))
        return True

    async def delete_if(self, key: str, rev: int) -> bool:
        if self.fail_writes:
            raise RuntimeError("keeper down")
        hit = self.docs.get(key)
        if hit is not None and hit[0] == rev:
            del self.docs[key]
        return key not in self.docs

    # ---- the test side -------------------------------------------------------------
    def seed(self, org: str, ns: str, **body: Any) -> None:
        """Hold `ns`'s seed document with `body` (a phase, a base, ...)."""
        from server.code.app.index.seed_state import key_for

        rev = self.docs.get(key_for(org, ns), (0, {}))[0] + 1
        self.docs[key_for(org, ns)] = (rev, dict(body))

    def doc(self, org: str, ns: str) -> dict[str, Any]:
        """`ns`'s seed document body, empty when there is none."""
        from server.code.app.index.seed_state import key_for

        return dict(self.docs.get(key_for(org, ns), (0, {}))[1])

    def rev(self, org: str, ns: str) -> int:
        from server.code.app.index.seed_state import key_for

        return self.docs.get(key_for(org, ns), (0, {}))[0]
