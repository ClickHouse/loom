"""The `capacity_class` check of ops.health: the deployment's size against the class a
platform admin declared, every published SLO's mark, and the run the next class needs."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import capacity_class as cc
from server.core import pg
from server.core.vectors.index.classes import sized_tables
from server.insights.api.models_ops import OpsHealthInput
from server.insights.app import ops as ops_mod
from server.settings import settings


class _CH:
    """Answers the class reading with `vectors`, or raises `error`; every other statement
    is an empty answer, so the other checks stay quiet."""

    def __init__(self, vectors: int = 0, error: Exception | None = None) -> None:
        self.vectors = vectors
        self.error = error
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        if "AS class_vectors" not in sql:
            return None
        self.reads.append((sql, dict(params or {})))
        if self.error is not None:
            raise self.error
        return {
            "class_vectors": self.vectors,
            "class_documents": 400_000,
            "class_namespaces": 2_300,
        }


def _health(monkeypatch: pytest.MonkeyPatch, ch: _CH, admitted: str) -> Any:
    import server.core.ch as _ch

    monkeypatch.setattr(_ch, "get_client", lambda: ch)
    monkeypatch.setattr(settings, "capacity_class", admitted)
    # With auth off the caller reads the deployment's figures (test_ops_health_deployment_figures).
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    return asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org="o")))


def _check(out: Any) -> Any:
    return next(c for c in out.checks if c.name == "capacity_class")


def test_10m_at_85_percent_warns_and_carries_the_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH(vectors=8_500_000)
    check = _check(_health(monkeypatch, ch, "10m"))
    j = cc.judge("10m", cc.Observed(8_500_000, 400_000, 2_300))
    assert check.status == "warn"
    assert check.data == cc.summary(j)
    assert check.detail == cc.detail(j)
    assert check.repair == cc.next_run(j)
    # One read, of part metadata and the namespaces table, bound to the corpus vector tables.
    [(sql, params)] = ch.reads
    assert "FROM system.parts" in sql and "loom.namespaces" in sql
    assert params["vector_tables"] == list(sized_tables()) and params["loom_db"]


def test_a_failed_read_fails_the_check_and_the_other_checks_still_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _health(monkeypatch, _CH(error=RuntimeError("system.parts away")), "10m")
    check = _check(out)
    assert check.status == "fail" and "system.parts away" not in check.detail
    assert "system.parts" in check.repair
    assert {"clickhouse_parts", "workers", "memory_text_indexes"} <= {c.name for c in out.checks}


@pytest.mark.parametrize("unanswered", ["clickhouse", "postgres"])
def test_a_failed_read_says_what_to_check_under_either_authority(
    monkeypatch: pytest.MonkeyPatch, unanswered: str
) -> None:
    """Fails when the failing check's repair leaves out a store its reading needs: the two
    ClickHouse tables of the statement, or Postgres, which under its authority names the
    orgs owing the registry a delivery before the statement is sent."""
    ch = _CH(error=RuntimeError("system.parts away") if unanswered == "clickhouse" else None)
    if unanswered == "postgres":

        async def away(sql: str, *args: Any) -> Any:
            raise RuntimeError("postgres away")

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "fetch", away)
    check = asyncio.run(ops_mod._capacity_class_check(ch, shown=True))
    assert check.status == "fail"
    assert check.repair == (
        "check SELECT on system.parts and loom.namespaces, and under the Postgres authority "
        "that Postgres answers"
    )
    # A Postgres that does not answer fails the check before the statement is sent.
    assert len(ch.reads) == (1 if unanswered == "clickhouse" else 0)


def test_no_class_admitted_is_ok_with_every_mark_not_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _check(_health(monkeypatch, _CH(vectors=8_500_000), ""))
    assert check.status == "ok" and check.repair == ""
    assert check.detail.startswith("no capacity class admitted")
    assert check.data["state"] == "none_admitted" and check.data["class"] is None
    assert {m["mark"] for m in check.data["slos"]} == {"not_admitted"}
