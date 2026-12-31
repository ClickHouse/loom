"""`namespace.get` against fakes: the registry row it reads, with no tag registry, guide or
document rules, for the tests that drive the handler without ClickHouse."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.identity.api.models import NamespaceGetInput, NamespaceGetOutput
from server.identity.app import namespace as ns_handler
from server.knowledge.api.models_anchors import DocumentRulesOut

NOW = datetime(2026, 9, 28, 8, 0, 0)
# Columns the fake answers only when the statement names them, so a test of them fails when
# the statement drops them.
_NAMED_ONLY = frozenset({"daily_user_cost_cap_usd", "budget_alert_inbox"})


def registry_row(classification: str = "standard", **kw: Any) -> dict[str, Any]:
    """The registry row of namespace `n` as `namespace.get` reads it, with `kw` over it."""
    return {
        "namespace": "n",
        "kind": "memory",
        "owner_email": "o@example.com",
        "description": "",
        "tags": [],
        "active": 1,
        "conversation_logging_enabled": 0,
        "capture_generation_io": None,
        "coverage_sweep": None,
        "consolidation_enabled": 0,
        "daily_cost_cap_usd": 0.0,
        "conflict_threshold": None,
        "retention_days": 0,
        "warm_days": 0,
        "visibility": "private",
        "requires_approval": 0,
        "join_policy": "inherit",
        "retrieval_defaults": "",
        "rerank_endpoint": "",
        "classify_endpoint": "",
        "default_conflict_policy": "",
        "proposal_policy": "",
        "classification": classification,
        "created_at": NOW,
        "updated_at": NOW,
        **kw,
    }


class RegistryCH:
    """The handler's ClickHouse: `query_one` answers `row` (None: no row), each column of
    `_NAMED_ONLY` only when the statement names it; the statement lands in `sql`."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.sql = ""

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.sql = sql
        if self.row is None:
            return None
        return {k: v for k, v in self.row.items() if k not in _NAMED_ONLY or k in sql}


def wire_namespace_get(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None) -> RegistryCH:
    """`namespace.get` reads `row` (None: no row), no tag registry, no guide and no document
    rules; returns the fake ClickHouse."""
    ch = RegistryCH(row)
    monkeypatch.setattr(ns_handler, "get_client", lambda: ch)

    async def _no_types(org: str, namespace: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr("server.memory.app.namespace_types.list_type_configs", _no_types)

    async def _no_guide(org: str, namespaces: list[str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(ns_handler.namespace_guides, "summaries", _no_guide)

    async def _no_rules(org: str, namespace: str) -> DocumentRulesOut:
        return DocumentRulesOut(namespace=namespace)

    monkeypatch.setattr(ns_handler.document_rules, "served_of", _no_rules)
    return ch


async def get_namespace(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None
) -> NamespaceGetOutput:
    """`namespace.get` of o/n on `row`, wired as `wire_namespace_get` wires it."""
    wire_namespace_get(monkeypatch, row)
    return await ns_handler.handle_namespace_get(NamespaceGetInput(org="o", namespace="n"))
