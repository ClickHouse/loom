"""The one-time step that copies the control-state documents from the KeeperMap into Postgres."""

from __future__ import annotations

import json
from typing import Any

from server import boot
from server.core import control_state_boot


class _Ch:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FROM loom.control_state" in sql
        return self.rows


class _Conn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, list[tuple[Any, ...]]]] = []

    async def executemany(self, sql: str, args: list[tuple[Any, ...]]) -> None:
        self.executed.append((sql, list(args)))


async def test_the_step_copies_every_document_with_its_revision_and_incarnation() -> None:
    rows = [
        {"key": "seed/o:a", "rev": 7, "by": "n1", "gen": "g1", "body": '{"phase":"heal"}'},
        {"key": "seed/o:b", "rev": 2, "by": "n2", "gen": "g2", "body": '{"phase":"done"}'},
    ]
    page = await boot.MODE_STEPS[control_state_boot.STEP](_Ch(rows), None).page(None)
    assert page.last is None and page.insert is not None
    conn = _Conn()
    assert await page.insert(conn) == 2
    ((sql, args),) = conn.executed
    assert "ON CONFLICT (key) DO NOTHING" in sql
    assert [(*a[:4], json.loads(a[4])) for a in args] == [
        ("seed/o:a", 7, "n1", "g1", {"phase": "heal"}),
        ("seed/o:b", 2, "n2", "g2", {"phase": "done"}),
    ]


async def test_an_empty_keeper_map_inserts_nothing() -> None:
    page = await control_state_boot.mode_step(_Ch([])).page(None)
    assert page.insert is None and page.last is None
