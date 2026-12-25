"""The sync pass and a source whose tier differs from the deployment's: a held source's turn
calls no upstream and its state reads blocked with `tier_mismatch`, first among the
reasons, and it is no failure of the pass; a matching tier, an override for the pair or an
unset deployment tier lets the next turn run and clears the reason. The registry, the sync
state and the upstream are the sync suite's fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime

import pytest

from server.core import environment_tier
from server.knowledge.app import source_gate, source_sync
from server.knowledge.domain.source_controls import HOLDS_UNREADABLE, TIER_MISMATCH
from server.knowledge.domain.sources import KnowledgeSource, sync_of
from server.settings import settings
from tests.unit.test_knowledge_source_sync import DOCS, _detail, _file, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

REV = "2026-01-01T00:00:00.000Z"


@pytest.fixture(autouse=True)
def _production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "environment_tier", "production")


def _tiered(world: _World, tier: str, override: str = "") -> None:
    world.sources = [
        dataclasses.replace(s, tier=tier, tier_override=override) for s in world.sources
    ]


def _override(tier: str, deployment_tier: str) -> str:
    c = environment_tier.check(deployment_tier, tier, None)
    at = datetime(2026, 1, 2, tzinfo=UTC)
    o = environment_tier.grant(c, reason="kept for a drill", by="user:ann", at=at)
    return environment_tier.override_json(o)


def test_a_held_source_calls_no_upstream_and_reads_blocked_until_its_tier_matches(
    world: _World,
) -> None:
    world.files = [_file("doc1", DOCS, REV)]
    _tiered(world, "staging")
    result = asyncio.run(source_sync.run_sync())
    assert world.requests == [] and world.upserts == []
    assert result.tier_held == 1
    # The held source waits for a person, as a paused one does: no failure of the pass.
    assert (result.failed, result.errors) == (0, [])
    assert _detail(world)["blocked"] == [TIER_MISMATCH]
    shown = sync_of(world.states["decks"]["detail"])
    assert (shown["status"], shown["reason"]) == ("blocked", TIER_MISMATCH)

    _tiered(world, "production")
    result = asyncio.run(source_sync.run_sync())
    assert result.tier_held == 0 and world.upserts
    assert "blocked" not in _detail(world)


@pytest.mark.parametrize(
    ("deployment", "override"),
    [("production", True), ("", False)],
    ids=["override-for-the-pair", "deployment-checks-nothing"],
)
def test_an_override_or_an_unset_deployment_tier_lets_the_turn_run(
    world: _World, monkeypatch: pytest.MonkeyPatch, deployment: str, override: bool
) -> None:
    monkeypatch.setattr(settings, "environment_tier", deployment)
    world.files = [_file("doc1", DOCS, REV)]
    _tiered(world, "staging", _override("staging", "production") if override else "")
    result = asyncio.run(source_sync.run_sync())
    assert result.tier_held == 0 and world.upserts
    assert "blocked" not in _detail(world)


def test_an_override_for_another_pair_holds(world: _World) -> None:
    _tiered(world, "development", _override("staging", "production"))
    result = asyncio.run(source_sync.run_sync())
    assert result.tier_held == 1 and world.requests == []


def test_a_pass_over_one_namespace_counts_no_held_sources(world: _World) -> None:
    _tiered(world, "staging")
    src = world.sources[0]
    result = asyncio.run(source_sync.run_sync(org=src.org, namespace=src.namespace))
    assert result.tier_held is None and world.requests == []


def test_a_turn_its_tier_held_is_no_failure_and_one_with_another_block_is() -> None:
    """Fails when a held source counts among the pass's failures, its ledger row's error
    or a mirror's `SYNC_FAILED`, or when a turn an unread governance state also stopped
    stops counting as one."""
    src = KnowledgeSource(
        org="acme", namespace="team", name="decks", kind="gdrive", source_id="s-decks"
    )
    held = source_sync.TurnResult()
    held.block(source_gate.Blocked((TIER_MISMATCH,), (TIER_MISMATCH,)))
    assert held.status == "blocked" and not source_sync._turn_failed(src, held)
    both = source_sync.TurnResult()
    both.block(source_gate.Blocked((TIER_MISMATCH, HOLDS_UNREADABLE), (TIER_MISMATCH,)))
    assert source_sync._turn_failed(src, both)


def test_the_tier_reason_comes_before_an_unread_governance_reason() -> None:
    detail = {"status": "ok", "blocked": [HOLDS_UNREADABLE]}
    turn = source_sync.TurnResult()
    turn.blocked = [TIER_MISMATCH]
    turn.block_checked = (TIER_MISMATCH,)
    source_sync._record_turn(detail, turn, "2026-12-13T13:00:00+00:00", transcribing=False)
    assert detail["blocked"] == [TIER_MISMATCH, HOLDS_UNREADABLE]
    shown = sync_of(json.dumps(detail))
    assert (shown["status"], shown["reason"]) == ("blocked", TIER_MISMATCH)
