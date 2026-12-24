"""A source whose upstream reports another API version than its profile's mapping was
reviewed against: the commit that ends its turn `api_version_changed` blocks it until a
person acts, the source list shows the versions, and assigning another profile ends the
hold. The registry and the sync states are in memory."""

from __future__ import annotations

import asyncio
from typing import Any

import pydantic
import pytest

from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerCommitInput
from server.knowledge.api.models_sources import KnowledgeSourceListInput
from server.knowledge.app import sources as source_ops
from server.knowledge.app.source_worker_budget import API_VERSION_HOLD
from server.knowledge.domain import source_worker_schedule as schedule
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as, principal
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

NEW_DIGEST = "cd" * 32


def _shown(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The source's sync block, as `knowledge.source.list` answers a viewer."""

    async def accepts(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(source_ops, "place_refusal", accepts)

    async def listed() -> Any:
        with acting_as(principal("viewer", subject="vera", namespaces=(ops.HOME,))):
            answer = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ops.ORG, namespace=ops.HOME)
            )
        return answer.sources[0].sync

    return asyncio.run(listed())


def _held_turn(world: ops._World, **fields: Any) -> None:
    """One turn that ends `api_version_changed`, its last commit carrying `fields`."""
    claim = ops._claim()
    assert claim.status == "claimed" and API_VERSION_HOLD in claim.server_features
    ops._done(claim.claim, error="api_version_changed", listing="partial", **fields)


def test_another_api_version_blocks_the_source_and_shows_both(
    world: ops._World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the turn does not block the source for a person, the stored report's
    version is not shown as the approved one, or the version the upstream reported is
    lost."""
    world.assign()
    claim = ops._claim().claim
    ops._done(claim, qualification=ops._qualification(api_version="2026-01"))
    world.tick(ops.INTERVAL)
    _held_turn(world, observed_api_version="2026-07")

    detail = world.detail()
    assert (detail["status"], detail["reason"]) == ("blocked", "api_version_changed")
    sync = _shown(monkeypatch)
    assert sync.status == "blocked" and sync.reason == "api_version_changed"
    assert sync.next_due_at == ""
    held = sync.api_version_held
    assert held is not None and (held.approved, held.reported) == ("2026-01", "2026-07")
    assert held.at == world.now.replace(microsecond=0).isoformat()
    # Blocked: no turn starts until a person acts.
    world.tick(schedule.MAX_BACKOFF_SECONDS)
    assert ops._claim().status == "none"


def test_assigning_another_profile_ends_the_hold(
    world: ops._World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the hold is still shown once the source is assigned another digest, a
    turn does not start under it, or a turn that ends well keeps the hold."""
    world.assign()
    _held_turn(world, observed_api_version="2026-07")
    assert _shown(monkeypatch).api_version_held is not None

    world.assign(profile_digest=NEW_DIGEST)
    assert _shown(monkeypatch).api_version_held is None
    claim = ops._claim(profile_digests=[NEW_DIGEST])
    assert claim.status == "claimed"
    ops._done(claim.claim)
    assert "api_version_held" not in world.detail()
    assert world.detail()["status"] == "ok"


def test_a_worker_that_cannot_send_the_version_still_blocks(
    world: ops._World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the commit a worker sends a server that does not list
    `api_version_hold` stops blocking the source, or holds a version."""
    world.assign()
    claim = ops._claim().claim
    ops._done(claim, error="mapping_changed", listing="partial")
    sync = _shown(monkeypatch)
    assert (sync.status, sync.reason, sync.api_version_held) == (
        "blocked",
        "mapping_changed",
        None,
    )


@pytest.mark.parametrize("observed", ["two words", "v" * 65, "caf\u00e9", "v\x07"])
def test_a_reported_version_out_of_bounds_is_refused(observed: str) -> None:
    """Fails when the commit takes a reported version longer than the worker cuts it to,
    or with a character that is no visible ASCII."""
    body = {"org": ops.ORG, "namespace": ops.HOME, "name": "notes", "claim": "c", "seq": 1}
    with pytest.raises(pydantic.ValidationError) as refused:
        KnowledgeSourceWorkerCommitInput(**body, observed_api_version=observed)
    assert [error["loc"] for error in refused.value.errors()] == [("observed_api_version",)]


def test_a_hold_reads_only_its_own_digest_and_reason() -> None:
    """Fails when a hold is shown for another digest than the one it was held under, or
    beside another reason, as a turn an older build ended leaves it."""
    noted = schedule.api_version_noted(
        {"status": "blocked", "reason": "api_version_changed"},
        error="api_version_changed",
        profile_digest=ops.DIGEST,
        approved="",
        reported="unprintable",
        now=ops.START,
    )
    assert schedule.api_version_held(noted, ops.DIGEST) == {
        "approved": "",
        "reported": "unprintable",
        "at": ops.START.isoformat(),
    }
    assert schedule.api_version_held(noted, NEW_DIGEST) is None
    assert schedule.api_version_held({"api_version_held": "2026-07"}, ops.DIGEST) is None
    for status, reason in [("ok", ""), ("blocked", "mapping_changed")]:
        carried = {**noted, "status": status, "reason": reason}
        assert schedule.api_version_held(carried, ops.DIGEST) is None
    cleared = schedule.api_version_noted(
        noted, error="", profile_digest=ops.DIGEST, approved="", reported="", now=ops.START
    )
    assert "api_version_held" not in cleared
