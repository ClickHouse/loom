"""A source's turn while the key manager has not unwrapped the sealing root its credential
is sealed under: the turn reads and sends nothing and ends `credential_unavailable`, the
pass counts it as the deployment's failure and refuses no org, and the turns never call the
key manager themselves (the refresh loop does, single-flight on its backoff)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import sealing
from server.core import secrets_at_rest
from server.knowledge.app import source_sync
from server.knowledge.domain.sources import CREDENTIAL_UNAVAILABLE, SEALING_UNAVAILABLE
from server.settings import settings
from server.workers import pass_context
from tests.unit.test_knowledge_source_sync import DOCS, KEY, _detail, _file, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

ROOT = "r" * 40
ORGS = ("acme", "o2", "o3", "o4", "o5")


@pytest.fixture
def unwrapped_once(world: _World, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """50 sources across five orgs, each credential sealed under a key manager's root,
    which this process then no longer holds. Returns the key manager's calls."""
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "wrapped")
    monkeypatch.setattr(settings, "sealing_kms_command", '["false"]')
    secrets_at_rest.set_sealing_root(ROOT)
    world.sources = [
        dataclasses.replace(
            _source(
                f"s{i}",
                credential_enc=secrets_at_rest.seal("knowledge_sources.credential", KEY),
            ),
            org=ORGS[i % len(ORGS)],
        )
        for i in range(50)
    ]
    secrets_at_rest.set_sealing_root("")
    calls: list[int] = []

    async def unwrapped() -> str:
        calls.append(1)
        return ""

    monkeypatch.setattr(sealing, "_unwrapped", unwrapped)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z")]
    yield calls
    secrets_at_rest._reset_for_tests()
    sealing._reset_for_tests()


def test_a_turn_without_the_sealing_root_is_the_deployments_failure(
    world: _World, unwrapped_once: list[int]
) -> None:
    ctx = pass_context.begin(source_sync.WORKER)
    try:
        result: Any = asyncio.run(source_sync.run_sync())
    finally:
        pass_context.clear()
    assert world.requests == [] and world.upserts == []
    detail = _detail(world, "s0")
    assert (detail["status"], detail["error"]) == (CREDENTIAL_UNAVAILABLE, SEALING_UNAVAILABLE)
    assert result.failed == 50 and result.refused_orgs == set()
    assert ctx.failures == [
        (
            "sync",
            "SourcesFailed",
            f"failed for most sources in 5 of 5 orgs (most often {CREDENTIAL_UNAVAILABLE})",
        )
    ]
    assert len(unwrapped_once) <= 1


def test_the_next_turn_after_the_key_manager_answers_syncs(
    world: _World, unwrapped_once: list[int]
) -> None:
    asyncio.run(source_sync.run_sync())
    secrets_at_rest.set_sealing_root(ROOT)
    asyncio.run(source_sync.run_sync())
    assert _detail(world, "s0")["status"] == "ok"
    assert world.upserts
