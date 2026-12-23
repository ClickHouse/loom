"""A decision of `inherits_trunk_access` keeps the registry row's `updated_at`. The
registrar orders that time against the directory row's to tell which row holds the newer
access (`registry._newer`), and a decision changes no access. The ClickHouse statement
runs on clickhouse-local against the real `loom.code_repos`; the Postgres head's has its
case in `tests/unit/test_pg_code_repos.py`."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from server.code.app.index import registry
from server.code.domain import inheritance
from server.code.store.index import CodeRepo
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
    """Fails when the decision's statement changes the registry row's `updated_at`: the
    order of the entry's two rows is the same after a decision as before it."""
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
