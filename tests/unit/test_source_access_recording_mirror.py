"""The read of a recording source's copies kept for each meeting's attendees
(`source_access.ReadPlan`): under a fresh listing row a reader its access list names is
admitted, and a viewer of the namespace it does not name, a member of a group it names, a
service token and a token that reads for another are not; a listing row older than
knowledge_source_acl_stale_seconds admits nobody. The meeting store reports no group
membership and the source reads none, so a group admits only a reader whose membership a
row of the source holds, which none does. Over the plan tests' fixture, with a meeting
copy's address and list."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from typing import Any

import pytest

from server.auth.reader_identity import ReaderIdentity
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList, to_json
from tests.unit.test_source_access_plan import MIRROR, NOW, SID, candidate
from tests.unit.test_source_access_plan import world as world  # the fixture

URI = f"https://api.zoom.us/v2/meetings/T2pSyKNWQ7aRT1uh5IqkRQ%3D%3D/recordings#{SID}"
GROUP = "team@example.com"


@pytest.fixture
def copy(world: dict[str, Any]) -> dict[str, Any]:
    """The plan fixture's copy at a meeting's address, its list naming the meeting's host,
    the fixture's reader as its one participant, and a group, as the recording turn
    writes it."""
    access = AccessList(
        emails=("host@example.com", "lee@example.com"),
        groups=(GROUP,),
        checked_at=(NOW - timedelta(days=30)).isoformat(),
    )
    world["doc"] |= {"source_uri": URI, "access_json": to_json(access)}
    return world


async def _admitted() -> int:
    plan = await app.prepare("acme", ["docs"])
    return len(await plan.check([candidate(source_uri=URI)], chunks=True))


async def test_an_attendee_is_admitted_however_long_ago_the_list_was_read(
    copy: dict[str, Any],
) -> None:
    assert await _admitted() == 1


async def test_a_viewer_who_did_not_attend_is_not_admitted(copy: dict[str, Any]) -> None:
    copy["reader"].return_value = ReaderIdentity("kim", frozenset({"kim@example.com"}), frozenset())
    assert await _admitted() == 0


async def test_a_member_of_a_named_group_is_admitted_only_by_held_membership(
    copy: dict[str, Any],
) -> None:
    copy["reader"].return_value = ReaderIdentity("kim", frozenset({"kim@example.com"}), frozenset())
    assert await _admitted() == 0
    # The group is asked for, with its source's over-cap row.
    assert copy["groups"].await_args.args[1] == [(MIRROR, SID, ""), (MIRROR, SID, GROUP)]
    # The membership row a recording source never writes: only it would admit the member.
    copy["groups"].return_value = [
        {
            "namespace": MIRROR,
            "source_id": SID,
            "group": GROUP,
            "members": ["kim@example.com"],
            "read_at": NOW,
            "deleted": False,
        }
    ]
    assert await _admitted() == 1


@pytest.mark.parametrize(
    "claims",
    [{"is_service_account": True}, {"read_user_id": "lee"}, {"agent_principal": "agent-1"}],
    ids=["service", "end-user", "agent"],
)
async def test_a_service_token_or_one_that_reads_for_another_is_not_admitted(
    copy: dict[str, Any], monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]
) -> None:
    auth = dataclasses.replace(app.current_auth(), **claims)
    monkeypatch.setattr(app, "current_auth", lambda: auth)
    assert await _admitted() == 0


async def test_a_listing_older_than_the_bound_admits_nobody(copy: dict[str, Any]) -> None:
    copy["listings"].return_value[0]["started_at"] = NOW - timedelta(seconds=3601)
    assert await _admitted() == 0
