"""A user erasure clears an end-user maintainer from the knowledge reports they wrote on,
run as real SQL on clickhouse-local. An end user's token stamps `human:user:<id>`, while
the erasure names the user by the bare id and its aliases, so the writer match strips
both prefixes. The reporter's versions and words stay."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server.core import lease_writes
from server.erasure.store import steps_ledgers as ledger_steps
from server.erasure.store.predicates import REPORT_PERSON
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _version(report_id: str, version: int, actor: str, reason_by: str = "") -> str:
    reason = "Which invoice?" if reason_by else ""
    return (
        "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, state,"
        " problem, reporter, reason, reason_by, actor, created_at)"
        f" VALUES ('o', 'ns', '{report_id}', {version}, 'incorrect', 'open',"
        f" 'The price changed.', 'alice', '{reason}', '{reason_by}', '{actor}', now64(3))"
    )


@pytest.fixture
def unfenced(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def fenced(name: str, **_: Any) -> AsyncIterator[Callable[[bool], None]]:
        yield lambda _uncertain: None

    monkeypatch.setattr(lease_writes, "fenced", fenced)


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_an_end_user_maintainer_is_cleared_from_every_version(tmp_path: Path) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_reports"),
        _version("r1", 1, "human:alice"),
        # erin asked for evidence without taking the report; alice's version carries it.
        _version("r1", 2, "human:user:erin", reason_by="erin"),
        _version("r1", 3, "human:alice", reason_by="erin"),
        # erin only linked a related report: her name is the writer and nothing else.
        _version("r2", 1, "human:alice"),
        _version("r2", 2, "human:user:erin"),
    )
    named = f"SELECT count() AS n FROM loom.knowledge_reports WHERE org = 'o' AND {REPORT_PERSON}"
    erin = {"spellings": ["erin"]}
    assert (await ch.query_one(named, erin))["n"] == 3

    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)

    assert (await ch.query_one(named, erin))["n"] == 0
    rows = await ch.query_all(
        "SELECT report_id, version, problem, reason, reason_by, actor"
        " FROM loom.knowledge_reports ORDER BY report_id, version"
    )
    assert [(r["report_id"], r["version"], r["actor"], r["reason_by"]) for r in rows] == [
        ("r1", 1, "human:alice", ""),
        ("r1", 2, "", ""),
        ("r1", 3, "human:alice", ""),
        ("r2", 1, "human:alice", ""),
        ("r2", 2, "", ""),
    ]
    assert {r["reason"] for r in rows} == {""}
    assert {r["problem"] for r in rows} == {"The price changed."}
