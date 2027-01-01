"""Unit tests for the current-state observation leg.

The leg surfaces the LATEST-dated value of one single-valued attribute as
source="observation", LLM-free via a CH window function. These tests stub the
CH client; the rn=1 (latest-dated) selection is verified at the SQL-probe gate
against loaded data, here we assert the leg's gate, hit shape, and fail-open.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app.retrieval import (
    SearchHit,
    fetch_current_state_observation,
)


class StubCH:
    def __init__(self, returns: list[dict[str, Any]] | None = None, raise_on_query: bool = False):
        self.returns = returns or []
        self.raise_on_query = raise_on_query
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.calls.append((sql, params or {}))
        if self.raise_on_query:
            raise RuntimeError("cold")
        return self.returns


@pytest.mark.asyncio
async def test_empty_entity_filter_returns_empty() -> None:
    # The caller gates on stated_value_update; an empty entity_filter also
    # short-circuits (no entity to scope the single-valued attribute).
    ch = StubCH(
        returns=[
            {"memory_key": "k", "content_excerpt": "v", "event_date": "2024-01-01", "distance": 0.1}
        ]
    )
    hits = await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=[],
        run_id=None,
    )
    assert hits == []
    # No CH call when there's no entity to restrict on.
    assert ch.calls == []


@pytest.mark.asyncio
async def test_returns_observation_hit_with_current_and_as_of() -> None:
    ch = StubCH(
        returns=[
            {
                "memory_key": "user_current_employer",
                "content_excerpt": "ACME Corp",
                "event_date": "2024-05-01",
                "distance": 0.23,
            }
        ]
    )
    hits = await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["employer"],
        run_id=None,
    )
    assert len(hits) == 1
    h = hits[0]
    assert isinstance(h, SearchHit)
    assert h.source == "observation"
    assert "current" in h.content_excerpt
    assert "as of" in h.content_excerpt
    assert "2024-05-01" in h.content_excerpt
    assert "ACME Corp" in h.content_excerpt
    assert h.valid_at == "2024-05-01"  # label only
    assert abs(h.rank_score - 0.77) < 1e-9


@pytest.mark.asyncio
async def test_sql_uses_row_number_window_latest_dated() -> None:
    # The latest-dated selection is a window function partitioned by the
    # single-valued attribute key, ordered by event date DESC, kept at rn=1.
    ch = StubCH(returns=[])
    await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["employer"],
        run_id=None,
    )
    sql, params = ch.calls[0]
    assert "row_number() OVER" in sql
    assert "PARTITION BY memory_key" in sql
    assert "ORDER BY coalesce(temporal_anchor, valid_at) DESC" in sql
    assert "WHERE rn = 1" in sql
    assert "hasAny(entities, {ents:Array(String)})" in sql
    assert params["ents"] == ["employer"]


@pytest.mark.asyncio
async def test_sql_keeps_to_the_reads_user_session_and_session_set() -> None:
    """The value comes from a row inside the read's user and session bounds: the statement
    tests the row's user, session and session set against the read's, and a read that
    names none of them reads every session of the rows written for no user."""
    ch = StubCH(returns=[])
    await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id="s1",
        session_ids=["s1", "s2"],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["employer"],
        run_id=None,
    )
    sql, params = ch.calls[0]
    assert "user_id = {user_id:String}" in sql and params["user_id"] == "u"
    assert "session_id = {session_id:String}" in sql and params["session_id"] == "s1"
    assert "session_id IN {session_ids:Array(String)}" in sql
    assert params["session_ids"] == ["s1", "s2"]

    unbounded = StubCH(returns=[])
    await fetch_current_state_observation(
        unbounded,
        org="o",
        namespace="ns",
        agent="bot",
        user_id=None,
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["employer"],
        run_id=None,
    )
    sql, params = unbounded.calls[0]
    assert "user_id = {user_id:String}" in sql and params["user_id"] == "-"
    assert "session_id =" not in sql and "session_id IN" not in sql
    assert "session_id" not in params and "session_ids" not in params


@pytest.mark.asyncio
async def test_fail_open_empty_on_ch_error() -> None:
    ch = StubCH(raise_on_query=True)
    hits = await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["employer"],
        run_id=None,
    )
    assert hits == []


@pytest.mark.asyncio
async def test_no_dated_row_returns_empty() -> None:
    ch = StubCH(returns=[])
    hits = await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["employer"],
        run_id=None,
    )
    assert hits == []


@pytest.mark.asyncio
async def test_undated_event_omits_as_of_label() -> None:
    # coalesce sentinel reads as undated; the excerpt then omits the "as of".
    ch = StubCH(
        returns=[
            {
                "memory_key": "user_current_city",
                "content_excerpt": "Berlin",
                "event_date": "1970-01-01",
                "distance": 0.4,
            }
        ]
    )
    hits = await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["city"],
        run_id=None,
    )
    assert hits[0].valid_at == ""
    assert "as of" not in hits[0].content_excerpt
    assert "current" in hits[0].content_excerpt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "verified", "served"),
    [
        ("asserted", 0, ""),
        ("", 0, "imported"),
        ("imported", 1, "imported"),
        ("external", 1, "external"),
        ("external", 0, "external"),
    ],
)
async def test_an_observation_names_the_copied_class_of_its_row_and_its_attestation(
    stored: str, verified: int, served: str
) -> None:
    """The observation repeats its row's text, so it names the copied class of the row's
    (`imported` for a row that names none) and whether the row is `external` with no
    attestation live, which memory.ask's probation reads: an attested `external` row's
    observation speaks, an unattested one's is held."""
    from server.memory.app.search.assemble import _summary_hit_to_wire
    from server.memory.domain.probation import is_probationary

    ch = StubCH(
        returns=[
            {
                "memory_key": "vendor_price",
                "content_excerpt": "$12",
                "source_class": stored,
                "verified": verified,
                "event_date": "2024-05-01",
                "distance": 0.2,
            }
        ]
    )
    (hit,) = await fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        session_id=None,
        session_ids=[],
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["vendor"],
        run_id=None,
    )
    ((sql, _),) = ch.calls
    assert "source_class, verified, event_date" in sql
    wire = _summary_hit_to_wire("ns", hit)
    held = stored == "external" and not verified
    assert (wire.source, wire.source_class, wire._repeats_unattested_external) == (
        "observation",
        served,
        held,
    )
    assert is_probationary(wire) is held


@pytest.mark.asyncio
async def test_the_quoted_row_of_a_derived_shadow_goes_to_the_runs_record() -> None:
    """The hit quotes a row under no key of its own: the row's shadow and label set are
    noted where the leg reads it, so the run's next write takes the label, and the hit
    keeps the row's identity, namespace and label columns, which a parked page tests its
    reader against."""
    from server.core import request_work

    ch = StubCH(
        returns=[
            {
                "namespace": "ns~derived",
                "agent": "bot",
                "user_id": "u",
                "session_id": "s1",
                "memory_key": "user_current_employer",
                "version": 3,
                "label_set_id": 7,
                "reach_removed": ["finance#0:default_label"],
                "content_excerpt": "ACME Corp",
                "event_date": "2024-05-01",
                "distance": 0.23,
            }
        ]
    )
    with request_work.collect_served() as served:
        (hit,) = await fetch_current_state_observation(
            ch,
            org="o",
            namespace="ns",
            agent="bot",
            user_id="u",
            session_id=None,
            session_ids=[],
            query_vec=[0.1],
            embedding_model="m",
            entity_filter=["acme"],
            run_id=None,
        )
    assert hit.source == "observation"
    assert served.label_sets == {("ns~derived", 7)} and served.namespaces == {"ns"}
    assert (hit.identity, hit.row_namespace) == (("bot", "u", "s1"), "ns~derived")
    assert hit.label == (7, ("finance#0:default_label",), ())
    (sql, _), *_ = ch.calls
    assert "agent, user_id, session_id" in sql and "reach_removed" in sql
