"""The knowledge, code, tracker, password-link and cost-cap reads of the namespace
registry: under the Postgres authority each reads the registry's Postgres head and sends
no ClickHouse statement on its mirror; under ClickHouse-only each sends its ClickHouse
statement and opens no Postgres connection. The SQL itself runs in
tests/integration/test_registry_plane_reads_pg.py."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import repos
from server.code.app.index import ingest_pass
from server.code.domain.index import repos as configured
from server.core import ch, pg
from server.identity.app import password_link
from server.knowledge.store import conversations, legal_holds, sources
from server.observability import budget
from server.settings import settings
from server.tracker.app import sources as tracker_sources

ORG = "acme"


class Seams:
    """The statements each store was sent, and the rows each answers."""

    def __init__(self) -> None:
        self.ch: list[tuple[str, dict[str, Any]]] = []
        self.pg: list[str] = []
        self.head: list[dict[str, Any]] = []
        self.spend: list[dict[str, Any]] = []

    def registry_reads(self) -> list[str]:
        return [sql for sql, _ in self.ch if "loom.namespaces" in sql]

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.pg.append(sql)
        return list(self.head)

    async def fetchval(self, sql: str, *args: Any) -> bool:
        self.pg.append(sql)
        return bool(self.head)


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seams]:
    out = Seams()

    async def query_one(client: Any, sql: str, params: Any = None, **kwargs: Any) -> None:
        out.ch.append((sql, dict(params or kwargs.get("params") or {})))

    async def query_all(client: Any, sql: str, params: Any = None, **kwargs: Any) -> list[Any]:
        out.ch.append((sql, dict(params or kwargs.get("params") or {})))
        return list(out.spend)

    monkeypatch.setattr(ch.CHClient, "query_one", query_one)
    monkeypatch.setattr(ch.CHClient, "query_all", query_all)
    monkeypatch.setattr(pg, "fetch", out.fetch)
    monkeypatch.setattr(pg, "fetchval", out.fetchval)
    monkeypatch.setattr(
        configured, "configured_repos", lambda: [SimpleNamespace(org=ORG, namespace="repo")]
    )
    return out


def _reads() -> dict[str, Callable[[], Awaitable[Any]]]:
    return {
        "conversations.namespace_logging_enabled": lambda: conversations.namespace_logging_enabled(
            ORG, "ns"
        ),
        "legal_holds.namespace_retention_days": lambda: legal_holds.namespace_retention_days(
            ORG, "ns"
        ),
        "sources.directory_row": lambda: sources.directory_row(ORG, "ns"),
        "sources.inactive_namespaces": lambda: sources.inactive_namespaces([(ORG, "ns")]),
        "sources.is_agent_home": lambda: sources.is_agent_home(ORG, "ns", tag="t", agent="a"),
        "sources.trust_made": lambda: sources.trust_made(ORG, "ns", prefix="p", claim_tag="c"),
        "ingest_pass._inactive_namespaces": ingest_pass._inactive_namespaces,
        "repos._policy_rows": lambda: repos._policy_rows(ch.get_client(), [(ORG, "repo")]),
        "tracker.sources._directory_rows": lambda: tracker_sources._directory_rows(ORG, ["ns"]),
        "password_link.sso_accounts": lambda: password_link.sso_accounts("a@example.com", ORG),
        "budget._read": lambda: budget._read([(ORG, "ns")], users="capped"),
    }


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_postgres_each_read_asks_the_head(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    await _reads()[name]()
    assert seams.registry_reads() == []
    assert any("FROM loom.namespaces" in sql for sql in seams.pg), seams.pg


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_clickhouse_only_each_read_sends_its_statement(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await _reads()[name]()
    assert seams.pg == []
    assert seams.registry_reads(), seams.ch


async def test_the_directory_reads_answer_from_the_head_rows(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.head = [{"active": True, "owner_email": "ns", "conversation_logging_enabled": True}]
    assert await sources.directory_row(ORG, "ns") == sources.DirectoryRow(False, True)
    assert await conversations.namespace_logging_enabled(ORG, "ns") is True
    seams.head = [{"active": False, "owner_email": "ns"}]
    assert await sources.directory_row(ORG, "ns") == sources.DirectoryRow(True, False)
    seams.head = [{"org": ORG, "namespace": "repo"}]
    assert await ingest_pass._inactive_namespaces() == {(ORG, "repo")}
    assert await sources.inactive_namespaces([(ORG, "repo")]) == {(ORG, "repo")}
    seams.head = []
    assert await sources.directory_row(ORG, "ns") == sources.DirectoryRow(False, False)
    assert await conversations.namespace_logging_enabled(ORG, "ns") is False
    assert await legal_holds.namespace_retention_days(ORG, "ns") == 0
    assert not await sources.is_agent_home(ORG, "ns", tag="t", agent="a")
    assert seams.registry_reads() == []


async def test_a_key_postgres_cannot_store_reads_no_row(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await sources.inactive_namespaces([(ORG, "bad\x00")]) == set()
    assert seams.pg == []


async def test_the_caps_are_the_heads_and_the_spend_is_read_apart(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "default_daily_user_cost_cap_usd", 0.0)
    capped, plain, unknown = (ORG, "capped"), (ORG, "plain"), (ORG, "unknown")
    caps = {"daily_cost_cap_usd": 5.0, "daily_user_cost_cap_usd": 2.0, "budget_alert_inbox": "ops"}
    seams.head = [
        {"org": ORG, "namespace": "capped", **caps},
        {"org": ORG, "namespace": "plain", **caps, "daily_user_cost_cap_usd": 0.0},
    ]
    seams.spend = [
        {"org": ORG, "namespace": "capped", "scope": "n", "operation": "op", "user_id": "",
         "spent": 1.5},
        {"org": ORG, "namespace": "capped", "scope": "u", "operation": "op", "user_id": "bob",
         "spent": 0.5},
        {"org": ORG, "namespace": "plain", "scope": "t", "operation": "op", "user_id": "",
         "spent": 0.25},
    ]  # fmt: skip
    read = await budget._read([capped, plain, unknown], users="capped")
    ((sql, params),) = seams.ch
    assert sql == budget._SPEND_SQL
    assert params == {"pairs": [capped, plain, unknown], "read": [capped]}
    assert read[capped].policy == caps
    assert read[capped].ops == {"op": 1.5} and read[capped].users == {"bob": 0.5}
    assert read[plain].ops == {"op": 0.25} and read[plain].users is None
    assert read[unknown].policy == {} and read[unknown].users is None

    seams.ch.clear()
    await budget._read([capped, plain], users="none")
    assert seams.ch[0][1]["read"] == []
