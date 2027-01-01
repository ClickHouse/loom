"""Point reads use small granules and restrict the sort keys before the FINAL merge.

A lookup by ID finds every candidate key by the ID index. Only the merged row's
ID, label and tombstone decide whether the row can be served.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.store import Identity
from tests.unit.schema_ddl import ddl


def test_the_point_read_tables_carry_a_small_granule() -> None:
    assert "SETTINGS index_granularity = 128," in ddl("memory")
    assert "SETTINGS index_granularity = 1024," in ddl("memory_belief_sources")


class _CH:
    def __init__(self) -> None:
        self.sqls: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sqls.append(sql)
        return None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list:
        self.sqls.append(sql)
        return []


def _split(sql: str) -> tuple[str, str]:
    """(prewhere text, where text) of a FINAL point read."""
    assert "FROM loom.memory FINAL" in sql
    after = sql.split("FROM loom.memory FINAL", 1)[1]
    assert "PREWHERE" in after, sql
    pre = after.split("PREWHERE", 1)[1]
    where = ""
    if "WHERE" in pre.replace("PREWHERE", ""):
        pre, where = pre.split("\n        WHERE", 1) if "\n        WHERE" in pre else (pre, "")
    return pre, where


@pytest.mark.asyncio
async def test_get_by_key_puts_the_sort_key_in_prewhere_and_the_rest_in_where() -> None:
    ch = _CH()
    ident = Identity(org="o", namespace="n", agent="a", user_id="u", session_id="s")
    await memory_repo.get_by_key(ident, "k", ch=ch, include_expired=False, scope=WHOLE_NAMESPACE)
    sql = ch.sqls[0]
    pre, where = _split(sql)
    for col in ("org", "memory_key", "agent", "user_id", "session_id"):
        assert f"{col} = {{" in pre, (col, pre)
    assert "namespace IN {lk_n:Array(String)}" in pre and "(namespace = {ls_t0:String})" in where
    for non_key in ("tombstoned_at", "expires_at"):
        assert non_key not in pre, pre
        assert non_key in where, where
    assert sql.index("PREWHERE") < sql.index("tombstoned_at IS NULL")


@pytest.mark.asyncio
async def test_get_by_key_wildcard_agent_keeps_non_key_filters_in_where() -> None:
    ch = _CH()
    ident = Identity(org="o", namespace="n", agent="*", user_id="-", session_id="-")
    await memory_repo.get_by_key(ident, "k", ch=ch, include_expired=False, scope=WHOLE_NAMESPACE)
    sql = ch.sqls[0]
    pre, where = _split(sql)
    assert "agent = {" not in pre and "session_id = {" not in pre  # wildcard: namespace-wide
    assert "expires_at" in where, where
    assert "tombstoned_at" not in sql.split("LIMIT", 1)[0].split("PREWHERE", 1)[1].split("WHERE")[0]
    assert f"ORDER BY {memory_repo.reads.WILDCARD_KEY_ORDER}" in sql


@pytest.mark.asyncio
async def test_get_by_key_without_filters_has_no_empty_where() -> None:
    ch = _CH()
    ident = Identity(org="o", namespace="n", agent="a", user_id="u", session_id="s")
    await memory_repo.get_by_key(ident, "k", ch=ch, include_tombstoned=True, scope=WHOLE_NAMESPACE)
    sql = ch.sqls[0]
    body = sql.split("FROM loom.memory FINAL", 1)[1]
    assert "PREWHERE" in body
    assert not re.search(r"\bWHERE\s+(?:LIMIT|ORDER)", body), body
    assert not re.search(r"(?<!PRE)WHERE\s*\n\s*LIMIT", body), body


@pytest.mark.asyncio
async def test_get_by_id_merges_every_candidate_key_before_testing_the_current_id() -> None:
    ch = _CH()
    assert (
        await memory_repo.get_by_id(
            "00000000-0000-0000-0000-000000000001",
            org="o",
            namespace="n",
            ch=ch,
            scope=WHOLE_NAMESPACE,
        )
        is None
    )
    (sql,) = ch.sqls
    pre, where = _split(sql)
    keys = "namespace, agent, user_id, session_id, memory_key"
    scope = "org = {org:String} AND namespace IN {lk_n:Array(String)}"
    # The inner read may find several keys, including one whose ID has changed.
    assert " ".join(pre.split()).replace("( ", "(") == (
        f"{scope} AND ({keys}) IN (SELECT {keys} FROM loom.memory "
        f"WHERE {scope} AND memory_id = {{mid:UUID}})"
    )
    assert "(namespace = {ls_t0:String})" in where
    assert "memory_id = {mid:UUID}" in where and "tombstoned_at IS NULL" in where
    assert "created_at" not in where
    # At one version of the namespace's row and its shadow's, the namespace's own: ordered
    # by version alone, either could be the answer.
    assert "ORDER BY version DESC, namespace LIMIT 1" in " ".join(where.split())


# Fails when the read of an id's key in the history orders the versions under the namespace
# and its derived shadow by version alone: at one version either name's key could answer,
# where the read by id answers the namespace's own row.
@pytest.mark.asyncio
async def test_the_key_of_an_id_gives_a_version_tie_to_the_namespaces_own_row() -> None:
    from server.memory.store import past_time

    ch = _CH()
    mid = "00000000-0000-0000-0000-000000000001"
    assert await past_time.key_of_id("o", "n", mid, scope=WHOLE_NAMESPACE, ch=ch) is None
    (sql,) = ch.sqls
    assert "FROM loom.memory_versions" in sql
    assert " ".join(sql.split()).endswith("ORDER BY version DESC, namespace LIMIT 1")
