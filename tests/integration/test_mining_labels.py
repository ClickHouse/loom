"""The labels of mined decisions on the real schema: a decision mined from a document of a
namespace whose default label names another namespace carries that removal on its row,
its record and the record's field rows, stored in the namespace itself with the removal
entry written first, and one mined from a document of a namespace with no default label
carries nothing.

A defect these fail on: a decision mined for no request stored without the removals its
document passes on, which a reader who lacks the default label's namespace is then
served; a record or field row stored without its row's removals, which a record read then
serves to that reader; a removal stored on a row without its entry in the namespace's
summary; and a decision of a removal-only label stored in the derived shadow, where its
record is not kept.

Documents and decisions run in-process on this process's ClickHouse with the fake model,
which mines one decision from each section of two sentences or more, and with auth on:
with auth off every caller reads every namespace, so no row is labelled. The decision rows
are read from ClickHouse, so the cases skip under the Postgres authority. A decision from
a document whose label names a namespace is not mined (`test_decision_extract_repo.py`).
Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core import pg
from server.core.ch import get_client
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

URI = "design/storage.md"


async def _ready(migration: int) -> bool:
    return True


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, auth on, the fake model chosen on
    purpose (the extractor refuses one it fell back to), and every live build storing
    removals."""
    if pg.enabled():
        pytest.skip("the cases read the decision rows from ClickHouse")
    from server.core import instances
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    # This process sends no heartbeat: every build that serves the org runs this one.
    monkeypatch.setattr(instances, "fleet_at_cached", _ready)
    return unique_org("minelabels")


async def _decisions(org: str, namespace: str) -> list[dict[str, Any]]:
    """The extractor's live decision rows under `namespace` and its derived shadow, with
    their label columns."""
    from server.core.naming import shadow_of

    rows = await get_client().query_all(
        """SELECT namespace, memory_key, input_namespaces, reach_removed, label_set_id
        FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace IN {names:Array(String)}
          AND agent = {agent:String} AND memory_type = 'decision' AND tombstoned_at IS NULL
        ORDER BY memory_key
        SETTINGS select_sequential_consistency = 1""",
        {"org": org, "names": [namespace, shadow_of(namespace)], "agent": EXTRACTOR_AGENT},
    )
    return [dict(r) for r in rows]


async def _record_removals(
    org: str, namespace: str, keys: list[str]
) -> tuple[list[list[str]], list[list[str]]]:
    """The removals of the active record at each of `keys` under `namespace`, and those of
    each of their field rows."""
    params = {"org": org, "ns": namespace, "keys": keys}
    records = await get_client().query_all(
        """SELECT record_id, reach_removed FROM loom.memory_records FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)} AND status = 'active'
          AND tombstoned_at IS NULL
        ORDER BY memory_key
        SETTINGS select_sequential_consistency = 1""",
        params,
    )
    fields = await get_client().query_all(
        """SELECT reach_removed FROM loom.memory_record_fields FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND record_id IN {ids:Array(UUID)}
        SETTINGS select_sequential_consistency = 1""",
        {**params, "ids": [r["record_id"] for r in records]},
    )
    return [list(r["reach_removed"]) for r in records], [list(f["reach_removed"]) for f in fields]


async def _removal_entries(org: str, namespace: str) -> set[tuple[str, int, str]]:
    """The removal entries the namespace's summary holds: (namespace, incarnation, rule)."""
    rows = await get_client().query_all(
        """SELECT removed_namespace, incarnation, rule FROM loom.label_removals FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        SETTINGS select_sequential_consistency = 1""",
        {"org": org, "ns": namespace},
    )
    return {(str(r["removed_namespace"]), int(r["incarnation"]), str(r["rule"])) for r in rows}


async def test_a_decision_carries_the_removal_of_its_documents_default_label(org: str) -> None:
    from server.auth import namespace_labels
    from server.auth.namespace_labels import NamespaceLabelFacts

    tag = uuid.uuid4().hex[:6]
    labelled, plain, held = f"team-{tag}", f"notes-{tag}", f"leads-{tag}"
    # Every reader of `labelled` must also read `held`.
    await namespace_labels.put_settings(org, labelled, NamespaceLabelFacts(default_label=(held,)))
    for namespace in (labelled, plain):
        await lineage.add(org, namespace, URI)
        assert len(await lineage.mine(org, namespace, URI)) == 2

    removal = f"{held}#0:default_label"
    mined = await _decisions(org, labelled)
    assert len(mined) == 2
    for row in mined:
        # In the namespace itself, beside its record: a removal alone names no namespace.
        assert row["namespace"] == labelled
        assert (list(row["input_namespaces"]), int(row["label_set_id"])) == ([], 0)
        assert list(row["reach_removed"]) == [removal]
    assert await _removal_entries(org, labelled) == {(held, 0, "default_label")}
    # Its record and each field row carry the row's removals, so a record read leaves
    # the record out as it leaves out the row.
    records, fields = await _record_removals(org, labelled, [r["memory_key"] for r in mined])
    assert records == [[removal]] * 2
    assert fields and fields == [[removal]] * len(fields)

    unlabelled = await _decisions(org, plain)
    assert len(unlabelled) == 2
    assert [(r["namespace"], list(r["reach_removed"])) for r in unlabelled] == [(plain, [])] * 2
    records, fields = await _record_removals(org, plain, [r["memory_key"] for r in unlabelled])
    assert records == [[]] * 2
    assert fields and fields == [[]] * len(fields)
