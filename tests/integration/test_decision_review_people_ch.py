"""A decision's people under review on the real schema: a correction sets the owner and due
date as the reviewer's, records them on the review record and takes the former owner's tag
off the row, and an owner it sends as an email an account holds verified is linked, so the
`owner` filter finds the decision for the new owner alone and its proposed revision is the
new owner's under `participant_mine`; a person's confirm turns an owner and decision maker no person confirmed
`reviewed` with no decision version and the same content hash, which takes the decision out
of the default view and the badge, and a withdraw leaves them so; a correction of the text
alone confirms the unconfirmed people too and freezes the decision, so a later mined change
waits as a proposed revision; a person whose verified alias is on a meeting's participant
list confirms it with read access; and the decisions a person confirmed are theirs under
`participant_mine`, with their proposed revisions.

A defect these fail on: a people field stored with another basis than `reviewed` after a
review, a confirm that writes a decision version or leaves a lead, a former owner's tag kept,
a corrected owner stored as a name alone, a participant matched only by a verified email, or
a confirmed or owned decision's revision missing from the person's queue.

Decisions, meetings, edges, reviews and proposals are written and read in-process with
every fleet mark open and the fake model. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.memory.api.models_decision import CorrectFields
from server.memory.domain.decision_schema import OWNER_TAG
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_reviews
from server.operations.base import Role
from tests.integration import _lineage as lineage
from tests.integration import _reviews as rv
from tests.integration import _versions as versions
from tests.integration._resources import register_rows, unique_org

pytestmark = pytest.mark.asyncio

NS = versions.NS


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on purpose
    and every fleet mark open."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    rv.open_fleet(monkeypatch)
    return unique_org("review-people")


def _days_ago(n: int) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(days=n)


async def _people(org: str, key: str, agent: str) -> dict[str, Any]:
    """The people fields of the active record of `agent`'s decision `key`, with their bases."""
    recs = await versions.records_of(org, NS, key)
    (record,) = [r["record"] for r in recs.values() if r["state"] == "active"]
    names = ("owner", "owner_basis", "decision_maker", "decision_maker_basis", "due", "due_basis")
    return {n: record.get(n) for n in names}


async def _newest_review(org: str, mid: str) -> Any:
    return (await decision_reviews.records_of(org, [(NS, mid)])).get(mid)[-1]


async def test_a_correction_sets_the_owner_and_due_date_as_the_reviewers(org: str) -> None:
    """Fails when a correction's owner or due date is stored with another basis, when the
    review record does not name them or the reviewer, when the former owner's tag stays on
    the row, or when the decision still waits as a people lead."""
    from server.memory.store import lifecycle

    key, mid = await rv.recorded(org, NS, owner="Ann Lee")
    assert (await _people(org, key, rv.AGENT))["owner_basis"] == "asserted"
    former = f"{OWNER_TAG}k-ann"
    assert await lifecycle.write_versions_by_ids(
        org, [mid], lambda r: {"tags": [*r.tags, former]}, namespace=NS
    )
    seen = await rv.by_id(org, NS, mid)
    assert "correct" in seen.review_actions and seen.review_kinds == ["people_lead"]

    fields = CorrectFields(owner="Ben Ode", due=date(2027, 1, 15))
    out = await rv.review(org, NS, mid, "correct", fields=fields)
    assert out.stored_people is not None and "owner" in out.stored_people.unlinked
    stored = await _people(org, key, rv.AGENT)
    assert (stored["owner"], stored["owner_basis"]) == ("Ben Ode", "reviewed")
    assert (stored["due"], stored["due_basis"]) == ("2027-01-15", "reviewed")
    record = await _newest_review(org, mid)
    assert (record.action, record.fields, record.actor) == (
        "correct",
        ("owner", "due"),
        f"human:{rv.WRITER}",
    )
    assert former not in (await rv.head(org, NS, mid)).tags
    rows, _counts = await rv.queue(org, NS)
    assert mid not in rv.ids(rows)


async def test_a_confirm_turns_the_people_reviewed_without_a_version(org: str) -> None:
    """Fails when a confirm of a decision with an unconfirmed owner and decision maker
    writes a decision version, changes its hash, leaves either field unconfirmed or the
    decision in the default view or the badge, or when a withdraw undoes the people."""
    key, mid = await rv.mined(
        org, NS, "meeting", said=_days_ago(1), owner="Ben Ode", decision_maker="Dee Park"
    )
    rows, _counts = await rv.queue(org, NS)
    (row,) = [r for r in rows if r.memory_id == mid]
    assert row.kinds == ["unconfirmed", "people_lead"]
    before = (
        (await rv.head(org, NS, mid)).value,
        versions.active(await versions.records_of(org, NS, key)),
    )

    out = await rv.review(org, NS, mid, "confirm")
    after = (
        (await rv.head(org, NS, mid)).value,
        versions.active(await versions.records_of(org, NS, key)),
    )
    assert after == before  # the same text and the same decision version
    assert out.content_sha256 == await rv.sha(org, NS, mid)
    people = await _people(org, key, EXTRACTOR_AGENT)
    assert (people["owner_basis"], people["decision_maker_basis"]) == ("reviewed", "reviewed")
    assert (await _newest_review(org, mid)).fields == ("decision_maker", "owner")
    rows, counts = await rv.queue(org, NS)
    assert mid not in rv.ids(rows)
    badge, _entries = await rv.worklist(org, NS, "discussion_decision")
    assert badge.total == counts["total"]

    await rv.review(org, NS, mid, "withdraw")
    people = await _people(org, key, EXTRACTOR_AGENT)
    assert (people["owner_basis"], people["decision_maker_basis"]) == ("reviewed", "reviewed")


async def test_a_text_correction_confirms_the_people_and_freezes_the_decision(org: str) -> None:
    """Fails when a correction of the outcome alone leaves an unconfirmed owner as it was,
    or when a later mined change of the corrected decision replaces it instead of waiting
    as a proposed revision."""
    from server.memory.store import decision_proposals

    await versions.mine(org, NS, "design/a.md", versions.doc(versions.THREE))
    key = versions.key()
    mid = str((await versions.head(org, NS, key)).memory_id)
    assert (await rv.review(org, NS, mid, "confirm")).changed
    await rv.review(org, NS, mid, "withdraw")
    fields = CorrectFields(outcome="Writes retry four times with backoff.")
    assert (await rv.review(org, NS, mid, "correct", fields=fields)).changed

    report = await versions.mine(org, NS, "design/b.md", versions.doc(versions.FIVE))
    assert versions.action(report, key) == "proposal", report.records
    assert (await decision_proposals.pending_of(org, NS, [key]))[key]


async def _account(org: str, handle: str, email: str) -> None:
    """An SSO account: the identity provider verified its email."""
    from server.core.ch import get_client

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await register_rows(
        get_client(),
        [
            {
                "org": org,
                "namespace": f"home-{handle}",
                "owner_email": handle,
                "contact_email": email,
                "password_hash": "",
                "description": "",
                "tags": [],
                "active": True,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )


async def test_a_participant_known_by_a_verified_alias_confirms(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person whose verified alias, and none of whose verified emails, is on
    the meeting's participant list is not offered confirm with read access, or when their
    confirm is not recorded as a participant's."""
    from server.auth import alias_rows
    from server.knowledge.domain.discussion import Participant

    async def ready() -> None:
        return None

    monkeypatch.setattr(alias_rows, "require_fleet", ready)
    domain = f"{uuid.uuid4().hex[:8]}.example.com"
    alias = f"cy@meetings-{domain}"
    await _account(org, "cy", f"cy@{domain}")
    row, _ = await alias_rows.claim(org, "cy", alias, entered_by="ops")
    assert await alias_rows.prove(org, "cy", row.alias_id, alias) is not None
    uri = await lineage.add_meeting(org, NS, [Participant("Cy Lee", alias, "zoom-cy")])
    _key, mid = await rv.mined(org, NS, "meeting", uri=uri)

    seen = await rv.by_id(org, NS, mid, subject="cy", role=Role.VIEWER)
    assert seen.caller_participant and "confirm" in seen.review_actions
    with rv.person(org, NS, "cy", Role.VIEWER):
        from server.memory.api.models_decision import DecisionReviewInput
        from server.memory.app.decision_review import handle_decision_review

        out = await handle_decision_review(
            DecisionReviewInput(
                org=org,
                namespace=NS,
                memory_id=mid,
                action="confirm",
                if_match_sha256=seen.content_sha256,
            )
        )
    assert out.changed and out.participant


async def test_the_decisions_a_person_confirmed_are_theirs_with_their_revisions(
    org: str,
) -> None:
    """Fails when a proposed revision of a decision the caller confirmed is left out of
    their `participant_mine` list or count, or out of the badge."""
    key, mid = await rv.mined(org, NS, "chat", said=_days_ago(2))
    assert (await rv.review(org, NS, mid, "confirm")).changed
    await rv.propose(org, NS, key, "Ship the export on Monday", said=_days_ago(1))
    _other, theirs = await rv.mined(org, NS, "email", said=_days_ago(1))

    mine, counts = await rv.queue(org, NS, participant_mine=True)
    assert rv.ids(mine) == [mid] and mine[0].kinds == ["proposed_revision"]
    everyone, all_counts = await rv.queue(org, NS)
    assert set(rv.ids(everyone)) == {mid, theirs}
    assert all_counts["participant_items"] == counts["total"] == 1
    badge, _entries = await rv.worklist(org, NS, "discussion_decision")
    assert badge.total == len(everyone)


async def test_a_corrected_owner_is_linked_and_owns_the_decision(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a correction stores an owner sent as an email an account holds verified
    as a name alone, keeps the former owner's tag, leaves the `owner` filter finding the
    decision for the former owner, or leaves its proposed revision out of the new owner's
    `participant_mine` list and count."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import handle_memory_list
    from tests.integration._entity_person import open_entity_writes

    open_entity_writes(monkeypatch)
    domain = f"{uuid.uuid4().hex[:8]}.example.com"
    ann, ben = f"ann@{domain}", f"ben@{domain}"
    await _account(org, "ann", ann)
    await _account(org, "ben", ben)
    key, mid = await rv.mined(org, NS, "chat", said=_days_ago(2), owner=ann)
    former = {t for t in (await rv.head(org, NS, mid)).tags if t.startswith(OWNER_TAG)}
    assert former, "the extractor links an owner an account holds verified"

    out = await rv.review(org, NS, mid, "correct", fields=CorrectFields(owner=ben))
    people = out.stored_people
    assert people is not None and people.owner == ben and people.unlinked == []
    owners = {t for t in (await rv.head(org, NS, mid)).tags if t.startswith(OWNER_TAG)}
    assert owners and owners.isdisjoint(former), owners

    async def owned_by(person: str) -> set[str]:
        with rv.person(org, NS):
            listed = await handle_memory_list(
                MemoryListInput(org=org, namespace=NS, agent="*", owner=person)
            )
        return {e.memory_key for e in listed.entries}

    assert (await owned_by(ben), await owned_by(ann)) == ({key}, set())

    await rv.propose(org, NS, key, "Ship the export on Monday", said=_days_ago(1))
    _other, theirs = await rv.mined(org, NS, "email", said=_days_ago(1))
    mine, counts = await rv.queue(org, NS, subject="ben", participant_mine=True)
    assert rv.ids(mine) == [mid] and mine[0].kinds == ["proposed_revision"]
    assert counts["total"] == counts["participant_items"] == 1
    everyone, _ = await rv.queue(org, NS, subject="ann")
    assert {mid, theirs} <= set(rv.ids(everyone))
    gone, _ = await rv.queue(org, NS, subject="ann", participant_mine=True)
    assert mid not in rv.ids(gone)
