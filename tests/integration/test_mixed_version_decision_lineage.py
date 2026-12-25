"""Mined decision versions across a rolling upgrade, in process against ClickHouse.

While a replica that does not keep one record per mined decision serves (the versions
gate closed, the lineage and people gates open), the extractor places no candidate and
writes no lineage column on an edge: a second document stating a decision the extractor
holds leaves it as it is. An edge rewrite as
an older build sends it, which takes a shorter column list from its own copy of the
edge and the rest from the stored head, and the cascade's state rewrite both keep the
said time, speaker, stance, versions and scope a newer build wrote.

The fleet gates are answered by the test (`decision_gates`). Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from typing import Any

import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS
# The edge columns a rewrite takes from the caller's copy on a build without lineage
# versions; the stored head keeps the rest.
_LINEAGE_COLUMNS = ("said_at", "speaker", "speaker_keys", "scope")
_KEPT = ("said_at", "speaker", "speaker_keys", "scope", "stance", "record_ids")


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("dversionsmv")


def _older_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    """`decision_sources.rewrite_edges` as an older build sends it: without the lineage
    columns in the list it takes from the caller."""
    from server.memory.store import decision_sources as ds

    older = tuple(c for c in ds._REWRITTEN if c[0] not in _LINEAGE_COLUMNS)
    at = {column: n for n, (column, _type) in enumerate(older, 1)}
    monkeypatch.setattr(ds, "_REWRITTEN", older)
    monkeypatch.setattr(ds, "_AT", at)
    monkeypatch.setattr(
        ds,
        "_VALS_ROW",
        f", arrayElement({{vals:Array(Tuple({', '.join(t for _, t in older)}))}}, i) AS v",
    )
    monkeypatch.setattr(
        ds,
        "_REWRITE_VALUES",
        {
            **{column: f"tupleElement(v, {n})" for column, n in at.items()},
            "changed_at": f"if(state != tupleElement(v, {at['state']}), now64(3), changed_at)",
            "version": "version + 1",
        },
    )


async def test_before_the_versions_mark_a_second_source_places_nothing(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, while a live server keeps the people fields but not one record per
    mined decision, the extractor places a second source of a decision onto it or writes
    a lineage column on an edge."""
    from server.memory.app import decision_gates

    v.open_gates(monkeypatch)

    async def behind() -> bool:
        return False

    monkeypatch.setattr(decision_gates, "versions_ready", behind)
    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "not_ours", report.records
    (edge,) = await lineage.edges(org, namespace=NS)
    assert edge["source_uri"] == "design/a.md"
    assert (edge["said_at"], edge["speaker"], edge["stance"], list(edge["record_ids"])) == (
        None,
        "",
        "",
        [],
    )
    assert len(await v.records_of(org, NS, key)) == 1


async def test_an_older_rewrite_keeps_the_lineage_columns(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an edge rewrite as an older build sends it, or the cascade's state
    rewrite, drops the said time, speaker, stance, versions or scope of a version's
    edge."""
    from server.memory.store import decision_sources

    v.open_gates(monkeypatch)
    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    (wrote,) = await lineage.edges(org, namespace=NS, source_uri="design/b.md")
    assert wrote["said_at"] is not None and wrote["stance"] == "changes"

    mkey = (NS, EXTRACTOR_AGENT, "-", "-", key)
    (edge,) = [
        e
        for e in (await decision_sources.edges_of_decisions(org, [mkey]))[mkey]
        if e.source_uri == "design/b.md"
    ]
    _older_rewrite(monkeypatch)
    older = replace(edge, said_at=None, speaker="", scope="", doc_revision=edge.doc_revision + 1)
    assert await decision_sources.rewrite_edges([(older, edge.version)]) == []
    (got,) = await lineage.edges(org, namespace=NS, source_uri="design/b.md")
    assert int(got["doc_revision"]) == edge.doc_revision + 1
    assert {c: got[c] for c in _KEPT} == {c: wrote[c] for c in _KEPT}

    (edge,) = [
        e
        for e in (await decision_sources.edges_of_decisions(org, [mkey]))[mkey]
        if e.source_uri == "design/b.md"
    ]
    assert await decision_sources.set_edge_state([edge], state="kept", kept_by=lineage.PERSON)
    (got,) = await lineage.edges(org, namespace=NS, source_uri="design/b.md")
    assert got["state"] == "kept"
    assert {c: got[c] for c in _KEPT} == {c: wrote[c] for c in _KEPT}
