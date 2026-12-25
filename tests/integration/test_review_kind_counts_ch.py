"""The review queue's counts on the real schema: for each review kind, `decision.review_queue`
counts the rows its filter lists, paged to the end, and the `discussion_decision` count of
`namespace.worklist` equals the rows of the queue's default view, where a confirmed decision
with a pending proposed revision, a stale one and a recorded decision with an asserted owner
are listed beside an unconfirmed mined one; a revision said before the window leaves both and
`older_total` names it. The open decisions whose owner left are counted by the worklist's
`decision_owner_inactive` entries, a decision dated long ago among them, and listed by the
queue under `kind=owner_inactive`.

A defect these fail on: a count and a list read from different key sets, a kind's window
applied to another kind, a confirmed decision dropped before its proposed revision is read,
a recorded decision left out of the default view, a stale revision dropped or offered
`accept`, or an owner who left windowed.

Decisions, edges, reviews and proposals are written and read in-process with every fleet
mark open. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.memory.app import decision_owners
from server.memory.app.decision_owners import Inactive, InactiveOwners
from server.memory.domain.decision_schema import OWNER_TAG
from tests.integration import _reviews as rv
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "reviews"


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> str:
    from server.core.ch import get_client

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    rv.open_fleet(monkeypatch)
    return unique_org("review-counts")


def _days_ago(n: int) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(days=n)


async def _confirmed(org: str, origin: str) -> tuple[str, str]:
    key, mid = await rv.mined(org, NS, origin, said=_days_ago(3))
    assert (await rv.review(org, NS, mid, "confirm")).changed
    return key, mid


async def test_each_kind_counts_the_rows_its_filter_lists(org: str) -> None:
    """Fails when a kind's count and its rows differ, when the worklist badge counts other
    rows than the default view lists, or when a decision is listed under a kind it does
    not wait for."""
    _key, unconfirmed = await rv.mined(org, NS, "meeting", said=_days_ago(1))
    key, revised = await _confirmed(org, "chat")
    await rv.propose(org, NS, key, "Ship the export on Monday.", said=_days_ago(10))
    key, stale = await _confirmed(org, "email")
    await rv.propose(org, NS, key, "Ship the export next week.", said=_days_ago(2), stale=True)
    key, old = await _confirmed(org, "issue")
    await rv.propose(org, NS, key, "Ship the export in March.", said=_days_ago(40))
    await _confirmed(org, "document")  # waits for nothing
    _key, lead = await rv.recorded(org, NS, owner="Ann Lee")

    rows, counts = await rv.queue(org, NS)
    assert sorted(rv.ids(rows)) == sorted([unconfirmed, revised, stale, lead])
    assert counts["total"] == len(rows)
    badge, _entries = await rv.worklist(org, NS, "discussion_decision")
    assert badge.total == len(rows)
    by_id = {r.memory_id: r for r in rows}
    assert by_id[unconfirmed].kinds == ["unconfirmed"] and by_id[unconfirmed].origin == "meeting"
    assert by_id[revised].kinds == ["proposed_revision"] and by_id[revised].origin == "chat"
    assert by_id[lead].kinds == ["people_lead"] and by_id[lead].origin == "recorded"
    assert by_id[lead].owner == "Ann Lee" and by_id[lead].owner_basis == "asserted"
    revision = by_id[stale].proposed_revision
    assert revision is not None and revision.stale
    assert "decline" in by_id[stale].review_actions
    assert by_id[stale].review_refusals.get("accept") == "proposed_revision_stale"

    expected = {
        "proposed_revision": {revised, stale},
        "unconfirmed": {unconfirmed},
        "people_lead": {lead},
    }
    for kind, wanted in expected.items():
        listed, counted = await rv.queue(org, NS, kind=kind)
        assert set(rv.ids(listed)) == wanted, kind
        assert counted["total"] == len(listed), kind

    listed, counted = await rv.queue(org, NS, memory_key=key)
    assert listed == [] and counted["older_total"] == 1
    listed, _counted = await rv.queue(org, NS, memory_key=key, window_days=0)
    assert rv.ids(listed) == [old] and listed[0].kinds == ["proposed_revision"]


async def test_the_owner_left_entries_count_the_rows_of_their_kind(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the sum of the worklist's `decision_owner_inactive` entries differs from
    the rows `kind=owner_inactive` lists, when a confirmed or a long-ago decision is left
    out, when the kind is windowed, when a row names only the kind its filter asked for,
    or when the default view lists a decision for its owner alone."""
    from server.memory.store import lifecycle

    gone = "k-cy"
    left = InactiveOwners((Inactive((gone,), _days_ago(30)),), owner_tags={f"{OWNER_TAG}{gone}": 1})

    async def inactive_keys(org: str) -> InactiveOwners:
        return left

    monkeypatch.setattr(decision_owners, "inactive_keys", inactive_keys)
    _key, waiting = await rv.mined(org, NS, "meeting", said=_days_ago(1))
    _key, confirmed = await _confirmed(org, "chat")
    _key, long_ago = await rv.recorded(org, NS, said=_days_ago(90))
    owned = [waiting, confirmed, long_ago]

    def tagged(row: Any) -> dict[str, Any]:
        return {"tags": [*row.tags, f"{OWNER_TAG}{gone}"]}

    for mid in owned:
        assert await lifecycle.write_versions_by_ids(org, [mid], tagged, namespace=NS)

    rows, counts = await rv.queue(org, NS, kind="owner_inactive")
    assert sorted(rv.ids(rows)) == sorted(owned)
    assert counts["total"] == len(rows) and counts["older_total"] == 0
    by_id = {r.memory_id: r for r in rows}
    assert by_id[waiting].kinds == ["unconfirmed", "owner_inactive"]
    assert by_id[waiting].kind == "unconfirmed"
    assert by_id[confirmed].kinds == by_id[long_ago].kinds == ["owner_inactive"]
    counted, entries = await rv.worklist(org, NS, "decision_owner_inactive")
    assert counted.total == len(entries) == 1
    assert sum(e.open_count or 0 for e in entries) == len(rows)
    default, _counts = await rv.queue(org, NS)
    assert rv.ids(default) == [waiting]
    assert default[0].kinds == ["unconfirmed", "owner_inactive"]
