"""A new per-item decision whose key its collection holds takes a key of its own, in this
process over HTTP (`_item_decisions`, before its copies are mined), as a per-item
decision a widening moved into the collection keeps its key: it is written at
`disambiguated(key, scope)`, so (collection, key) names one row, and the held decision
stays as it was. A decision of `eng` recorded on the wire keeps the key it derives
whatever the mirror holds, so its answer tells the writer nothing of the mirror; once
every live server runs migration 534, no write of this build leaves a key of the whole
collection in a mirror but a narrowing's move begun before then, every other key there
carrying a list origin's digest. `decision.record` over HTTP sets no key of its own.

A defect these fail on: a new per-item decision written at a key the collection holds; a
held decision revised or replaced by it; a wire decision's key that depends on what the
mirror holds; and a wire call that chooses its key. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app.decision import handle_decision_record
from server.memory.domain.decision_provenance import DecisionProvenance
from server.memory.domain.decision_scope import (
    Scope,
    decision_key,
    disambiguated,
    item_key,
    item_scope,
    scope_of,
)
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    CA,
    CB,
    ItemDecisions,
    masked,
    served,
    store_parts,
    unmined,
)
from tests.integration.per_item_world import ENG

pytestmark = pytest.mark.asyncio

# What the fake model reads from either copy.
CATEGORY, SCENARIO = "design:fake", "(untitled)"
HELD = "Held in the other store."


async def _hold(items: ItemDecisions, namespace: str, key: str, scope: Scope) -> None:
    """A live decision at `key` in `namespace`, as one moved there keeps its key."""
    await handle_decision_record(
        DecisionRecordInput(
            org=items.org,
            namespace=namespace,
            agent="mover",
            category=CATEGORY,
            scenario=SCENARIO,
            outcome=HELD,
            reasoning="It was moved here.",
        ),
        provenance=DecisionProvenance(),
        key=key,
        scope=scope,
        origin_item=items.a.uri if scope.per_item else "",
    )


async def _outcome(items: ItemDecisions, namespace: str, key: str) -> str:
    """The outcome of the active record at `key` in `namespace`."""
    rows = await items.store.query_all(
        "SELECT JSONExtractString(record_json, 'outcome') AS outcome"
        " FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " AND status = 'active'"
        " SETTINGS select_sequential_consistency = 1",
        {"org": items.org, "ns": namespace, "key": key},
    )
    return str(rows[0]["outcome"]) if rows else ""


async def test_an_expired_decision_kept_in_the_collection_answers_as_a_missing_key(
    unmined: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when the history of a high sensitivity decision moved to the collection
    gives away its retained revisions after expiry in the body or the database counts."""
    from server.memory.store import lifecycle

    key = item_key(CATEGORY, SCENARIO, CA)
    await _hold(unmined, ENG, key, scope_of(ENG))
    asked = {"namespace": ENG, "agent": "mover", "memory_key": key}
    missing = {**asked, "memory_key": item_key(CATEGORY, SCENARIO, CB)}
    first = await unmined.call("x", "memory.history", asked)
    (row,) = first["rows"]
    expired = datetime.now(UTC) - timedelta(minutes=1)
    assert await lifecycle.write_versions_by_ids(
        unmined.org,
        [row["memory_id"]],
        lambda _r: {"sensitivity": "high", "expires_at": expired},
        namespace=ENG,
    )
    for call in (unmined.send, unmined.rpc):
        hidden = await call("x", "memory.history", asked)
        absent = await call("x", "memory.history", missing)
        assert hidden.status_code == absent.status_code == 200
        assert masked(hidden, key) == masked(absent, missing["memory_key"])
        assert store_parts(hidden) == store_parts(absent) == []


async def test_a_wire_decisions_key_says_nothing_of_the_mirror(
    unmined: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when the key `decision.record` answers for a decision of the collection
    depends on what the mirror holds: a writer the mirror's item lists refuse would learn
    that the mirror holds a decision of the same category and scenario. The mirror here
    holds the plain key, which a narrowing's move leaves there only before every live
    server runs migration 534, or going on with a move begun before then: the closest a
    test comes to such a decision."""
    key = decision_key(CATEGORY, SCENARIO)
    await _hold(unmined, unmined.mirror, key, item_scope(ENG, unmined.mirror, CA, ""))
    body: dict[str, Any] = {
        "namespace": ENG,
        "agent": "planner",
        "category": CATEGORY,
        "scenario": SCENARIO,
        "outcome": "Recorded on the wire.",
        "reasoning": "A caller recorded it.",
        "key": item_key(CATEGORY, SCENARIO, CB),
    }
    out = await unmined.call("admin", "decision.record", body)
    assert out["memory_key"] == key, out
    assert "key" in out.get("ignored_args", []), out
    assert await _outcome(unmined, ENG, key) == "Recorded on the wire."
    assert await _outcome(unmined, ENG, disambiguated(key, scope_of(ENG))) == ""
    assert await _outcome(unmined, unmined.mirror, key) == HELD


async def test_a_mined_decision_keyed_as_one_in_the_collection_takes_its_own_key(
    unmined: ItemDecisions,  # noqa: F811
) -> None:
    key = item_key(CATEGORY, SCENARIO, CA)
    await _hold(unmined, ENG, key, scope_of(ENG))
    await unmined.mine()
    by_scope = {r["scope"]: k for k, r in (await unmined.decisions()).items()}
    moved = disambiguated(key, item_scope(ENG, unmined.mirror, CA, unmined.a.uri))
    assert by_scope == {CA: moved, CB: item_key(CATEGORY, SCENARIO, CB)}
    assert await _outcome(unmined, ENG, key) == HELD
