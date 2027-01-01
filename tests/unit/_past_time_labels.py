"""The label world the clickhouse-local cases of a read at a past time beside a hidden
version share: a reader of namespace `NS` who holds label set 1 of its shadow and lacks a
removal, the label sets a version may carry, the two ways a version is one that reader
may not read, and a client that records the statements a request sends."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from server.core.diagnostics import codes_only
from server.core.label_scope import LabelScope
from tests.unit.clickhouse_local import KeptCH

ORG, NS, SHADOW = "o", "n", "n~derived"
# A removal the namespace's rows written under it carry, which the reader does not hold.
REMOVAL = "hr#3:default_label"
# The reader reads the shadow's label set 1, its own kept rows, and lacks the removal.
READER = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (REMOVAL,)})
# A version's label set id and entries: the reader's own kept rows, another person's,
# and the namespace's rows with no label.
MINE = (1, ("user:owner#kept",))
THEIRS = (2, ("user:someone#kept",))
SHARED: tuple[int, tuple[str, ...]] = (0, ())
# The ways a version is one the reader may not read: kept for another person in the
# shadow, or written to the namespace under the removal.
HIDDEN = ("kept-for-another", "under-a-removal")


class Recorded(KeptCH):
    """A `KeptCH` that keeps each statement it is sent with its parameters, and of each
    whether the request counts it."""

    def __init__(self, path: Path, setup: list[str]) -> None:
        path.mkdir()
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any], bool]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[Any]:
        rows = await super().query_all(sql, params, **kw)
        self.sent.append((sql, dict(params or {}), not codes_only()))
        return rows

    def counted(self) -> list[tuple[str, dict[str, Any]]]:
        """The statements the request counted, with their parameters, in the order sent."""
        return [(sql, params) for sql, params, counted in self.sent if counted]
