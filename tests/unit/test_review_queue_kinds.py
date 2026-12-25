"""decision.review_queue's review kinds (`server.memory.app.review_queue`): each row names
what its decision waits for, a pending proposed revision with its changes and source, a
mined decision no person confirmed, or an owner no person confirmed; a recorded decision
is listed under no item; a row whose kinds the reads no longer find is dropped; and a
`kind` asks the page for that kind alone."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from server.memory.app import decision_trust
from server.memory.app import review_queue as rq
from server.memory.domain.lineage import Quote
from server.memory.store import review_queue as store
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import DecisionRecord
from tests.unit.test_review_queue import NOW, NS, _list, _Queue, _row, queued

pytestmark = pytest.mark.asyncio


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    async def origins(org: str, cites: Any) -> dict[str, str]:
        return dict.fromkeys(cites, "email")

    monkeypatch.setattr(decision_trust, "fallback_origins", origins)
    yield from queued(monkeypatch)


def _record(row: Any, body: dict[str, Any], rid: str = "rec-1") -> DecisionRecord:
    return DecisionRecord(
        row.memory_key,
        json.dumps(body),
        NOW - timedelta(days=3),
        False,
        rid,
        (row.agent, row.user_id, row.session_id),
    )


def _proposal(row: Any, base: str = "rec-1") -> Proposal:
    said = NOW - timedelta(days=1)
    return Proposal(
        key=(row.namespace, row.agent, row.user_id, row.session_id, row.memory_key),
        proposal_id="p1",
        base_record_id=base,
        record_json=json.dumps({"outcome": "Ship on Monday", "category": "release"}),
        said_at=said,
        doc_namespace=NS,
        source_uri="mail://t1",
        doc_user_id="u1",
        quotes=(Quote("ship on monday", None, "", None, None, None, ""),),
        state="pending",
        decided_by="",
        decided_at=None,
        created_at=said,
        version=2,
    )


def _recorded(queue: _Queue, n: int, kinds: tuple[str, ...], **over: Any) -> Any:
    """A decision a person recorded, listed with `kinds` under no item."""
    row = _row(n, agent="planner", source_resource_id="", **over)
    queue.heads[str(row.memory_id)] = row
    queue.keys.append(
        store.QueueKey(
            memory_key=row.memory_key,
            memory_id=str(row.memory_id),
            doc_namespace="",
            source_uri="",
            origin="recorded",
            item_time=NOW - timedelta(days=n),
            has_flags=False,
            caller_item=False,
            kinds=kinds,
            agent="planner",
        )
    )
    return row


async def test_a_recorded_decisions_revision_is_listed_with_its_changes(queue: _Queue) -> None:
    row = _recorded(queue, 1, ("proposed_revision",))
    queue.decisions.append(_record(row, {"outcome": "Ship on Friday", "category": "release"}))
    queue.proposals[row.memory_key] = [_proposal(row)]
    queue.writer = True
    out = await _list()
    (served,) = out.rows
    assert (served.kind, served.kinds, served.origin) == (
        "proposed_revision",
        ["proposed_revision"],
        "recorded",
    )
    assert served.item.title == "" and served.quote is None
    rev = served.proposed_revision
    assert rev is not None and not rev.stale
    assert [(c.field, c.current, c.proposed) for c in rev.changes] == [
        ("outcome", "Ship on Friday", "Ship on Monday")
    ]
    assert rev.source.origin == "email" and rev.quotes[0].text == "ship on monday"
    assert {"accept", "decline"} <= set(served.review_actions)


async def test_a_sensitive_rows_revision_holds_no_words_and_takes_no_accept(
    queue: _Queue,
) -> None:
    row = _recorded(queue, 1, ("proposed_revision",), sensitivity="high")
    queue.decisions.append(_record(row, {"outcome": "Ship on Friday"}))
    queue.proposals[row.memory_key] = [_proposal(row)]
    queue.writer = True
    (served,) = (await _list()).rows
    rev = served.proposed_revision
    assert rev is not None and rev.changes[0].field == "outcome"
    assert rev.changes[0].current == rev.changes[0].proposed == rev.quotes[0].text == ""
    assert served.review_refusals.get("accept") == "sensitive"
    assert "decline" in served.review_actions


async def test_a_people_lead_is_listed_until_a_person_confirms_the_owner(queue: _Queue) -> None:
    row = _recorded(queue, 2, ("people_lead",))
    queue.decisions.append(
        _record(row, {"outcome": "Ship", "owner": "Ann", "owner_basis": "field"})
    )
    (served,) = (await _list()).rows
    assert served.kinds == ["people_lead"] and served.owner == "Ann"
    assert served.use_guidance is not None
    assert "people_unconfirmed" in served.use_guidance.reasons
    queue.decisions[0] = _record(
        row, {"outcome": "Ship", "owner": "Ann", "owner_basis": "reviewed"}
    )
    assert (await _list()).rows == []


async def test_a_revision_decided_since_the_page_drops_its_kind(queue: _Queue) -> None:
    row = _recorded(queue, 1, ("proposed_revision", "people_lead"))
    queue.decisions.append(
        _record(row, {"outcome": "Ship", "owner": "Ann", "owner_basis": "field"})
    )
    (served,) = (await _list()).rows
    assert served.kinds == ["people_lead"] and served.proposed_revision is None


async def test_a_kind_asks_the_page_for_that_kind_alone(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    async def inactive_keys(org: str) -> Any:
        asked.append(org)
        return type("Left", (), {"owner_tags": {"decision:owner:k1": 1}})()

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    await _list(kind="people_lead", origin="email")
    f = queue.queue_calls[-1][0]
    assert (f.kinds, f.origins) == (("people_lead",), ("email",)) and asked == []
    await _list(kind="owner_inactive")
    assert queue.queue_calls[-1][0].kinds == ("owner_inactive",) and asked == ["o"]
