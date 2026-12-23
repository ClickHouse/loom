"""A decision of `inherits_trunk_access` keeps the registry row's `updated_at`, in both
stores. The registrar orders that time against the directory row's to tell which row holds
the newer access (`registry._newer`), and a decision changes no access. The ClickHouse
statement runs on clickhouse-local against the real `loom.code_repos`."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import registry
from server.code.domain import inheritance
from server.code.store.index import CodeRepo
from server.core import pg, pg_code_repos, pg_mirrors
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG, BRANCH = "acme", "code-widgets-release-1-2"
REGISTERED = datetime(2024, 5, 6, 7, 8, 9)
# The branch's directory row, written after its registry row.
DIRECTORY = {"updated_at": datetime(2024, 5, 6, 8, 0, 0)}
STORED = {
    "org": ORG,
    "namespace": BRANCH,
    "repo": "acme/widgets",
    "git_remote": "https://github.com/acme/widgets.git",
    "git_branch": "release/1.2",
    "join_policy": "open",
    "created_at": REGISTERED,
    "updated_at": REGISTERED,
    "version": 7,
    "inherits_trunk_access": inheritance.UNDECIDED,
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_decision_keeps_the_time_of_the_row_it_decides(tmp_path: Path) -> None:
    """Fails when the decision's statement writes the time of the decision into the
    registry row: a registry row older than its directory row would then read to the
    registrar as the newer of the two."""
    ch = KeptCH(tmp_path, ddl("code_repos"))
    await ch.insert("loom.code_repos", [STORED])
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    before = await repo.code_repo_row(ORG, BRANCH)
    assert before is not None and before["updated_at"] == REGISTERED
    assert not registry._newer(before, DIRECTORY)

    assert await repo._decide_inheritance(ORG, BRANCH, inheritance.YES)

    after = await repo.code_repo_row(ORG, BRANCH)
    assert after is not None
    rewritten = {"inherits_trunk_access", "version"}
    assert {k: v for k, v in after.items() if k not in rewritten} == {
        k: v for k, v in before.items() if k not in rewritten
    }
    assert after["inherits_trunk_access"] == inheritance.YES
    assert after["version"] > before["version"]
    assert not registry._newer(after, DIRECTORY)
    # A second decision finds no undecided row and writes nothing.
    assert not await repo._decide_inheritance(ORG, BRANCH, inheritance.NO)
    assert await repo.code_repo_row(ORG, BRANCH) == after


async def test_the_head_s_decision_sets_no_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the decision on the Postgres head sets `updated_at`."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetchval(self, sql: str, *args: Any) -> Any:
            sent.append((sql, args))
            return True

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        yield _Conn()

    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "unstorable", lambda _key: False)
    monkeypatch.setattr(pg_code_repos, "_copied", nothing)
    monkeypatch.setattr(pg_code_repos, "mark", nothing)
    monkeypatch.setattr(pg_mirrors, "owe", nothing)

    assert await pg_code_repos.decide_inheritance(ORG, BRANCH, inheritance.YES)

    ((sql, args),) = sent
    assert "SET inherits_trunk_access = $3, version = " in sql
    assert "updated_at" not in sql
    assert args == (ORG, BRANCH, inheritance.YES, inheritance.UNDECIDED)
