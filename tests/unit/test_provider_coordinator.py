"""Coordinator ownership, immutable recipes and bounded durable steps."""

import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from server.core.embedding_space import fingerprint as embedding_space_fingerprint
from server.insights.app import provider_coordinator as coordinator
from server.knowledge.domain.live_chunks import RETIREMENTS_CARRIED_MIGRATION
from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION
from server.settings import settings


async def _step():
    await coordinator.coordinate_once(await coordinator.configurations())


@pytest.fixture(autouse=True)
def _no_target_left(monkeypatch):
    """Each step notes its change's target space for Health; none outlives the test."""
    from server.llm import embedding_route

    monkeypatch.setattr(coordinator, "_noted", None)
    yield
    embedding_route.note_target("")


@pytest.fixture
def setup(monkeypatch):
    row = {"config_id": uuid4(), "state": "queued", "version": 1, "progress": "{}"}
    identity = ("compatible", "same-model", 8, "http://embed/v1", False)
    monkeypatch.setattr(coordinator, "configurations", AsyncMock(return_value=[row]))
    monkeypatch.setattr(coordinator.instances, "fleet_at_cached", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "acknowledge_drain", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "distributed_drain", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "sweep_stopped", AsyncMock())
    monkeypatch.setattr(coordinator, "_target", lambda _: (None, identity))
    monkeypatch.setattr(coordinator, "rebuild_target", Mock())
    monkeypatch.setattr(coordinator, "capture_rebuild_views", AsyncMock(return_value=()))
    writes = AsyncMock()
    step = AsyncMock()
    monkeypatch.setattr(coordinator, "write_configuration", writes)
    monkeypatch.setattr(coordinator, "run_rebuild_step", step)
    owned = []
    held = SimpleNamespace(held=True)

    @asynccontextmanager
    async def lock():
        owned.append(True)
        try:
            yield held
        finally:
            owned.pop()

    monkeypatch.setattr(coordinator, "configuration_lock", lock)
    monkeypatch.setattr(settings, "code_vector_tables", "{}")
    monkeypatch.setattr(coordinator, "_is_leader", lambda: True)
    return row, identity, writes, step, owned


@pytest.mark.asyncio
async def test_freezes_recipe_before_step_under_exclusive_owner(setup):
    row, identity, writes, step, owned = setup

    async def run(current, backend, write):
        assert owned
        writes.assert_awaited_once()
        recipe = json.loads(current["progress"])["recipe"]
        assert recipe["fingerprint"] == embedding_space_fingerprint(*identity)
        assert recipe["prefix_dimensions"] == []
        assert coordinator.unseal("provider-rebuild-views", recipe["views"]) == "[]"
        assert backend.fingerprint == recipe["fingerprint"]

    step.side_effect = run
    await _step()
    step.assert_awaited_once()
    assert not owned
    assert row["progress"] == "{}"


@pytest.mark.asyncio
async def test_not_every_participant_drained_means_no_effects(setup, monkeypatch):
    _, _, writes, step, _ = setup
    monkeypatch.setattr(coordinator, "distributed_drain", AsyncMock(return_value=False))
    await _step()
    writes.assert_not_awaited()
    step.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_drain_and_no_step_while_an_older_build_serves(setup, monkeypatch):
    """A build before the migration from which a rebuild carries each retirement to its
    target's label carries none, and one before the earlier migration that lets a write
    store document vectors in their copy alone publishes that copy empty: while either
    serves, this process acknowledges no change and runs no step, so an older coordinator's
    barrier, which waits for it, never passes. Fails when the wait names a migration
    before either of the two."""
    _, _, writes, step, _ = setup
    fleet = AsyncMock(return_value=False)
    monkeypatch.setattr(coordinator.instances, "fleet_at_cached", fleet)
    await _step()
    fleet.assert_awaited_once_with(RETIREMENTS_CARRIED_MIGRATION)
    assert RETIREMENTS_CARRIED_MIGRATION >= VECTORS_IN_COPY_MIGRATION
    coordinator.acknowledge_drain.assert_not_awaited()
    coordinator.distributed_drain.assert_not_awaited()
    writes.assert_not_awaited()
    step.assert_not_awaited()


def _opened(monkeypatch, identity, first: Exception) -> list[object]:
    """Installs a `_target` whose first call, Health's note before the leader's own, raises
    `first`; returns the rows it was called for."""
    opened: list[object] = []

    def target(row):
        opened.append(row)
        if len(opened) == 1:
            raise first
        return None, identity

    monkeypatch.setattr(coordinator, "_target", target)
    return opened


@pytest.mark.asyncio
async def test_a_target_health_cannot_open_for_now_is_opened_again_at_the_next_step(
    setup, monkeypatch
):
    """Fails when a sealed configuration Health's note could not open for now (a sealing
    root not unwrapped yet) escapes before this process acknowledges the drain, or is kept
    for the change's state, so its target is never noted."""
    from server.core.secrets_at_rest import SealingUnavailable
    from server.insights.app.provider_rebuild_target import target_space
    from server.llm import embedding_route

    _, identity, _, step, _ = setup
    opened = _opened(monkeypatch, identity, SealingUnavailable())
    await _step()
    coordinator.acknowledge_drain.assert_awaited_once()
    step.assert_awaited_once()
    assert embedding_route.target_space() == ""
    await _step()
    assert len(opened) == 4  # Health's note again, then the leader's own
    assert embedding_route.target_space() == target_space(identity)
    await _step()
    assert len(opened) == 5  # the leader's own alone


@pytest.mark.asyncio
async def test_a_target_no_root_opens_stops_no_step_and_is_opened_once(setup, monkeypatch):
    """Fails when the note of a change's target space for Health lets a sealed
    configuration no root opens escape before this process acknowledges the drain, or
    opens it again at every step."""
    from server.llm import embedding_route

    _, identity, _, step, _ = setup
    opened = _opened(monkeypatch, identity, ValueError("provider_configuration_unreadable"))
    await _step()
    coordinator.acknowledge_drain.assert_awaited_once()
    step.assert_awaited_once()
    assert embedding_route.target_space() == ""
    await _step()
    assert len(opened) == 3  # the leader's own again, not Health's note


@pytest.mark.asyncio
async def test_failed_job_stays_closed_until_operator_retry(setup):
    row, _, writes, step, _ = setup
    row["state"] = "failed"
    await _step()
    coordinator.acknowledge_drain.assert_awaited_once()
    writes.assert_not_awaited()
    step.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_keeps_original_prefix_recipe(setup, monkeypatch):
    row, identity, writes, _, _ = setup
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {
                "prefix:4:old": {"table": "loom.code_chunks_prefix", "dim": 4},
                "prefix:9:old": {"table": "loom.code_chunks_prefix", "dim": 9},
                "foreign": {"table": "loom.custom", "dim": 2},
            }
        ),
    )
    frozen = await coordinator._freeze_recipe(row, identity, writes)
    assert json.loads(frozen["progress"])["recipe"]["prefix_dimensions"] == [4]
    monkeypatch.setattr(settings, "code_vector_tables", "{}")
    assert await coordinator._freeze_recipe(frozen, identity, writes) == frozen
    writes.assert_awaited_once()


@pytest.mark.asyncio
async def test_restart_rejects_changed_target(setup):
    row, identity, writes, _, _ = setup
    frozen = await coordinator._freeze_recipe(row, identity, writes)
    with pytest.raises(ValueError, match="Frozen rebuild"):
        await coordinator._freeze_recipe(frozen, (*identity[:3], "http://other/v1", False), writes)


@pytest.mark.asyncio
async def test_unsupported_view_recipe_becomes_retryable_without_exposing_ddl(setup, monkeypatch):
    row, _, writes, step, _ = setup
    monkeypatch.setattr(
        coordinator,
        "capture_rebuild_views",
        AsyncMock(side_effect=ValueError("operator DDL containing private credentials")),
    )
    await _step()
    step.assert_not_awaited()
    written = writes.call_args.args[0]
    assert written["state"] == "failed" and written["error_code"] == "rebuild_recipe_failed"
    assert written["progress"] == row["progress"]
    assert "private credentials" not in str(written)


@pytest.mark.asyncio
async def test_a_lost_lock_commits_nothing(setup, monkeypatch):
    """The lock's renewal can fail while the step runs: the writes that
    follow are refused, not raced against the next holder."""
    _, _, writes, step, _ = setup

    @asynccontextmanager
    async def lost():
        yield SimpleNamespace(held=False)

    monkeypatch.setattr(coordinator, "configuration_lock", lost)
    await _step()
    writes.assert_not_awaited()
    step.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_the_workers_leader_sweeps_participants(setup, monkeypatch):
    monkeypatch.setattr(coordinator, "_is_leader", lambda: False)
    await _step()
    coordinator.sweep_stopped.assert_not_awaited()
    monkeypatch.setattr(coordinator, "_is_leader", lambda: True)
    await _step()
    coordinator.sweep_stopped.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["retire_dead_here", "sweep_stopped"])
@pytest.mark.parametrize("error", [TimeoutError(), KeyError(), ValueError("")])
async def test_a_participant_check_failure_with_no_text_still_names_its_error(
    setup, monkeypatch, caplog, failing, error
):
    monkeypatch.setattr(coordinator, "retire_dead_here", AsyncMock())
    monkeypatch.setattr(coordinator, failing, AsyncMock(side_effect=error))
    with caplog.at_level(logging.WARNING, logger=coordinator.log.name):
        await _step()
    lines = [r.getMessage() for r in caplog.records if "participant" in r.getMessage()]
    assert len(lines) == 1
    assert type(error).__name__ in lines[0]
