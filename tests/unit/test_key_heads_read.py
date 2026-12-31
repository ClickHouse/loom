"""The read memory.import decides each key's state from: the newest version of each key
across the sessions the token may read."""

from __future__ import annotations

from typing import Any

import pytest

import server.memory.store as memory_repo
from server.identity.domain.read_scope import ReadFilters
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


class _Recording:
    def __init__(self) -> None:
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append((sql, params))
        return []


@pytest.mark.asyncio
async def test_a_session_bounded_token_reads_only_its_own_session() -> None:
    """An `own_session` token answers deleted, revised or superseded only for keys in its
    own session: the read carries the token's user and session."""
    ch = _Recording()
    scope = ReadFilters(scope="own_session", user_id="u", session_id="s1")
    await memory_repo.key_heads_across_sessions(
        "test", "personal", "cursor", "u", ["import:k"], scope=scope, ch=ch
    )
    ((sql, params),) = ch.reads
    assert "user_id = {scope_uid:String}" in sql and "session_id = {scope_sid:String}" in sql
    assert (params["scope_uid"], params["scope_sid"]) == ("u", "s1")
    assert "select_sequential_consistency = 1" in sql


@pytest.mark.asyncio
async def test_no_keys_send_no_statement() -> None:
    ch = _Recording()
    scope = ReadFilters(scope="namespace", user_id="", session_id=None)
    assert (
        await memory_repo.key_heads_across_sessions("o", "n", "a", "-", [], scope=scope, ch=ch)
        == []
    )
    assert ch.reads == []


@pytest.mark.asyncio
async def test_a_namespace_token_reads_every_session_tombstones_and_statuses_included() -> None:
    ch = _Recording()
    scope = ReadFilters(scope="namespace", user_id="", session_id=None)
    await memory_repo.key_heads_across_sessions(
        "o", "n", "a", "-", ["import:k"], scope=scope, ch=ch
    )
    ((sql, params),) = ch.reads
    assert "session_id" not in sql and "tombstoned_at IS NULL" not in sql
    assert "status" not in sql.split("WHERE", 1)[1].split("GROUP BY", 1)[0]
    assert params["keys"] == ["import:k"] and "scope_uid" not in params
    # argMax skips a row whose argument is NULL: the tuple keeps the newest version's end,
    # an open one included, not an older version's.
    assert "argMax(tuple(valid_to), version).1 AS head_valid_to" in sql


def _version(key: str, version: int, valid_to: str | None) -> str:
    end = "NULL" if valid_to is None else f"'{valid_to}'"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, status, valid_to) VALUES ('o', 'n', 'a', '-', 's',"
        f" '{key}', 'semantic', 'v', {version}, 'active', {end})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_head_end_is_the_newest_versions_an_open_one_included() -> None:
    """A newest version with no end above an older one with an end reads as open, and a
    newest version's own end reads as it: memory.import compares the entry's end with
    the head's."""
    ch = LocalCH(
        ddl("memory"),
        _version("reopened", 1, "2024-06-01 10:00:00"),
        _version("reopened", 2, None),
        _version("ended", 1, None),
        _version("ended", 2, "2024-06-01 10:00:00"),
    )
    scope = ReadFilters(scope="namespace", user_id="", session_id=None)
    rows = await memory_repo.key_heads_across_sessions(
        "o", "n", "a", "-", ["reopened", "ended"], scope=scope, ch=ch
    )
    ends = {r["memory_key"]: r["head_valid_to"] for r in rows}
    assert ends == {"reopened": None, "ended": "2024-06-01 10:00:00"}
