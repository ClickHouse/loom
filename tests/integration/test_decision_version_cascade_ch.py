"""A privacy removal of one source of a mined decision on the real schema, judged version
by version: the version the removed document alone stated is purged and the version said
before it is current again (its record active, the row stating it, the ordinal above the
purged version's revision), the memory version that served the purged one is redacted,
and no text of the removed document stays in a record, a memory version or an edge; a
version a person pinned stays, its record marked `source_gone` and its removed edge kept
with no quote; a decision whose every source was removed for privacy and that no person
stood behind is purged whole; and a purged version between two leaves no world-time gap.

Documents, mining, the removal and the cascade run in-process with the fleet gates open;
under the Postgres authority the cascade reads ClickHouse's copy once it holds every
revision committed. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import as_aware_utc, utc_now
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS
FIVE_WORDS = "five times"  # what design/b.md alone says


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on
    purpose, the cascade on and every live server past the lineage marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    v.open_gates(monkeypatch)
    return unique_org("dvcascade")


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


async def _changed(org: str, namespace: str = NS) -> tuple[str, str]:
    """The retries decision stated by design/a.md, then changed by design/b.md a second
    later: v1 and the current v2, each with its one source."""
    key = v.key()
    await v.mine(org, namespace, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, namespace, key))
    await asyncio.sleep(1.1)
    report = await v.mine(org, namespace, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    return v1, v.active(await v.records_of(org, namespace, key))


async def _cascade(org: str, done: Any, namespace: str = NS) -> Counter[str]:
    """Cascade passes over the namespace, as the lineage worker runs them, until `done()`
    holds; the counts of every pass."""
    from server.memory.app import decision_cascade

    counts: Counter[str] = Counter()
    for _ in range(20):
        await lineage.projected(org, namespace)
        await decision_cascade.cascade_namespace(org, namespace, [namespace], counts)
        await v.edges_settled(org)
        if await done():
            return counts
    pytest.fail(f"the cascade did not settle: {dict(counts)}")


async def _residue(org: str, namespace: str, key: str, words: str) -> dict[str, int]:
    """Rows of the decision that still hold `words`: its records, its memory versions and
    its edges."""
    from server.core.ch import get_client

    params = {"org": org, "ns": namespace, "key": key, "w": words}
    where = "org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
    out: dict[str, int] = {}
    for table, column in (
        ("memory_records", "record_json"),
        ("memory_record_versions", "record_json"),
        ("memory_versions", "value"),
        ("decision_sources", "quotes"),
    ):
        row = await get_client().query_one(
            f"SELECT count() AS n FROM loom.{table} FINAL WHERE {where}"
            f" AND position({column}, {{w:String}}) > 0",
            params,
        )
        out[table] = int((row or {}).get("n") or 0)
    return out


async def _redacted(org: str, memory_id: str, version: int) -> bool:
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT redacted_at FROM loom.memory_versions FINAL WHERE org = {org:String}"
        " AND memory_id = {id:UUID} AND version = {v:UInt64}",
        {"org": org, "id": memory_id, "v": version},
    )
    return bool(row) and row["redacted_at"] is not None


async def test_a_privacy_removal_of_the_source_of_the_current_version_purges_it_alone(
    org: str,
) -> None:
    """Fails when the removal deletes the whole decision, keeps the version the removed
    document alone stated, leaves the row stating it or its memory version unredacted,
    lowers the ordinal to a revision the purged version held, or leaves any of the
    removed document's words in a record, a memory version or an edge."""
    key = v.key()
    v1, v2 = await _changed(org)
    served = await v.head(org, NS, key)
    before = await v.ordinal(org, NS, key)
    await lineage.privacy_remove(org, NS, "design/b.md")

    async def purged() -> bool:
        return v2 not in await v.records_of(org, NS, key)

    counts = await _cascade(org, purged)
    assert counts["versions_purged"] == 1 and counts["deleted"] == 0
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v1 and list(recs) == [v1]
    assert await v.ordinal(org, NS, key) > before
    head = await v.head(org, NS, key)
    assert head.value == v.statement(recs[v1]) and str(head.memory_id) == str(served.memory_id)
    assert await _redacted(org, str(served.memory_id), int(served.version))
    assert list(await v.edges_of(org, NS, key)) == ["design/a.md"]
    assert await _residue(org, NS, key, FIVE_WORDS) == {
        "memory_records": 0,
        "memory_record_versions": 0,
        "memory_versions": 0,
        "decision_sources": 0,
    }
    # Settled: a further pass finds nothing to do.
    again = await _cascade(org, purged)
    assert again["versions_purged"] == 0 and again["deleted"] == 0


async def test_a_pinned_version_stays_without_its_removed_source(org: str) -> None:
    """Fails when the version a person pinned is purged once the document that alone
    stated it is removed for privacy, or when its record is not marked `source_gone` or
    its removed edge keeps a quote."""
    key = v.key()
    _v1, v2 = await _changed(org)
    await lineage.pin(org, NS, key)
    await lineage.privacy_remove(org, NS, "design/b.md")

    async def kept() -> bool:
        edge = (await v.edges_of(org, NS, key)).get("design/b.md")
        return edge is not None and edge["state"] == "kept"

    await _cascade(org, kept)
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v2 and recs[v2]["record"].get("source_gone") is True
    edge = (await v.edges_of(org, NS, key))["design/b.md"]
    assert (edge["kept_by"], edge["cause"], edge["quotes"], edge["speaker"]) == (
        "pinned",
        "retention",
        "[]",
        "",
    )
    assert (await v.head(org, NS, key)).tombstoned_at is None


async def test_every_source_removed_and_nothing_pinned_purges_the_decision(org: str) -> None:
    """Fails when a decision whose every source was removed for privacy, and that no
    person stood behind, keeps its row or a record."""
    key = v.key()
    await _changed(org)
    await lineage.privacy_remove(org, NS, "design/a.md")
    await lineage.privacy_remove(org, NS, "design/b.md")

    async def gone() -> bool:
        return key not in await lineage.rows(org, NS) and not await v.records_of(org, NS, key)

    await _cascade(org, gone)
    assert await v.edges_of(org, NS, key) == {}


async def test_a_purged_version_between_two_leaves_no_gap(org: str) -> None:
    """Fails when purging a version held between two others leaves the earlier one closed
    at the purged one's start, or `memory.record.query` about a time inside the purged
    interval answers no record or the latest one."""
    key = v.key()
    t1, t2, t3 = _days_ago(3), _days_ago(2), _days_ago(1)
    citation = f"knowledge:{NS}/design/first.md#{v.SECTION}"
    seeded = await lineage.record_as_extractor(org, NS, citation, v.SECTION, v.THREE, valid_at=t1)
    assert seeded == key
    await lineage.record_mined(org, NS, key, NS, "design/first.md", v.SECTION, v.THREE)
    v1 = v.active(await v.records_of(org, NS, key))
    await v.mine(org, NS, "design/third.md", v.doc(v.SEVEN), at=t3)
    v3 = v.active(await v.records_of(org, NS, key))
    report = await v.mine(org, NS, "design/second.md", v.doc(v.FIVE), at=t2)
    assert v.action(report, key) == "history", report.records
    (v2,) = [rid for rid in await v.records_of(org, NS, key) if rid not in (v1, v3)]
    await lineage.privacy_remove(org, NS, "design/second.md")

    async def purged() -> bool:
        return v2 not in await v.records_of(org, NS, key)

    await _cascade(org, purged)
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v3
    assert as_aware_utc(recs[v1]["valid_to"]) == as_aware_utc(t3)
    assert (await v.as_of(org, NS, key, t2 + timedelta(hours=12))).record_id == v1
    assert (await v.head(org, NS, key)).value == v.statement(recs[v3])
