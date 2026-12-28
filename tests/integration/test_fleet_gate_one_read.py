"""The rollout gates of a process under ClickHouse alone, on a ClickHouse server or Loom
Lite's embedded engine: one read of the KeeperMap's heartbeats answers every migration the
gates ask for `FLEET_CACHE_S` (`instances.fleet_state_cached`). The Postgres authority's
case is in tests/integration/test_instances_pg.py."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core import instances, pg
from tests.integration._in_process import stores

pytestmark = pytest.mark.asyncio


async def test_the_fleet_gates_read_the_heartbeats_once_a_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the gates read the heartbeats once per migration they ask, or answer a
    migration this build runs, or one past it, from anything but the live processes."""
    if pg.enabled():
        pytest.skip("the KeeperMap's heartbeats, which ClickHouse alone reads")
    own = f"it-fleet-{uuid.uuid4().hex}"
    version = instances.schema_version()
    reads: list[bool] = []
    read_live = instances.read_live

    async def counted(ch: Any, **kw: Any) -> list[dict[str, Any]]:
        reads.append(kw.get("all_deployments", False))
        return await read_live(ch, **kw)

    async with stores() as ch:
        # A live process at this build's schema, serving no traffic so it takes no
        # rate-limit share: the fleet's lowest version is then at most this build's.
        row = instances.row() | {"instance_id": own, "serving": 0}
        await ch.insert(instances.TABLE, [row])
        try:
            monkeypatch.setattr(instances, "read_live", counted)
            instances._fleet.clear()
            assert await instances.fleet_state_cached(1) is True
            assert await instances.fleet_state_cached(version + 1) is False
            assert await instances.fleet_at_cached(2) is True
            assert reads == [True]
        finally:
            await ch.execute(
                "ALTER TABLE loom.instances DELETE WHERE instance_id = {id:String}",
                params={"id": own},
            )
