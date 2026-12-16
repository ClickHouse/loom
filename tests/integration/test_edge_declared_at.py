"""Edges against a live ClickHouse keep when they were first declared: a re-affirm, a plain
re-link of a live edge, a decision recorded again and a move write the edge again with
the stored `declared_at`; a re-link after a removal declares it again; an edge stored
without a declaration, as an older build writes it, gets none from a re-affirm.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("edge-declared")
AGENT = "claude-code"
DECISION = "decisions/ledger-locking"
RENAMED = "decisions/ledger-lock-order"
ASSUMPTION = "assumption/pg-row-locks"


@pytest.fixture
async def ns() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    await get_client().connect()
    namespace = f"edge-declared-{uuid.uuid4().hex[:8]}"
    await _set(namespace, ASSUMPTION, "Billing uses Postgres row locks for ledger writes.")
    await _set(namespace, DECISION, "Take the row lock before the balance update.")
    return namespace


async def _set(namespace: str, key: str, value: str) -> Any:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    return await handle_memory_set(
        MemorySetInput(org=ORG, namespace=namespace, agent=AGENT, memory_key=key, value=value)
    )


async def _link(namespace: str, **fields: Any) -> Any:
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.ops import handle_memory_link

    base = {"from_key": DECISION, "to_key": ASSUMPTION, "relation": "depends_on"}
    return await handle_memory_link(
        MemoryLinkInput(org=ORG, namespace=namespace, **{**base, **fields})
    )


async def _edge(namespace: str, from_key: str = DECISION) -> dict[str, Any]:
    """The stored `depends_on` edge from `from_key` to the assumption, as FINAL reads it."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        """
        SELECT created_at, declared_at, tombstoned_at FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND from_key = {key:String}
          AND to_key = {to:String} AND relation = 'depends_on'
        """,
        params={"org": ORG, "ns": namespace, "key": from_key, "to": ASSUMPTION},
    )
    assert len(rows) == 1
    return rows[0]


async def _rewritten(
    namespace: str, then: dict[str, Any], from_key: str = DECISION
) -> dict[str, Any]:
    """The stored edge, checked to be a write later than `then`."""
    edge = await _edge(namespace, from_key)
    assert edge["created_at"] > then["created_at"]
    return edge


async def test_a_reaffirm_a_relink_and_a_move_keep_the_first_declaration(ns: str) -> None:
    from server.memory.api.models_move import MemoryMoveInput
    from server.memory.app.move import handle_memory_move

    await _link(ns)
    first = await _edge(ns)
    declared = first["declared_at"]
    # Declared to the microsecond at the write, whose time is stored to the second.
    assert declared is not None and declared.replace(microsecond=0) == first["created_at"]
    await asyncio.sleep(1.1)
    assert (await _link(ns, reaffirm=True)).watches_upstream
    reaffirmed = await _rewritten(ns, first)
    assert reaffirmed["declared_at"] == declared
    await asyncio.sleep(1.1)
    await _link(ns, explanation="the lock order still rests on it")
    assert (await _rewritten(ns, reaffirmed))["declared_at"] == declared

    out = await handle_memory_move(
        MemoryMoveInput(org=ORG, namespace=ns, agent=AGENT, from_key=DECISION, to_key=RENAMED)
    )
    assert [e.to_key for e in out.edges_carried] == [ASSUMPTION]
    assert (await _edge(ns, RENAMED))["declared_at"] == declared
    removed = await _edge(ns)
    assert removed["tombstoned_at"] is not None and removed["declared_at"] == declared


async def test_a_relink_of_a_removed_edge_declares_it_again(ns: str) -> None:
    await _link(ns)
    first = await _edge(ns)
    await asyncio.sleep(1.1)
    await _link(ns, tombstone=True)
    removed = await _edge(ns)
    assert removed["tombstoned_at"] is not None and removed["declared_at"] == first["declared_at"]
    await asyncio.sleep(1.1)
    await _link(ns)
    assert (await _rewritten(ns, removed))["declared_at"] > first["declared_at"]


async def test_a_decision_recorded_again_keeps_its_depends_on_declaration(ns: str) -> None:
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    fields = {
        "category": "design:ledger",
        "scenario": "how ledger writers order their locks",
        "reasoning": "row locks serialize writers on one balance",
        "outcome": "take the row lock before the balance update",
        "depends_on": [ASSUMPTION],
    }
    record = DecisionRecordInput(org=ORG, namespace=ns, agent=AGENT, **fields)
    key = (await handle_decision_record(record)).memory_key
    first = await _edge(ns, key)
    assert first["declared_at"] is not None
    await asyncio.sleep(1.1)
    await handle_decision_record(record)
    assert (await _rewritten(ns, first, key))["declared_at"] == first["declared_at"]


async def test_an_edge_an_older_build_wrote_gets_no_declaration_from_a_reaffirm(ns: str) -> None:
    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now

    # An older build's insert names no `declared_at`, so the column reads NULL.
    await get_client().insert(
        "loom.operator_edges",
        [
            {
                "org": ORG,
                "namespace": ns,
                "from_key": DECISION,
                "to_key": ASSUMPTION,
                "relation": "depends_on",
                "author": "ana",
                "created_at": naive_utc_now().replace(microsecond=0),
            }
        ],
    )
    first = await _edge(ns)
    assert first["declared_at"] is None
    await asyncio.sleep(1.1)
    await _link(ns, reaffirm=True)
    assert (await _rewritten(ns, first))["declared_at"] is None
