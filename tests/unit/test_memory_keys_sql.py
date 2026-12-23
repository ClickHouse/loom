"""memory.keys' statement. On clickhouse-local against the real loom.memory table: the
identity and key of every row memory.list serves `loom export`, superseded and duplicate
rows included, deleted, rejected and proposed rows left out. And as text: its status
predicates beside those of the listing the export checks against it."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

local = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return run(self.setup, sql, params)


def _row(key: str, version: int, *, status: str = "active", deleted: bool = False) -> str:
    tombstoned = "now()" if deleted else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, memory_key, version, status, "
        f"tombstoned_at) VALUES ('o', 'n', 'a', '{key}', {version}, '{status}', {tombstoned})"
    )


@local
@pytest.mark.asyncio
async def test_live_keys_reads_what_the_export_lists() -> None:
    ch = _LocalCH(
        ddl("memory"),
        _row("live", 1),
        _row("old", 1, status="superseded"),
        _row("copy", 1, status="duplicate"),
        _row("trial", 1, status="proposed"),
        _row("refused", 1, status="rejected"),
        _row("turned-down", 1),
        _row("turned-down", 2, status="rejected"),
        _row("gone", 1),
        _row("gone", 2, deleted=True),
    )
    rows = await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=10, ch=ch)  # type: ignore[arg-type]
    assert sorted(r["memory_key"] for r in rows) == ["copy", "live", "old"]


@local
@pytest.mark.asyncio
async def test_live_keys_reads_one_more_than_the_limit() -> None:
    ch = _LocalCH(ddl("memory"), *(_row(f"k{i}", 1) for i in range(3)))
    rows = await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=2, ch=ch)  # type: ignore[arg-type]
    assert len(rows) == 3


def _row_state_terms(sql: str) -> set[str]:
    """The terms of a statement's WHERE that test a row's status or its deletion."""
    where = " ".join(sql.split()).split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
    return {t for t in where.split(" AND ") if "status" in t or "tombstoned_at" in t}


@pytest.mark.asyncio
async def test_live_keys_tests_the_row_states_the_exports_listing_tests() -> None:
    """Fails when memory.keys reads a row in a state the listing `loom export` checks
    against it never serves, such as a rejected row: the export then takes that row's key
    for one its pages skipped, on every attempt, and never marks the bundle complete."""
    ch = RecordingCH(strict=False)
    everyone = memory_repo.Identity(org="o", namespace="n", agent="*", user_id="*", session_id="*")
    # As the export's memory.list reaches the store: superseded and duplicate rows asked
    # for, proposed and deleted rows not.
    await memory_repo.list_by_namespace(
        everyone, scope=WHOLE_NAMESPACE, include_proposed=False, ch=ch
    )
    await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=10, ch=ch)
    listed, keys = (_row_state_terms(statement.sql) for statement in ch.calls)
    assert "status != 'rejected'" in keys
    assert keys == listed
