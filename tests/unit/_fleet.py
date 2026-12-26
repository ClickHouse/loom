"""Answer the live fleet's heartbeat read (`instances.read_live`) that `machines.fleet_at`
decides a rollout gate by, in a test."""

from __future__ import annotations

from typing import Any

import pytest


def heartbeats(monkeypatch: pytest.MonkeyPatch, migration: int) -> list[int]:
    """Every live replica at `migration` unless the returned list's first entry is set to
    0, and the heartbeats unreadable when it is -1. Each read appends that entry, so a
    list of one entry means no heartbeat was read."""
    from server.core import instances

    state = [migration]

    async def read_live(_ch: Any, **_: Any) -> list[dict[str, Any]]:
        state.append(state[0])
        if state[0] < 0:
            raise ConnectionError("heartbeats unreadable")
        return [{"schema_version": state[0]}]

    monkeypatch.setattr(instances, "read_live", read_live)
    return state
