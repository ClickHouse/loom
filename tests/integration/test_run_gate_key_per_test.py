"""The run record's gate key that another process of the deployment stored, on the test's
own stores, through the real HTTP transport in this process: each test starts with the gate
never opened (`tests/integration/conftest.py`), so a server in this process that reads no
live replica serves a bot that can write instead of refusing it. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest

from server.core import control_state, instances
from server.core.ch import get_client
from server.memory.store import run_reads as run_reads_store
from tests.integration import _in_process
from tests.integration._delegation import add_namespace
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


async def test_a_gate_key_another_process_stored_refuses_no_bot_served_here(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a gate key that a server, or a lifespan an earlier test ran in this
    process, stored on these stores makes a server in this process refuse a bot that can
    write 503 `fleet_unread`. No live replica is read here, as in a local run with no server
    beside the tests."""

    async def no_live_replica(_ch: Any, _migration: int) -> bool | None:
        return None

    monkeypatch.setattr(instances, "live_replicas_at", no_live_replica)
    org, ns = unique_org("run-gate-key"), f"ns-{uuid.uuid4().hex[:6]}"
    async with _in_process.served(monkeypatch) as client:
        # The key as a process that read the fleet at the migration stores it.
        await control_state.control_state().create(run_reads_store.GATE_KEY, {})
        await add_namespace(get_client(), org, ns, classification="standard")
        token = mint_test_token(org=org, namespaces=[ns], roles=["admin"])
        r = await client.post(
            "/v1/knowledge.source.list",
            json={"org": org, "namespace": ns},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text[:400]
