"""The value history `carried_by` reads decides which triples a live row keeps
(follow, the close of dropped facts, Undo): it must see a version written a moment
ago on another replica."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain import relation_map
from server.identity.domain.relations import RelationDef
from server.memory.app import graph_holders


class _StubCH:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.sql.append(sql)
        return []


@pytest.mark.asyncio
async def test_the_version_read_is_sequentially_consistent(monkeypatch) -> None:
    async def _unread(*_: Any) -> None:
        return None

    monkeypatch.setattr("server.identity.app.namespace_ontology.snapshot_or_none", _unread)
    ch = _StubCH()
    triple = ("user", "live_in", "paris")
    await graph_holders.carried_by(
        "o",
        "n",
        [{"id": "m1", "content_sha256": "new", "value": '"User lives in Rome."'}],
        {},
        {"m1": {triple: {"old"}}},
        ch=ch,
    )
    (sql,) = [s for s in ch.sql if "loom.memory_versions" in s]
    assert "select_sequential_consistency = 1" in sql


@pytest.mark.asyncio
async def test_an_old_value_is_read_with_each_form_of_the_verb(monkeypatch) -> None:
    # Fails when the old value is read for the stored form's words alone: with `client_of`
    # an alias of `customer_of`, the fact is stored as `custom_of`, and the restatement is
    # then judged on the whole old sentence, "not of Carol" included.
    rmap = relation_map.build([RelationDef("customer_of", aliases=("client_of",))])

    async def _snapshot(*_: Any) -> SimpleNamespace:
        return SimpleNamespace(relation_map=rmap)

    class _Versions(_StubCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            return [{"id": "m1", "sha": "old", "value": '"Acme is a client of Bob, not of Carol"'}]

    monkeypatch.setattr("server.identity.app.namespace_ontology.snapshot_or_none", _snapshot)
    triple = ("acme", "custom_of", "bob")
    held = await graph_holders.carried_by(
        "o",
        "n",
        [{"id": "m1", "content_sha256": "new", "value": '"Acme is a client of Bob"'}],
        {},
        {"m1": {triple: {"old"}}},
        ch=_Versions(),
    )
    assert held == {"m1": frozenset({triple})}
