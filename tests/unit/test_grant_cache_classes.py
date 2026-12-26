"""A subject's grant map carries the field classes its live grants list per namespace,
from the one statement that reads its ranks, under either store."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import ch, grant_cache, pg

# The grant map's own read, not the suite's empty one.
pytestmark = pytest.mark.claim_cap


class _Client:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.sent: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.sent.append(sql)
        return self.row


async def test_clickhouse_folds_the_classes_of_the_held_live_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(
        {
            "grants": [
                ("support", 1, ["contact", "customer_id"]),
                ("sales", 2, []),
                ("old", 0, []),
            ],
            "spellings": ["sa:ci"],
            "held": ["sa:ci"],
        }
    )
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "get_client", lambda: client)
    found = await grant_cache._read("acme", "sa:ci")
    assert found.ranks == {"support": 1, "sales": 2, "old": 0}
    assert found.classes == {"support": frozenset({"contact", "customer_id"})}
    assert found.classes_on("sales") == frozenset()
    # One statement: a class counts only where the grant row admits.
    (sql,) = client.sent
    assert "groupUniqArrayArrayIf(field_classes, admits)" in sql


async def test_postgres_splits_the_classes_each_namespace_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return [
            {
                "held": ["sa:ci"],
                "capping": [],
                "namespaces": ["support", "sales"],
                "ranks": [1, 2],
                "classes": ["contact,customer_id,contact", ""],
                "expires_at": None,
            }
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    found = await grant_cache._read("acme", "sa:ci")
    assert found.ranks == {"support": 1, "sales": 2}
    assert found.classes == {"support": frozenset({"contact", "customer_id"})}
    assert "cardinality(field_classes) > 0" in sent[0]
