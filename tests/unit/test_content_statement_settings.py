"""Every statement sent to a content shard runs with the query condition cache off and
under sequential consistency: each one joins `placement` or reads heads, holds, access
groups or the rows a check or a pass relies on (docs/architecture/content-shards.md). The
shard's client sets both when it connects and over each statement's own settings and its
traffic class's, so no statement on a shard is sent without them. The governance guard
names the tables of a statement it sends `content.<table>`, as the erasure census names a
shard's tables. CH-free."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, governance_journal
from server.observability import traffic_class

_SHARD_SETTINGS = {"use_query_condition_cache": 0, "select_sequential_consistency": 1}


class _Driver:
    """The driver client, recording its client settings and each statement's own."""

    def __init__(self) -> None:
        self.settings: dict[str, Any] = {}
        self.sent: list[dict[str, Any]] = []

    def set_client_setting(self, name: str, value: Any) -> None:
        self.settings[name] = value

    async def query(self, sql: str, settings: dict[str, Any], **_: Any) -> Any:
        self.sent.append(settings)
        return SimpleNamespace(column_names=["n"], result_rows=[(0,)], summary={})

    async def command(self, sql: str, settings: dict[str, Any], **_: Any) -> Any:
        self.sent.append(settings)
        return SimpleNamespace(summary={})


async def _shard_client(monkeypatch: pytest.MonkeyPatch) -> tuple[ch.ContentShardClient, _Driver]:
    driver = _Driver()

    async def make(configuration: dict[str, Any], *, connector_limit: int) -> _Driver:
        assert configuration["database"] == "shard_1"
        return driver

    async def unguarded(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(ch, "_make_driver", make)
    monkeypatch.setattr(ch, "guard_pending_schema", unguarded)
    client = ch.ContentShardClient("member.internal", 8443, "shard_1")
    await client.connect()
    return client, driver


async def test_a_content_shard_client_sends_every_statement_as_a_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, driver = await _shard_client(monkeypatch)
    assert driver.settings == _SHARD_SETTINGS


async def test_neither_a_traffic_class_nor_a_caller_turns_them_off(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    client, driver = await _shard_client(monkeypatch)
    settings_override(
        ch_settings_by_traffic_class=(
            '{"interactive": {"use_query_condition_cache": 1,'
            ' "select_sequential_consistency": 0, "priority": 3}}'
        )
    )
    traffic_class.set_current_traffic_class("interactive")
    await client.query_all("SELECT count() AS n FROM placement")
    await client.query_all(
        "SELECT count() AS n FROM placement", settings={"use_query_condition_cache": 1}
    )
    for sent in driver.sent:
        assert {k: sent[k] for k in _SHARD_SETTINGS} == _SHARD_SETTINGS
        assert sent["priority"] == 3  # the class's other settings still apply
    # The cell's client is unchanged: the class's settings reach its reads.
    assert ch.statement_settings("SELECT 1")["use_query_condition_cache"] == 1


async def test_the_guard_names_a_shards_table_as_the_census_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The cell holds a `datasets` table too: the guard counts the shard's, not the cell's.
    client, _ = await _shard_client(monkeypatch)
    census = frozenset({"loom.datasets", "content.datasets"})
    monkeypatch.setattr(governance_journal, "_census", census)
    monkeypatch.setattr(governance_journal, "_BYPASS", Counter())
    await client.execute("DELETE FROM datasets WHERE ns_id = 1")
    assert [b["table"] for b in governance_journal.bypasses()] == ["content.datasets"]
