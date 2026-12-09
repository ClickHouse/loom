"""The Flow page's tool activity is per namespace, writes
count every way an agent populates a namespace, and a cross-namespace recall
is a read that actually fanned out."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.app.me_routes import (
    _SHARING_RECALL_OPS,
    _SHARING_WRITE_OPS,
    _fold_sharing_agent_rows,
)
from server.operations.registry import ALL_OPERATIONS


def test_sharing_ops_are_registry_ops_and_cover_the_real_write_paths() -> None:
    names = {op.name for op in ALL_OPERATIONS}
    assert set(_SHARING_WRITE_OPS) <= names
    assert set(_SHARING_RECALL_OPS) <= names
    # the plugins' capture path, a seeded namespace, typed records, knowledge
    for op in (
        "observe.record",
        "memory.set_from_messages",
        "memory.record.write",
        "knowledge.add",
    ):
        assert op in _SHARING_WRITE_OPS
    assert not set(_SHARING_WRITE_OPS) & set(_SHARING_RECALL_OPS)


def test_fold_keeps_namespace_rows_and_sums_per_agent() -> None:
    rows = [
        {
            "agent": "-",
            "namespace": "code-clickhouse",
            "writes": 0,
            "recalls": 44000,
            "cross_ns": 0,
        },
        {"agent": "claude-code", "namespace": "team", "writes": 12, "recalls": 30, "cross_ns": 4},
        {
            "agent": "claude-code",
            "namespace": "code-clickhouse",
            "writes": 0,
            "recalls": 5,
            "cross_ns": 0,
        },
    ]
    agents, per_ns = _fold_sharing_agent_rows(rows)
    assert per_ns[1] == {
        "agent": "claude-code",
        "namespace": "team",
        "writes": 12,
        "recalls": 30,
        "cross_namespace_recalls": 4,
    }
    assert agents == [
        {"agent": "-", "writes": 0, "recalls": 44000, "cross_namespace_recalls": 0},
        {"agent": "claude-code", "writes": 12, "recalls": 35, "cross_namespace_recalls": 4},
    ]


def test_fold_of_nothing_is_two_empty_lists() -> None:
    assert _fold_sharing_agent_rows([]) == ([], [])


class _GrantsCH:
    """`local` granted to the single user, `team` to someone else; no activity."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        if "SELECT namespace, role, granted_at" in sql:
            assert params is not None and params["subs"] == ["you"]
            return [{"namespace": "local", "role": "admin", "granted_at": "2026-01-01"}]
        if "any(role)" in sql:
            return [
                {"namespace": "local", "role": "admin", "granted_at": "2026-01-01"},
                {"namespace": "team", "role": "admin", "granted_at": "2026-01-01"},
            ]
        if "uniqExact(subject)" in sql:
            return [{"namespace": "local", "members": 1}]
        return []


def test_the_single_user_sees_its_quiet_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the Sharing page of a server without sign-in drops a namespace the single
    user holds a grant on because it had little recent activity, or lists another
    subject's namespace from the whole org's grants."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.identity.app import me_callers
    from server.identity.app.me_routes import me_router
    from server.settings import settings

    ch = _GrantsCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def aliases(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(me_callers, "subject_aliases_of", aliases)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(settings, "auth_required", False)
    app = FastAPI()
    app.include_router(me_router)
    answer = TestClient(app).get("/v1/me/sharing-summary")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["subject"] == "you"
    assert [n["namespace"] for n in body["namespaces"]] == ["local"]
    assert body["totals"]["namespaces"] == 1
    assert not any("test-suite" in sql for sql in ch.sql)
