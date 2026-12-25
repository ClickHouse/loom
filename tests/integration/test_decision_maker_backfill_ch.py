"""The decision maker backfill on ClickHouse (`server.memory.app.decision_backfill`).
Decisions an older build mined store the extractor as their maker, and read as decided by
no one, with no basis. Once the backfill's turns have passed over the org, no record or
field row read with FINAL names the extractor, the turns queued no mutation, and the
record-time history keeps the stored value, which also reads as no one. A decision an agent
wrote keeps its maker and reads `self`.

Handlers run in-process; skips without LOOM_CH_HOST. The turns run on this test's org
alone: the pass's org walk and its fleet gate are unit tests
(tests/unit/test_decision_backfill.py)."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from server.core.ch import get_client
from server.memory.app import decision_backfill as backfill
from server.memory.domain.decision_people import MINING_PROCESS, read_people
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "decisions"
AGENT = "planner"


@pytest.fixture
async def org() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    return unique_org("dmaker")


async def _recorded(org: str, agent: str, scenario: str) -> str:
    """A decision `agent` recorded with no maker sent, so its record stores the agent as its
    maker, as an older build stored the extractor in every decision it mined; its key."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=NS,
            agent=agent,
            category="deploy",
            scenario=scenario,
            reasoning="A smaller change rolls back faster.",
            outcome="Weekly releases",
        )
    )
    return out.memory_key


async def _records(org: str) -> dict[str, dict[str, Any]]:
    """Each decision key's record as it stands (FINAL): its id, version and JSON."""
    rows = await get_client().query_all(
        "SELECT memory_key, toString(record_id) AS rid, version, record_json"
        " FROM loom.memory_records FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND schema_name = {schema:String}",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME},
    )
    return {
        str(r["memory_key"]): {
            "rid": str(r["rid"]),
            "version": int(r["version"]),
            "record": json.loads(r["record_json"]),
        }
        for r in rows
    }


async def _makers(org: str) -> list[str]:
    """The values of the org's decision maker field rows as they stand (FINAL)."""
    rows = await get_client().query_all(
        "SELECT value_string FROM loom.memory_record_fields FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND field_name = 'decision_maker'",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME},
    )
    return [str(r["value_string"]) for r in rows]


async def _mutations(org: str) -> int:
    """The mutations naming the org on the three record tables."""
    row = await get_client().query_one(
        "SELECT count() AS n FROM system.mutations WHERE database = 'loom'"
        " AND table IN ('memory_records', 'memory_record_fields', 'memory_record_versions')"
        " AND position(command, {org:String}) > 0",
        {"org": org},
    )
    return int((row or {}).get("n") or 0)


async def _backfilled(org: str) -> int:
    """The org's turns, two records a page, until a page comes back short; the records
    rewritten."""
    cursor, rewritten = backfill.START, 0
    while True:
        turn = await backfill.maker_backfill_turn(org, cursor, limit=2)
        assert not turn.left
        rewritten += turn.rewritten
        if turn.after is None:
            return rewritten
        cursor = turn.after


async def test_the_backfill_empties_the_extractor_as_maker_and_nothing_else(org: str) -> None:
    """Fails when a record the extractor mined still names it as its maker under FINAL
    after the backfill, in its JSON or its field row, when a mined decision reads as
    decided by someone before it, when the backfill queues a mutation or drops the
    record-time history, or when it changes a decision another writer recorded."""
    from server.memory.app.decision_versions_read import versions

    mined = [await _recorded(org, EXTRACTOR_AGENT, f"Release train {n}") for n in range(3)]
    own = await _recorded(org, AGENT, "Who signs off a release")
    before = await _records(org)
    for key in mined:
        assert before[key]["record"]["decision_maker"] == MINING_PROCESS
        (version,) = (await versions(org, NS, [key]))[key]
        assert version.people.decision_maker is None
        assert version.people.decision_maker_basis is None
    queued = await _mutations(org)

    assert await _backfilled(org) == len(mined)

    after = await _records(org)
    for key in mined:
        assert after[key]["rid"] == before[key]["rid"]
        assert after[key]["version"] > before[key]["version"]
        record = after[key]["record"]
        assert record["decision_maker"] == ""
        assert not record.get("decision_maker_basis") and not record.get("decision_maker_ref")
        assert {k: v for k, v in record.items() if not k.startswith("decision_maker")} == {
            k: v for k, v in before[key]["record"].items() if not k.startswith("decision_maker")
        }
    assert MINING_PROCESS not in await _makers(org)
    assert await _mutations(org) == queued
    assert await backfill.maker_backfill_turn(org) == backfill.Turn(None, 0, False)

    # The record-time history keeps what was stored, read as no one.
    key = mined[0]
    held = await get_client().query_one(
        "SELECT record_json FROM loom.memory_record_versions WHERE org = {org:String}"
        " AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND memory_key = {key:String} AND version = {v:UInt64} LIMIT 1",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME, "key": key, "v": before[key]["version"]},
    )
    assert held is not None
    record = json.loads(held["record_json"])
    assert record["decision_maker"] == MINING_PROCESS
    assert read_people(record, writer_agent=EXTRACTOR_AGENT).decision_maker is None

    assert after[own] == before[own]
    (version,) = (await versions(org, NS, [own]))[own]
    assert version.people.decision_maker is not None
    assert version.people.decision_maker.name == AGENT
    assert version.people.decision_maker_basis == "self"
