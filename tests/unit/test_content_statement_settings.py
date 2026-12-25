"""Every statement sent to a content shard runs with the query condition cache off and
under sequential consistency: each one joins `placement` or reads heads, holds, access
groups or the rows a check or a pass relies on (docs/architecture/content-shards.md). The
shard's client sets both when it connects, so no statement on a shard is sent without
them. CH-free."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import ch


class _Driver:
    """The driver client, recording the settings it sends with every statement."""

    def __init__(self) -> None:
        self.settings: dict[str, Any] = {}

    def set_client_setting(self, name: str, value: Any) -> None:
        self.settings[name] = value


async def test_a_content_shard_client_sends_every_statement_as_a_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _Driver()

    async def make(configuration: dict[str, Any], *, connector_limit: int) -> _Driver:
        assert configuration["database"] == "shard_1"
        return driver

    monkeypatch.setattr(ch, "_make_driver", make)
    client = ch.ContentShardClient("member.internal", 8443, "shard_1")
    await client.connect()
    assert driver.settings == {**ch.decision_settings(), "select_sequential_consistency": 1}
    assert driver.settings["use_query_condition_cache"] == 0
