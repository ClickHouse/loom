"""A labelled write's label state in a real ClickHouse: `labels.record_write` stores the
set under the shadow and each removal entry once, with sequential reads seeing them, the
loader reads the set back, and a shadow's condition past the id bound runs as a subquery
of `loom.label_sets`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import ch, label_scope
from server.core.label_scope import AdmitContext, LabelScope
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    labels._known_sets.clear()
    labels._known_removals.clear()
    yield connected
    labels._known_sets.clear()
    labels._known_removals.clear()
    await connected.disconnect()


async def _count(client: Any, table: str, org: str) -> int:
    rows = await client.query_all(
        f"SELECT count() AS n FROM {table} FINAL WHERE org = {{org:String}}", {"org": org}
    )
    return int(rows[0]["n"])


async def test_a_labelled_write_stores_its_set_and_removal_once(client: Any) -> None:
    org = unique_org("shadow")
    label = LabelSet(("r1#0", "r2#0"), ("e1#0:everyone",), "bot", "agent")
    await labels.record_write(org, "c", label, actor="sa:x")
    assert await _count(client, "loom.label_sets", org) == 1
    assert await _count(client, "loom.label_removals", org) == 1
    held = await labels.label_sets.removal_entries(org, "c", [("e1", 0, "everyone")])
    assert held == {("e1", 0, "everyone"): (0, False)}
    labels._known_sets.clear()
    labels._known_removals.clear()
    await labels.record_write(org, "c", label, actor="sa:x")  # the summary holds it live
    assert await _count(client, "loom.label_removals", org) == 1
    sets = await namespace_labels.shadow_sets(org, ["c~derived"])
    assert sets["c~derived"] == (namespace_labels.ShadowSet(label.label_set_id, ("r1#0", "r2#0")),)


async def test_a_shadow_past_the_id_bound_reads_its_sets_in_a_subquery(client: Any) -> None:
    org = unique_org("shadow")
    label = LabelSet(("r1#0",), (), "bot", "agent")
    await labels.record_write(org, "c", label, actor="sa:x")
    ids = (label.label_set_id, *range(1, label_scope.SHADOW_IDS_BOUND_MAX + 1))
    scope = LabelScope(
        targets=("c",),
        shadows={"c~derived": ids},
        org=org,
        admit=AdmitContext(frozenset({"r1#0"})),
    )
    params: dict[str, Any] = {"org": org}
    condition = label_scope.namespaces_sql(scope, params)
    assert "loom.label_sets" in condition
    sql = f"SELECT count() AS n FROM loom.memory FINAL WHERE org = {{org:String}} AND {condition}"
    rows = await client.query_all(sql, params)
    assert int(rows[0]["n"]) == 0
    withheld = dict(params)
    held = LabelScope(
        targets=("c",),
        withhold={"c~derived": ids},
        org=org,
        admit=AdmitContext(frozenset()),
        caller_admit=AdmitContext(frozenset({"r1#0"})),
    )
    counted = label_scope.withheld_sql(held, withheld)
    sql = f"SELECT countIf({counted}) AS n FROM loom.memory FINAL WHERE org = {{org:String}}"
    rows = await client.query_all(sql, withheld)
    assert int(rows[0]["n"]) == 0
