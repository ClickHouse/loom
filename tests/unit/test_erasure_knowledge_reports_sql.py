"""A user erasure clears a maintainer from the knowledge reports they wrote on, run as real
SQL on clickhouse-local. An end user's token stamps `human:user:<id>`, while the erasure
names the user by the bare id and its aliases, so the writer match strips both prefixes.
A resolution with no target is the maintainer's words and goes with them. The reporter's
versions and words stay."""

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

NAMED = f"SELECT count() AS n FROM loom.knowledge_reports WHERE org = 'o' AND {REPORT_PERSON}"
FAQ = "See the billing FAQ."


def _version(
    report_id: str,
    version: int,
    actor: str,
    *,
    reason: str = "",
    reason_by: str = "",
    target_kind: str = "memory",
    resolution: str = "",
    related: tuple[str, ...] = (),
) -> str:
    links = ", ".join(f"'{r}'" for r in related)
    return (
        "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, state,"
        " target_kind, problem, related, reporter, reason, reason_by, resolution_revision,"
        " actor, created_at)"
        f" VALUES ('o', 'ns', '{report_id}', {version}, 'incorrect', 'open', '{target_kind}',"
        f" 'The price changed.', [{links}], 'alice', '{reason}', '{reason_by}',"
        f" '{resolution}', '{actor}', now64(3))"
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
        _version("r1", 2, "human:user:erin", reason="Which invoice?", reason_by="erin"),
        _version("r1", 3, "human:alice", reason="Which invoice?", reason_by="erin"),
        # erin only linked a related report: her name is the writer and nothing else.
        _version("r2", 1, "human:alice"),
        _version("r2", 2, "human:user:erin"),
    )
    erin = {"spellings": ["erin"]}
    assert (await ch.query_one(NAMED, erin))["n"] == 3

    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)

    assert (await ch.query_one(NAMED, erin))["n"] == 0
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


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_a_targetless_resolution_goes_with_its_author(tmp_path: Path) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_reports"),
        _version("r3", 1, "human:alice", target_kind=""),
        # erin resolved a missing-knowledge report in her own words; mark's link carried them.
        _version("r3", 2, "human:erin", target_kind="", resolution=FAQ, reason_by="erin"),
        _version(
            "r3", 3, "human:mark", target_kind="", resolution=FAQ, reason_by="erin", related=("r4",)
        ),
        # A target's resolution is the checked revision number, no one's words.
        _version("r4", 1, "human:alice"),
        _version("r4", 2, "human:erin", resolution="7"),
    )
    erin = {"spellings": ["erin"]}
    assert (await ch.query_one(NAMED, erin))["n"] == 3

    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)

    assert (await ch.query_one(NAMED, erin))["n"] == 0
    rows = await ch.query_all(
        "SELECT report_id, version, resolution_revision, reason_by, related, actor"
        " FROM loom.knowledge_reports ORDER BY report_id, version"
    )
    assert [
        (r["report_id"], r["version"], r["resolution_revision"], r["reason_by"], r["actor"])
        for r in rows
    ] == [
        ("r3", 1, "", "", "human:alice"),
        ("r3", 2, "", "", ""),
        ("r3", 3, "", "", "human:mark"),
        ("r4", 1, "", "", "human:alice"),
        ("r4", 2, "7", "", ""),
    ]
    assert rows[2]["related"] == ["r4"]
