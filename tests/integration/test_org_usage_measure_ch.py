"""The org usage measure on a real ClickHouse: a pass counts an org's live memory heads and
live knowledge sources, a process reads them as the org's usage, and the next pass writes
the org again, its newer row the one FINAL keeps. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import org_quota, pg
from server.identity.workers import org_usage_measure
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.fixture
def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    name = unique_org("usage")
    org_quota.set_limit(name, org_quota.MEMORIES, 100)
    yield name
    org_quota.reset()
    for table in ("loom.memory", "loom.documents", "loom.org_usage"):
        ch_client.command(f"DELETE FROM {table} WHERE org = {{o:String}}", parameters={"o": name})


def _seed(ch_client: Any, org: str) -> None:
    gone = datetime.now(UTC).replace(tzinfo=None)
    memory = ["org", "namespace", "agent", "memory_key", "value", "version", "tombstoned_at"]
    ch_client.insert(
        "loom.memory",
        [[org, "n", "a", f"u/fact/{i}", "v", 1, None] for i in range(3)]
        + [[org, "n", "a", "u/fact/gone", "v", 1, None], [org, "n", "a", "u/fact/gone", "v", 2, gone]],
        column_names=memory,
    )  # fmt: skip
    documents = ["org", "namespace", "source_uri", "content", "tags", "version", "superseded_at"]
    ch_client.insert(
        "loom.documents",
        [[org, "n", "doc://a", "x", [], 1, None], [org, "n", "doc://b", "x", [], 1, gone]],
        column_names=documents,
    )  # fmt: skip


@pytest.mark.asyncio
async def test_a_pass_counts_the_live_heads_and_a_process_reads_them(
    ch_client: Any, org: str
) -> None:
    from server.core.ch import get_client

    _seed(ch_client, org)
    await get_client().connect()
    try:
        await org_usage_measure.run_pass()
        assert await org_quota.refresh() >= 2  # the org's row and the pass row
        assert (org_quota.usage(org, "memories"), org_quota.usage(org, "documents")) == (3, 1)
        rows = ch_client.query(
            "SELECT memories, documents FROM loom.org_usage FINAL WHERE org = {o:String}",
            parameters={"o": org},
        ).result_rows
        assert rows == [(3, 1)]
        # Unchanged: a newer pass row and a newer row for the org, at the same counts.
        before = org_quota._state()["pass_at"]
        await asyncio.sleep(0.01)
        await org_usage_measure.run_pass()
        await org_quota.refresh()
        assert org_quota._state()["pass_at"] > before
        state = org_quota._state()
        assert state["measures"][org].at == state["pass_at"]
        assert (org_quota.usage(org, "memories"), org_quota.usage(org, "documents")) == (3, 1)
        versions = ch_client.query(
            "SELECT uniqExact(version) FROM loom.org_usage WHERE org = {o:String}",
            parameters={"o": org},
        ).result_rows[0][0]
        assert versions == 2
    finally:
        await get_client().disconnect()
