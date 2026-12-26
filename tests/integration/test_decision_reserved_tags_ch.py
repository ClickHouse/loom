"""The people tags of a decision row on the real schema (docs/architecture/decision-lineage.md):
`decision:owner:<key>` and `decision:maker:<key>` are written by the decision row writer
alone, from the record it writes, and no wire write stores one.

- A people tag sent on `decision.record`, `memory.set`, `memory.bulk_set`, `memory.update`
  or `memory.update_by_id`, in any case, is not stored; the call's other tags are.
  `memory.append_batch` takes no tags.
- The row of a record whose people have person keys holds exactly their people tags;
  `memory.set` at its key with people tags of its own and `memory.update_by_id` setting
  other tags keep them, `decision.outcome` writes them again, and a record naming another
  owner replaces the owner's tag.
- A people tag a client stored on an older build gives way to the people tags of the next
  record `decision.record` writes at its key.
- Once every live server runs the revision migration, each `decision.record` and
  `decision.outcome` stamps `revision`: the key's previous revision plus one, which the
  record history answers; before it nothing is stamped.

The operations run over HTTP in this process with sign-in off, and the decision row writer
in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.core.ch import get_client
from server.memory.domain.decision_schema import PEOPLE_FAMILY
from tests.integration import _decision_people as people
from tests.integration import _in_process
from tests.integration._decision_people import AGENT, DECISION, NS
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FORGED = ["decision:owner:forged", "Decision:Maker:Forged", "release"]


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A fresh org on this process's client, with every live replica past the people marks."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    if pg.enabled():
        pytest.skip("the cases read the stored rows from ClickHouse")
    async with _in_process.stores():
        people.marks(monkeypatch)
        yield unique_org("decision-tags")


def _people_tags(tags: list[str]) -> list[str]:
    return [t for t in tags if t.lower().startswith(PEOPLE_FAMILY)]


async def _memory_id(org: str, key: str) -> str:
    row = await get_client().query_one(
        "SELECT toString(memory_id) AS id FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND agent = {agent:String} AND memory_key = {key:String}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": org, "ns": NS, "agent": AGENT, "key": key},
    )
    assert row is not None, key
    return str(row["id"])


@pytest.mark.parametrize(
    "op",
    ["decision.record", "memory.set", "memory.bulk_set", "memory.update", "memory.update_by_id"],
)
async def test_no_wire_write_stores_a_people_tag(
    org: str, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a tag under `decision:owner:` or `decision:maker:` that a caller sends, in
    any case, is stored, or the call's other tags are not."""
    ident = {"org": org, "namespace": NS, "agent": AGENT}
    key = f"note_{op.replace('.', '_')}"
    async with people.served(monkeypatch) as client:
        if op == "decision.record":
            body = {**DECISION, "org": org, "namespace": NS, "scenario": people.scenario()}
            key = (await people.over_http(client, op, {**body, "tags": FORGED}))["memory_key"]
        elif op == "memory.bulk_set":
            entry = {
                "memory_key": key,
                "value": "The release train leaves on Fridays.",
                "tags": FORGED,
            }
            await people.over_http(client, op, {**ident, "entries": [entry]})
        else:
            sent = {**ident, "memory_key": key, "value": "The release train leaves on Fridays."}
            await people.over_http(
                client, "memory.set", {**sent, "tags": [] if "update" in op else FORGED}
            )
            if op == "memory.update":
                await people.over_http(client, op, {**ident, "memory_key": key, "tags": FORGED})
            elif op == "memory.update_by_id":
                memory_id = await _memory_id(org, key)
                await people.over_http(
                    client, op, {"org": org, "memory_id": memory_id, "tags": FORGED}
                )
    tags = await people.tags(org, key)
    assert "release" in tags and _people_tags(tags) == [], (op, tags)


KEYED = "decision:release:who_runs_the_export_rollout"


async def _write_keyed(org: str, owner_key: str) -> None:
    """The decision at KEYED through the decision row writer, its maker keyed `m1` and its
    owner `owner_key`, as a record whose people have person keys stores them."""
    from server.memory.app import decision

    payload = {
        **{k: v for k, v in DECISION.items() if k != "agent"},
        "scenario": "Who runs the export rollout",
        "decision_maker": "Ben Ode",
        "decision_maker_ref": json.dumps({"name": "Ben Ode", "keys": ["m1"], "group": ""}),
        "decision_maker_basis": "reviewed",
        "owner": "Ana Ruiz",
        "owner_ref": json.dumps({"name": "Ana Ruiz", "keys": [owner_key], "group": ""}),
        "owner_basis": "reviewed",
    }
    await decision._write_decision(
        org=org,
        namespace=NS,
        agent=AGENT,
        user_id="-",
        session_id="-",
        run_id="",
        key=KEYED,
        payload=payload,
        tags=["decision", *FORGED],
        valid_at=None,
        files=None,
        source_class=None,
        source_resource_id="",
    )


async def test_a_wire_set_on_a_decision_keeps_the_people_tags_written(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.set` at a decision's key stores people tags it sends, in any case,
    or drops the ones the decision row writer wrote."""
    await _write_keyed(org, "k1")
    async with people.served(monkeypatch) as client:
        await people.over_http(
            client,
            "memory.set",
            {
                "org": org,
                "namespace": NS,
                "agent": AGENT,
                "memory_key": KEYED,
                "memory_type": "decision",
                "value": "Ana Ruiz runs the export rollout.",
                "tags": FORGED,
            },
        )
    tags = await people.tags(org, KEYED)
    assert "release" in tags and sorted(_people_tags(tags)) == [
        "decision:maker:m1",
        "decision:owner:k1",
    ]


async def test_the_row_holds_the_people_tags_of_the_record_it_writes(org: str) -> None:
    """Fails when the row of a record whose people have person keys holds other people tags
    than theirs, when `memory.update_by_id` setting other tags drops them, when
    `decision.outcome` does not write them again, or when a record naming another owner
    leaves the earlier owner's tag."""
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app import decision
    from server.memory.app.update import handle_memory_update_by_id

    await _write_keyed(org, "k1")
    assert sorted(_people_tags(await people.tags(org, KEYED))) == [
        "decision:maker:m1",
        "decision:owner:k1",
    ]
    await handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=org, memory_id=await _memory_id(org, KEYED), tags=["shipped"])
    )
    kept = await people.tags(org, KEYED)
    assert "shipped" in kept and sorted(_people_tags(kept)) == [
        "decision:maker:m1",
        "decision:owner:k1",
    ]
    await decision.handle_decision_outcome(
        DecisionOutcomeInput(org=org, namespace=NS, memory_key=KEYED, realized_outcome="Shipped")
    )
    assert sorted(_people_tags(await people.tags(org, KEYED))) == [
        "decision:maker:m1",
        "decision:owner:k1",
    ]
    await _write_keyed(org, "k2")
    assert sorted(_people_tags(await people.tags(org, KEYED))) == [
        "decision:maker:m1",
        "decision:owner:k2",
    ]


async def test_a_client_people_tag_gives_way_to_the_next_record(org: str) -> None:
    """Fails when a people tag a client stored on an older build, which a write setting
    other tags keeps, survives the next `decision.record` at its key."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record
    from server.memory.store import lifecycle

    inp = DecisionRecordInput(org=org, namespace=NS, scenario=people.scenario(), **DECISION)
    key = (await handle_decision_record(inp)).memory_key
    memory_id = await _memory_id(org, key)
    held = [*await people.tags(org, key), "decision:owner:x"]
    # Written as a new version of the stored row, as an older build stored the tag.
    assert await lifecycle.write_versions_by_ids(
        org, [memory_id], lambda _row: {"tags": held}, namespace=NS
    )
    assert "decision:owner:x" in await people.tags(org, key)
    await handle_decision_record(inp.model_copy(update={"outcome": "Ship the export at once"}))
    assert _people_tags(await people.tags(org, key)) == []


async def test_each_record_write_stamps_the_next_revision(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record written before the revision mark carries a revision, or one
    written after it does not carry the key's previous revision plus one, which the record
    history answers."""
    from server.memory.api.models_decision import DecisionOutcomeInput, DecisionRecordInput
    from server.memory.app.decision import handle_decision_outcome, handle_decision_record
    from server.memory.store import records

    inp = DecisionRecordInput(org=org, namespace=NS, scenario=people.scenario(), **DECISION)
    people.marks(monkeypatch, on=False)
    key = (await handle_decision_record(inp)).memory_key
    assert (await people.stored(org, key)).get("revision") is None
    people.marks(monkeypatch)
    await handle_decision_record(inp.model_copy(update={"outcome": "Ship the export at once"}))
    revised: list[Any] = [(await people.stored(org, key))["revision"]]
    await handle_decision_outcome(
        DecisionOutcomeInput(org=org, namespace=NS, memory_key=key, realized_outcome="Shipped")
    )
    revised.append((await people.stored(org, key))["revision"])
    assert revised == [2, 3]
    history = await records.decision_record_history(org, NS, [key])
    assert history[key].ordinal == 3
