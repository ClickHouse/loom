"""The probe and the key lookup of a tracker source's team and workspace items
(server/knowledge/app/source_probes.py) over the API of `tests.unit.linear_fake`: every
team named must be one the key sees, a public team's issues are sampled and a private
team's are counted, never sampled, and a team key resolves to its one id."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.app import source_probes
from tests.unit.linear_fake import FakeTracker, uid

pytestmark = pytest.mark.usefixtures("draw_scope")

KEY = "lin_api_unit-test-key"


@pytest.fixture
def tracker(monkeypatch: pytest.MonkeyPatch) -> FakeTracker:
    return FakeTracker().install(monkeypatch)


def _probe(items: list[dict[str, Any]]) -> source_probes.Probe:
    return asyncio.run(source_probes.probe("linear", {}, KEY, items=items))


def _resolve(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return asyncio.run(source_probes.resolve("linear", items, KEY))


def test_a_probe_samples_the_public_teams_and_counts_the_private_ones(
    tracker: FakeTracker,
) -> None:
    eng = tracker.team(1, "ENG")
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10, title="Planner")
    tracker.issue(2, sec, updated=11, title="Incident")
    probe = _probe([{"type": "team", "id": eng}, {"type": "team", "id": sec}])
    assert probe.documents == 1 and probe.sample == ["ENG-1 Planner"]
    assert probe.withheld == 1
    # Only the public team's issues are asked for.
    assert [v["filter"] for v in tracker.ops("IssueStream")] == [{"team": {"id": {"in": [eng]}}}]


def test_a_probe_of_many_teams_reads_one_page_over_them_all(tracker: FakeTracker) -> None:
    teams = [tracker.team(n, f"T{n}") for n in range(1, 6)]
    for n, team in enumerate(teams, 1):
        tracker.issue(n, team, updated=10 + n)
    probe = _probe([{"type": "team", "id": t} for t in teams])
    assert probe.documents == 5 and probe.sample[0] == "T5-5 Issue 5"
    assert [v["filter"] for v in tracker.ops("IssueStream")] == [{"team": {"id": {"in": teams}}}]


def test_a_workspace_probe_reads_one_page_of_its_public_teams(tracker: FakeTracker) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.team(3, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=12)
    probe = _probe([{"type": "workspace"}])
    assert probe.documents == 2 and probe.sample == ["OPS-2 Issue 2", "ENG-1 Issue 1"]
    assert probe.withheld == 1 and len(tracker.ops("IssueStream")) == 1


def test_a_team_the_key_does_not_see_is_refused(tracker: FakeTracker) -> None:
    tracker.team(1, "ENG")
    with pytest.raises(source_probes.SourceUnreachable, match="not visible to the credential"):
        _probe([{"type": "team", "id": uid(4242)}])


def test_a_team_key_resolves_to_its_id_keeping_its_data_sets(tracker: FakeTracker) -> None:
    eng = tracker.team(1, "ENG")
    items = [{"type": "team", "key": "ENG", "include": ["issues"]}, {"type": "workspace"}]
    assert _resolve(items) == [{"type": "team", "id": eng, "include": ["issues"]}, items[1]]


def test_an_archived_team_resolves_by_its_key_as_by_its_id(tracker: FakeTracker) -> None:
    old = tracker.team(1, "OLD", archived=True)
    assert _resolve([{"type": "team", "key": "OLD"}]) == [{"type": "team", "id": old}]


def test_a_team_key_no_team_holds_is_refused(tracker: FakeTracker) -> None:
    tracker.team(1, "ENG")
    with pytest.raises(source_probes.SourceUnreachable, match="team OPS: not found"):
        _resolve([{"type": "team", "key": "OPS"}])
