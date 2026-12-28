"""Proposed revisions on the real schema: `decision.review` accept writes the proposed record
as the decision's current version, said when it was stated, its unconfirmed people fields
`reviewed` and the proposal `accepted`, and decline leaves the decision as it is; a revision
of a version corrected since is served `stale`, refuses accept with
`proposed_revision_stale` and settles by a decline; both wait for the versions mark. A
sensitive decision's revision carries no words on the queue nor on `memory.get_by_id` with
`omit_high_value`, which writes no sensitive-read audit row, while the audited reads by id
and by key serve them with the hash an accept names.

A defect these fail on: an accept that writes the version at the review's time, leaves a
person unconfirmed or stores an `external` statement's words with the decision's class
alone, a decline that writes a version or a review record, a stale revision accepted over a
correction, a revision's words served where the decision's value is not, an omitted read
audited, or a `fields` list that cannot leave the revision out.

Decisions, edges, reviews and proposals are written and read in-process with every fleet
mark open. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import as_aware_utc
from server.core.errors import OverloadedError, PreconditionFailedError
from server.memory.api.models_decision import CorrectFields
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_proposals, decision_reviews
from tests.integration import _reviews as rv
from tests.integration import _versions as versions
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "proposals"
MONDAY = "Ship the export on Monday"


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> str:
    from server.core.ch import get_client

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    rv.open_fleet(monkeypatch)
    return unique_org("decision-proposals")


def _days_ago(n: int) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(days=n)


async def _confirmed(org: str, origin: str = "chat") -> tuple[str, str]:
    key, mid = await rv.mined(org, NS, origin, said=_days_ago(3), alternatives=["Wait", "Cancel"])
    assert (await rv.review(org, NS, mid, "confirm")).changed
    return key, mid


async def _proposal(org: str, key: str, proposal_id: str) -> Any:
    return await decision_proposals.by_id(org, (NS, EXTRACTOR_AGENT, "-", "-", key), proposal_id)


async def _records(org: str, mid: str) -> list[Any]:
    return (await decision_reviews.records_of(org, [(NS, mid)])).get(mid)


async def _active(org: str, key: str) -> dict[str, Any]:
    recs = await versions.records_of(org, NS, key)
    return recs[versions.active(recs)]


async def test_accept_writes_the_revision_and_decline_leaves_the_decision(org: str) -> None:
    """Fails when an accept writes the version at another time than the statement's,
    leaves an unconfirmed owner as it was, writes no `correct` record naming the changed
    fields alone (the alternatives it keeps, stored one per line and proposed as a list,
    among them) or leaves the proposal pending; or when a decline writes a version or a
    review record."""
    key, mid = await _confirmed(org)
    said = _days_ago(1)
    pid = await rv.propose(org, NS, key, MONDAY, said=said, owner="Ben Ode", owner_basis="asserted")
    out = await rv.review(org, NS, mid, "accept", proposed_revision_id=pid)
    assert out.changed and out.confirmation.state == "corrected"
    people = out.stored_people
    assert people is not None and (people.owner, people.owner_basis) == ("Ben Ode", "reviewed")
    record = await _active(org, key)
    assert record["record"]["outcome"] == MONDAY
    assert as_aware_utc(record["valid_at"]) == said
    assert MONDAY in (await rv.head(org, NS, mid)).value
    assert (await _proposal(org, key, pid)).state == "accepted"
    newest = (await _records(org, mid))[-1]
    assert (newest.action, newest.fields) == ("correct", ("outcome", "owner"))

    key, mid = await _confirmed(org, "email")
    before = (await rv.sha(org, NS, mid), len(await _records(org, mid)))
    pid = await rv.propose(org, NS, key, MONDAY, said=said)
    out = await rv.review(org, NS, mid, "decline", proposed_revision_id=pid)
    assert out.changed and out.review_id == ""
    assert (await rv.sha(org, NS, mid), len(await _records(org, mid))) == before
    assert (await _proposal(org, key, pid)).state == "declined"
    rows, _counts = await rv.queue(org, NS, kind="proposed_revision")
    assert rows == []


async def test_an_accepted_revision_stores_the_class_of_its_statement(org: str) -> None:
    """Fails when the proposal does not keep the class its statement declared, or when an
    accept of a revision an `external` statement proposed stores the version, its row or
    its record, with the class of the mined decision alone (`derived`), so the source's
    words are read as written in Loom."""
    key, mid = await _confirmed(org)
    pid = await rv.propose(org, NS, key, MONDAY, said=_days_ago(1), source_class="external")
    assert (await _proposal(org, key, pid)).source_class == "external"
    assert (await rv.review(org, NS, mid, "accept", proposed_revision_id=pid)).changed
    assert (await rv.head(org, NS, mid)).source_class == "external"
    record = await _active(org, key)
    assert (record["record"]["outcome"], record["source_class"]) == (MONDAY, "external")
    settled = await _proposal(org, key, pid)
    assert (settled.state, settled.source_class) == ("accepted", "external")


async def test_a_revision_of_a_corrected_version_is_stale_and_only_declines(org: str) -> None:
    """Fails when a revision proposed before a correction is not served stale with decline
    alone, when its changes name another field than it changes, when its accept is not
    refused `proposed_revision_stale`, or when its decline leaves it counted."""
    key, mid = await _confirmed(org)
    pid = await rv.propose(org, NS, key, MONDAY, said=_days_ago(1))
    seen = await rv.by_id(org, NS, mid)
    assert seen.proposed_revision is not None and not seen.proposed_revision.stale
    assert [c.field for c in seen.proposed_revision.changes] == ["outcome"]
    assert {"accept", "decline"} <= set(seen.review_actions)
    await rv.review(org, NS, mid, "correct", fields=CorrectFields(reasoning="The demo moved."))

    seen = await rv.by_id(org, NS, mid)
    revision = seen.proposed_revision
    assert revision is not None and revision.stale and revision.proposed_revision_id == pid
    assert "decline" in seen.review_actions and "accept" not in seen.review_actions
    assert seen.review_refusals["accept"] == "proposed_revision_stale"
    with pytest.raises(PreconditionFailedError) as refused:
        await rv.review(org, NS, mid, "accept", proposed_revision_id=pid)
    assert refused.value.to_detail()["reason"] == "proposed_revision_stale"
    assert (await rv.review(org, NS, mid, "decline", proposed_revision_id=pid)).changed
    rows, counts = await rv.queue(org, NS, kind="proposed_revision")
    assert rows == [] and counts["total"] == 0


async def test_accept_and_decline_wait_for_the_versions_mark(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revision is settled before every live server keeps decision versions."""
    from server.memory.app import decision_gates

    key, mid = await _confirmed(org)
    pid = await rv.propose(org, NS, key, MONDAY, said=_days_ago(1))

    async def behind() -> bool:
        return False

    monkeypatch.setattr(decision_gates, "versions_ready", behind)
    for action in ("accept", "decline"):
        with pytest.raises(OverloadedError) as refused:
            await rv.review(org, NS, mid, action, proposed_revision_id=pid)
        assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    assert (await _proposal(org, key, pid)).state == "pending"


async def _sensitive_reads(ch_client: Any, org: str, mid: str) -> int:
    """The `memory.sensitive_read` audit rows naming the decision, once the queue holds
    every row written so far."""
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
    return int(
        ch_client.query(
            "SELECT count() FROM loom.audit_log WHERE org = {org:String}"
            " AND event_type = 'memory.sensitive_read'"
            " AND JSONExtractString(subject, 'memory_id') = {mid:String}",
            parameters={"org": org, "mid": mid},
        ).result_rows[0][0]
    )


async def _audited(ch_client: Any, org: str, mid: str, want: int) -> int:
    for _ in range(25):
        if (n := await _sensitive_reads(ch_client, org, mid)) >= want:
            return n
        await asyncio.sleep(0.2)
    return await _sensitive_reads(ch_client, org, mid)


async def _sensitive(org: str) -> tuple[str, str]:
    """A confirmed decision whose row reads `high`."""
    from server.memory.store import lifecycle

    key, mid = await _confirmed(org)
    assert await lifecycle.write_versions_by_ids(
        org, [mid], lambda _r: {"sensitivity": "high"}, namespace=NS
    )
    return key, mid


async def test_a_sensitive_revision_follows_the_decisions_value(org: str, ch_client: Any) -> None:
    """Fails when a sensitive decision's revision is served with its words on the queue or
    on a read that omits the value, when such a read is audited, when the audited reads
    leave its words out, or when the hash they serve does not accept it."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get

    key, mid = await _sensitive(org)
    pid = await rv.propose(org, NS, key, MONDAY, said=_days_ago(1))

    (row,), _counts = await rv.queue(org, NS, kind="proposed_revision")
    assert (row.outcome, row.scenario, row.content_sha256) == ("", "", "")
    listed = row.proposed_revision
    assert listed is not None and [(c.field, c.current, c.proposed) for c in listed.changes] == [
        ("outcome", "", "")
    ]
    assert all(q.text == "" for q in listed.quotes)
    assert row.review_refusals["accept"] == "sensitive" and "decline" in row.review_actions

    omitted = await rv.by_id(org, NS, mid, omit_high_value=True, include_reviews=True)
    revision = omitted.proposed_revision
    assert omitted.content_sha256 == "" and revision is not None
    assert [(c.current, c.proposed) for c in revision.changes] == [("", "")]
    assert all(q.text == "" for q in revision.quotes)
    assert await _sensitive_reads(ch_client, org, mid) == 0

    full = await rv.by_id(org, NS, mid)
    revision = full.proposed_revision
    assert revision is not None and revision.changes[0].proposed == MONDAY
    assert revision.quotes[0].text == MONDAY and full.content_sha256
    assert await _audited(ch_client, org, mid, 1) == 1
    with rv.person(org, NS):
        by_key = await handle_memory_get(
            MemoryGetInput(org=org, namespace=NS, agent=EXTRACTOR_AGENT, memory_key=key)
        )
        trimmed = await handle_memory_get(
            MemoryGetInput(
                org=org,
                namespace=NS,
                agent=EXTRACTOR_AGENT,
                memory_key=key,
                fields=["value", "review_actions"],
            )
        )
    assert by_key.proposed_revision is not None
    assert by_key.proposed_revision.changes[0].proposed == MONDAY
    assert by_key.content_sha256 == full.content_sha256
    assert await _audited(ch_client, org, mid, 3) == 3  # each read by key serves the value
    dumped = trimmed.model_dump(exclude_none=True)
    assert "proposed_revision" not in dumped and "review_kinds" not in dumped

    out = await rv.review(
        org, NS, mid, "accept", proposed_revision_id=pid, if_match_sha256=full.content_sha256
    )
    assert out.changed and (await _proposal(org, key, pid)).state == "accepted"


async def test_a_sensitive_decision_without_a_revision_reads_without_one(
    org: str, ch_client: Any
) -> None:
    """Fails when a read that omits the value serves a revision the decision does not hold,
    errs, or is audited."""
    _key, mid = await _sensitive(org)
    out = await rv.by_id(org, NS, mid, omit_high_value=True, include_reviews=True)
    assert out.found and out.proposed_revision is None
    assert await _sensitive_reads(ch_client, org, mid) == 0
    assert json.loads(out.model_dump_json()).get("proposed_revision") is None
