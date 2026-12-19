"""ops.incidents' `source_contract` incidents: a source whose newest clocks row says its
deletion clock is past twice its bound, read with the failing sources, for a caller who
reads the org whole, in the collections it reaches, of active sources only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import sharing
from server.knowledge.app import catalog
from server.knowledge.domain.sources import KnowledgeSource
from server.observability import degradations
from tests.unit.ch_fake import server_error

# The incidents harness: its autouse fixture resets the caches, readiness and the org's
# limits around each test.
from tests.unit.test_ops_incidents import _ch, _clean, _incidents, _token  # noqa: F401

LAG = {
    "namespace": "team",
    "source_id": "id-decks",
    "source_name": "decks",
    "reason": "deletion_lag",
    "detail": "259200",
    "computed_at": datetime.now(UTC) - timedelta(minutes=5),
}


@pytest.fixture
def active(monkeypatch: pytest.MonkeyPatch) -> list[KnowledgeSource]:
    """The registry's active sources, which the read keeps the incidents to."""
    found = [
        KnowledgeSource(
            org="acme", namespace="team", name="decks", kind="gdrive", source_id="id-decks"
        )
    ]
    monkeypatch.setattr(catalog.source_store, "active_sources_in", AsyncMock(return_value=found))
    return found


@pytest.mark.asyncio
async def test_a_deletion_lag_is_one_source_contract_incident(monkeypatch, active) -> None:
    ch = _ch(monkeypatch, contract=[LAG])

    out = await _incidents()

    [incident] = out.incidents
    assert (incident.kind, incident.subject, incident.severity) == (
        "source_contract",
        "team/decks",
        "warn",
    )
    assert incident.detail.startswith("deletion_lag: ") and "259200 s" in incident.detail
    assert out.status == "degraded"
    [read] = ch.statements("loom.knowledge_source_stats")
    assert read.params["org"] == "acme" and "'deletion_incident_at'" in read.sql
    assert "namespace = home_namespace" in read.sql  # never a mirror's row
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_a_member_reads_no_contract_incident(monkeypatch, active) -> None:
    ch = _ch(monkeypatch, contract=[LAG])

    out = await _incidents(auth=_token())

    assert out.incidents == [] and out.sources.read == "not_permitted"
    assert ch.statements("loom.knowledge_source_stats") == []


@pytest.mark.asyncio
async def test_the_read_runs_the_callers_collection_scope(monkeypatch, active) -> None:
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-board"]))
    ch = _ch(monkeypatch, contract=[])

    await _incidents()

    [failing] = ch.statements("loom.code_index_state")
    [read] = ch.statements("loom.knowledge_source_stats")
    assert read.params["col_readable"] == failing.params["col_readable"] == ["col-board"]
    assert "startsWith(namespace, {col_prefix:String})" in read.sql


@pytest.mark.asyncio
async def test_a_removed_source_raises_none(monkeypatch, active) -> None:
    active.clear()
    _ch(monkeypatch, contract=[LAG])

    out = await _incidents()

    assert out.incidents == [] and out.status == "ok"


@pytest.mark.asyncio
async def test_a_failed_read_leaves_the_kind_out_and_the_rest_answers(monkeypatch, active) -> None:
    def _down(sql: str, params: Any) -> Any:
        raise server_error("Connection refused", code=210)

    _ch(monkeypatch, contract=_down)

    out = await _incidents()

    assert out.incidents == [] and out.sources.read == "read"
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "ops.incidents: source_contract_unread"
    ]


@pytest.mark.asyncio
async def test_a_cached_failed_read_is_named_on_every_answer_that_serves_it(
    monkeypatch, active
) -> None:
    """The sources' read is cached with the contract read beside it: a poll served from
    the cache after the contract read failed says so too, never a complete answer."""

    def _down(sql: str, params: Any) -> Any:
        raise server_error("Connection refused", code=210)

    ch = _ch(monkeypatch, contract=_down)

    for _ in range(2):
        degradations.begin()
        out = await _incidents()
        assert out.incidents == [] and out.sources.read == "read"
        assert [n.split(" (")[0] for n in degradations.current()] == [
            "ops.incidents: source_contract_unread"
        ]
    assert len(ch.statements("loom.knowledge_source_stats")) == 1  # the second poll's cached


@pytest.mark.asyncio
async def test_removed_sources_fill_no_place_of_an_active_one(monkeypatch, active) -> None:
    """The read takes every source's newest row, and the removed ones are left out before
    the answer is cut to its sample."""
    from server.insights.app import incidents

    gone = [
        {**LAG, "source_id": f"id-gone-{i}", "source_name": f"gone-{i}"}
        for i in range(incidents.MAX_SOURCE_SAMPLE + 2)
    ]
    ch = _ch(monkeypatch, contract=[*gone, LAG])

    out = await _incidents()

    assert [i.subject for i in out.incidents] == ["team/decks"]
    [read] = ch.statements("loom.knowledge_source_stats")
    assert read.params["n"] > incidents.MAX_SOURCE_SAMPLE + 3


def test_the_contract_reasons_each_have_their_detail() -> None:
    from server.insights.app import incidents
    from server.knowledge.store.catalog import CONTRACT_REASONS

    assert set(incidents._CONTRACT_DETAIL) == set(CONTRACT_REASONS)
