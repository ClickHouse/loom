"""Answer the live fleet's heartbeat read that every rollout gate decides by, in a test:
the rows (`instances.read_live`) or their lowest schema version
(`instances.fleet_schema_version`)."""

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


def lowest_live(monkeypatch: pytest.MonkeyPatch, version: int | None) -> None:
    """Every live replica runs `version` or later, and one runs `version`; None for
    heartbeats that cannot be read. Every gate answers from it, cached or not, and the
    answers the cached gates kept are dropped."""
    from server.core import instances

    async def read(_ch: Any) -> int | None:
        return version

    monkeypatch.setattr(instances, "fleet_schema_version", read)
    instances._fleet.clear()
