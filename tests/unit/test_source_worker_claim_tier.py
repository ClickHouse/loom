"""A source assigned to a worker whose tier differs from the deployment's: the claim takes
no lease and reports it waiting (`blocked`, `tier_mismatch`), and a turn whose source
became held since its claim ends with CLAIM_LOST and gives its lease back. The registry,
the sync states and the lease table are the worker suite's fakes."""

from __future__ import annotations

import dataclasses

import pytest

from server.core.errors import LoomServerError
from server.knowledge.domain.source_controls import TIER_MISMATCH
from server.settings import settings
from tests.unit.test_source_worker_ops import HOME, _claim, _commit, _World
from tests.unit.test_source_worker_ops import world as world  # the fixture


@pytest.fixture(autouse=True)
def _production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "environment_tier", "production")


def test_a_held_source_is_reported_waiting_and_takes_no_lease(world: _World) -> None:
    world.write(dataclasses.replace(world.assign(), tier="staging"))
    waiting = _claim()
    assert waiting.status == "none" and world.leases == {}
    assert [a.model_dump() for a in waiting.attention] == [
        {"namespace": HOME, "name": "notes", "status": "blocked", "reason": TIER_MISMATCH}
    ]
    world.write(dataclasses.replace(world.rows["notes"], tier="production"))
    assert _claim().status == "claimed"


def test_a_turn_whose_source_became_held_ends_and_gives_its_lease_back(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn claimed before the deployment's tier changed goes on uploading
    and committing for a source that no longer syncs here."""
    monkeypatch.setattr(settings, "environment_tier", "")
    world.write(dataclasses.replace(world.assign(), tier="staging"))
    claim = _claim().claim
    assert world.leases
    monkeypatch.setattr(settings, "environment_tier", "production")
    with pytest.raises(LoomServerError) as refused:
        _commit(claim, checkpoint="after")
    e = refused.value
    assert (e.status_code, e.to_detail()["code"]) == (409, "CLAIM_LOST")
    assert e.extra["reason"] == TIER_MISMATCH
    assert world.leases == {} and world.state_writes == 0
