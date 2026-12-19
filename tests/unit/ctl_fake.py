"""An in-memory control state (`server.core.control_state.ControlStore`) for unit tests: the
documents by key with their `rev` and `gen`, the contract's compare-and-set semantics, and the
writes recorded."""

from __future__ import annotations

import copy
import secrets
from typing import Any

from server.core.control_state import Versioned


class FakeControlState:
    def __init__(self) -> None:
        self.docs: dict[str, tuple[int, str, dict[str, Any]]] = {}
        self.writes: list[tuple[str, int, dict[str, Any]]] = []
        self.fail_writes = False  # a write raises, as a Keeper that is down does

    async def read(self, key: str) -> Versioned | None:
        hit = self.docs.get(key)
        return None if hit is None else Versioned(key, hit[0], hit[1], "", copy.deepcopy(hit[2]))

    async def read_prefix(
        self, prefix: str, *, limit: int | None = None, after_key: str | None = None
    ) -> list[Versioned]:
        out = [
            Versioned(k, rev, gen, "", copy.deepcopy(body))
            for k, (rev, gen, body) in sorted(self.docs.items())
            if k.startswith(prefix) and (after_key is None or k > after_key)
        ]
        return out if limit is None else out[:limit]

    async def create(self, key: str, body: dict[str, Any]) -> bool:
        if self.fail_writes:
            raise RuntimeError("keeper down")
        if key in self.docs:
            return False
        self.docs[key] = (1, secrets.token_hex(8), copy.deepcopy(body))
        self.writes.append((key, 1, copy.deepcopy(body)))
        return True

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        if self.fail_writes:
            raise RuntimeError("keeper down")
        hit = self.docs.get(key)
        if hit is None or hit[0] != rev or hit[1] != gen:
            return False
        self.docs[key] = (rev + 1, gen, copy.deepcopy(body))
        self.writes.append((key, rev + 1, copy.deepcopy(body)))
        return True

    async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
        if self.fail_writes:
            raise RuntimeError("keeper down")
        hit = self.docs.get(key)
        if hit is not None and hit[0] == rev and hit[1] == gen:
            del self.docs[key]
        return key not in self.docs

    # ---- the test side -------------------------------------------------------------
    def seed(self, org: str, ns: str, **body: Any) -> None:
        """Hold `ns`'s seed document with `body` (a phase, a base, ...)."""
        from server.code.app.index.seed_state import key_for

        old = self.docs.get(key_for(org, ns))
        rev = (old[0] if old else 0) + 1
        gen = old[1] if old else secrets.token_hex(8)
        self.docs[key_for(org, ns)] = (rev, gen, dict(body))

    def doc(self, org: str, ns: str) -> dict[str, Any]:
        """`ns`'s seed document body, empty when there is none."""
        from server.code.app.index.seed_state import key_for

        hit = self.docs.get(key_for(org, ns))
        return dict(hit[2]) if hit else {}

    def rev(self, org: str, ns: str) -> int:
        from server.code.app.index.seed_state import key_for

        hit = self.docs.get(key_for(org, ns))
        return hit[0] if hit else 0
