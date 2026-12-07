"""A user erasure clears a maintainer from the knowledge reports they wrote on, run as real
SQL on clickhouse-local. A version's `actor` is the token's principal, such as an end
user's `human:user:<id>` or a service account's `process:sa:<name>`, and `written_by` the
person it stands for, which the erasure matches. A resolution with no target is the
maintainer's words and goes with them. The reporter's versions and words stay."""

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


def _versions(*rows: str) -> str:
    """Every version in one part, not folded on insert: the test reads each version, and a
    later local process may merge separate parts down to each report's newest."""
    return (
        "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, state,"
        " target_kind, problem, related, reporter, reason, reason_by, resolution_revision,"
        " actor, written_by, created_at) SETTINGS optimize_on_insert = 0 VALUES " + ", ".join(rows)
    )


def _version(
    report_id: str,
    version: int,
    actor: str,
    writer: str,
    *,
    reason: str = "",
    reason_by: str = "",
    target_kind: str = "memory",
    resolution: str = "",
    related: tuple[str, ...] = (),
) -> str:
    links = ", ".join(f"'{r}'" for r in related)
    return (
        f"('o', 'ns', '{report_id}', {version}, 'incorrect', 'open', '{target_kind}',"
        f" 'The price changed.', [{links}], 'alice', '{reason}', '{reason_by}',"
        f" '{resolution}', '{actor}', '{writer}', now64(3))"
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
        _versions(
            _version("r1", 1, "human:alice", "alice"),
            # erin asked for evidence without taking the report; alice's version carries it.
            _version("r1", 2, "human:user:erin", "erin", reason="Which invoice?", reason_by="erin"),
            _version("r1", 3, "human:alice", "alice", reason="Which invoice?", reason_by="erin"),
            # erin only linked a related report: her name is the writer and nothing else.
            _version("r2", 1, "human:alice", "alice"),
            _version("r2", 2, "human:user:erin", "erin"),
            # erin linked another through her service account, whose principal is not her name.
            _version("r5", 1, "human:alice", "alice"),
            _version("r5", 2, "process:sa:erin-bot", "erin"),
        ),
    )
    erin = {"spellings": ["erin"]}
    assert (await ch.query_one(NAMED, erin))["n"] == 4

    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)

    assert (await ch.query_one(NAMED, erin))["n"] == 0
    rows = await ch.query_all(
        "SELECT report_id, version, problem, reason, reason_by, actor, written_by"
        " FROM loom.knowledge_reports ORDER BY report_id, version"
    )
    assert [
        (r["report_id"], r["version"], r["actor"], r["written_by"], r["reason_by"]) for r in rows
    ] == [
        ("r1", 1, "human:alice", "alice", ""),
        ("r1", 2, "", "", ""),
        ("r1", 3, "human:alice", "alice", ""),
        ("r2", 1, "human:alice", "alice", ""),
        ("r2", 2, "", "", ""),
        ("r5", 1, "human:alice", "alice", ""),
        ("r5", 2, "", "", ""),
    ]
    assert {r["reason"] for r in rows} == {""}
    assert {r["problem"] for r in rows} == {"The price changed."}


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_a_targetless_resolution_goes_with_its_author(tmp_path: Path) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_reports"),
        _versions(
            _version("r3", 1, "human:alice", "alice", target_kind=""),
            # erin resolved a missing-knowledge report in her own words; mark's link carried them.
            _version(
                "r3", 2, "human:erin", "erin", target_kind="", resolution=FAQ, reason_by="erin"
            ),
            _version(
                "r3",
                3,
                "human:mark",
                "mark",
                target_kind="",
                resolution=FAQ,
                reason_by="erin",
                related=("r4",),
            ),
            # A target's resolution is the checked revision number, no one's words.
            _version("r4", 1, "human:alice", "alice"),
            _version("r4", 2, "human:erin", "erin", resolution="7"),
        ),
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


class _Counted:
    """Every count finds one row, so each step submits its mutation."""

    async def query_one(self, sql: str, **_: Any) -> dict[str, int]:
        return {"n": 1}


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_no_report_erasure_is_keyed_by_a_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting a memory, a document or a source deletes no report: a report leaves with
    its reporter's erasure or its namespace's, so no step selects rows by what they are
    about. What the scrub assigns is not a selection."""
    from server.erasure.store import mutations

    wheres: list[str] = []

    async def record(table: str, *, mutation: str = "", where: str, **kw: Any) -> None:
        wheres.append(where)

    monkeypatch.setattr(mutations, "run_mutation", record)
    monkeypatch.setattr(mutations, "run_lightweight_delete", record)
    ch: Any = _Counted()
    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)
    await ledger_steps.delete_knowledge_reports_by_namespace("o", "ns", ch=ch)
    # The user's delete and scrub, and the namespace's delete.
    assert len(wheres) == 3
    assert not [w for w in wheres if "target_" in w]
