"""A privacy removal of the source of a mined decision's current version, under the
Postgres authority: the authority's memory head states the version said before it, no
record head or pending record publish of the purged version is left in Postgres, and
ClickHouse's copies agree.

Documents, mining, the removal and the cascade run in-process with the fleet gates open,
in the `integration-postgres` job, whose server and this process share the authority.
Skips under the ClickHouse authority.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections import Counter
from typing import Any

import pytest

from server.core import pg
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org under the Postgres authority, with this process's client connected,
    the fake model chosen on purpose, the cascade on and every live server past the
    lineage marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    pg.enabled() or pytest.skip("needs the Postgres authority")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    v.open_gates(monkeypatch)
    return unique_org("dvcascadepg")


async def _postgres_records(org: str, key: str) -> set[str]:
    """The record ids Postgres holds of the key: its heads and the rows its pending
    record publishes still owe ClickHouse."""
    from server.memory.store import pg_records

    held = await pg_records.record_ids_of(
        org, NS, [key], writer=EXTRACTOR_WRITER, schemas=[SCHEMA_NAME]
    )
    return held.get(key, set())


async def _agreed(org: str, key: str) -> str:
    """The value of the authority's memory head once ClickHouse's copy holds it."""
    from server.core.ch import get_client
    from server.memory.store import pg_memory

    ident = (org, NS, EXTRACTOR_AGENT, "-", "-", key)

    async def same() -> str | None:
        head = (await pg_memory.heads_by_keys([ident]))[ident]
        row = await get_client().query_one(
            "SELECT version, value FROM loom.memory FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND agent = {agent:String} AND user_id = '-'"
            " AND session_id = '-' AND memory_key = {key:String}",
            {"org": org, "ns": NS, "agent": EXTRACTOR_AGENT, "key": key},
        )
        want = (int(head["version"]), str(head["value"]))
        return want[1] if row and (int(row["version"]), str(row["value"])) == want else None

    return await eventually(same, max_wait=30, description="ClickHouse to hold the head")


async def test_a_purged_version_leaves_postgres_and_the_head_states_the_one_before(
    org: str,
) -> None:
    """Fails when the purge leaves a Postgres record head or pending publish of the
    version the removed document alone stated, or the authority's head or ClickHouse's
    copy stating it."""
    from server.memory.app import decision_cascade

    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, NS, key))
    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    v2 = v.active(await v.records_of(org, NS, key))
    await lineage.privacy_remove(org, NS, "design/b.md")

    counts: Counter[str] = Counter()
    for _ in range(20):
        await lineage.projected(org, NS)
        await decision_cascade.cascade_namespace(org, NS, [NS], counts)
        await v.edges_settled(org)
        if v2 not in await v.records_of(org, NS, key):
            break
    recs = await v.records_of(org, NS, key)
    assert list(recs) == [v1] and v.active(recs) == v1, dict(counts)
    assert v2 not in await _postgres_records(org, key)
    assert json.loads(await _agreed(org, key)) == v.statement(recs[v1])
