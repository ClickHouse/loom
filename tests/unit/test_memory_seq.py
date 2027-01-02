"""A memory's position: stored on the row, filtered in search, read from a question."""

from __future__ import annotations

from datetime import datetime

import pytest
from pydantic import ValidationError

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.ask.seq_filter import with_seq_filter
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.domain.seq_ref import seq_filter_for
from server.memory.store.rows import MemoryRow, build_first_version_row, build_revision_row

_NOW = datetime(2026, 6, 1, 12, 0, 0)
_SHA = "a" * 64


def _query(**overrides: object) -> SearchQuery:
    base: dict[str, object] = {
        "org": "o",
        "namespace": "n",
        "scope": "private",
        "agent": "a",
        "embedding_model": "m",
        "query_vec": [0.1],
        "top_k": 5,
    }
    base.update(overrides)
    return SearchQuery(**base)  # type: ignore[arg-type]


def _new(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "step",
        "confidence": 1.0,
        "version": 1,
        "content_sha256": _SHA,
        "actor": "process:writer",
        "source_class": "asserted",
    }
    row.update(overrides)
    return row


def test_a_new_row_stores_the_position_it_was_given_and_none_otherwise() -> None:
    numbered = build_first_version_row(_new(seq=18), now=_NOW)
    plain = build_first_version_row(_new(), now=_NOW)
    assert numbered["seq"] == 18
    assert plain["seq"] is None


def test_a_revision_keeps_the_position_until_the_write_sets_one() -> None:
    existing = MemoryRow.from_snapshot(build_first_version_row(_new(seq=18), now=_NOW))
    kept = build_revision_row(existing, _new(value="later", version=2))
    moved = build_revision_row(existing, _new(value="later", version=2, seq=19))
    cleared = build_revision_row(existing, _new(value="later", version=2, seq=None))
    assert kept["seq"] == 18
    assert moved["seq"] == 19
    assert cleared["seq"] is None


def test_exact_and_range_filters_join_the_head() -> None:
    exact, exact_params = _build_where(_query(seq=18))
    exact_sql = " ".join(exact)
    assert "seq = {seq:Int64}" in exact_sql
    assert "loom.memory FINAL" in exact_sql
    assert exact_params["seq"] == 18

    ranged, ranged_params = _build_where(_query(seq_from=41, seq_to=43))
    ranged_sql = " ".join(ranged)
    assert "seq >= {seq_from:Int64}" in ranged_sql
    assert "seq <= {seq_to:Int64}" in ranged_sql
    assert ranged_params["seq_from"] == 41
    assert ranged_params["seq_to"] == 43


def test_a_neighbour_window_stays_inside_one_sequence() -> None:
    where, params = _build_where(_query(near_seq=18, seq_window=1))
    sql = " ".join(where)
    assert "seq BETWEEN {near_lo:Int64} AND {near_hi:Int64}" in sql
    assert "(user_id, session_id, run_id, source_resource_id) IN" in sql
    assert params["near_lo"] == 17
    assert params["near_hi"] == 19
    assert params["near_seq"] == 18

    edge, edge_params = _build_where(_query(near_seq=2**63 - 1, seq_window=1))
    assert "seq BETWEEN" in " ".join(edge)
    assert edge_params["near_hi"] == 2**63 - 1
    assert edge_params["near_lo"] == 2**63 - 2


def test_an_unset_position_adds_no_predicate() -> None:
    where, _params = _build_where(_query())
    assert "seq " not in " ".join(where)


def test_window_without_a_position_is_refused() -> None:
    with pytest.raises(ValidationError, match="near_seq"):
        MemorySearchInput(org="o", namespace="n", query="q", window=2)


@pytest.mark.parametrize(
    ("question", "seq", "seq_from", "seq_to"),
    [
        ("At step 18, what action did the agent execute?", 18, None, None),
        ("turn 7", 7, None, None),
        ("step 180", 180, None, None),
        ("What action followed step 10?", 11, None, None),
        ("the step after 10", 11, None, None),
        ("before step 10", 9, None, None),
        ("What happened between step 40 and step 44?", None, 41, 43),
        ("between steps 40 and 44", None, 41, 43),
        ("steps 40 to 44", None, 40, 44),
        ("from step 40 through step 44", None, 40, 44),
        ("how did the drawer change", None, None, None),
    ],
)
def test_a_question_names_one_position(
    question: str, seq: int | None, seq_from: int | None, seq_to: int | None
) -> None:
    parsed = seq_filter_for(question)
    if seq is None and seq_from is None and seq_to is None:
        assert parsed is None
        return
    assert parsed is not None
    assert parsed.seq == seq
    assert parsed.seq_from == seq_from
    assert parsed.seq_to == seq_to


def test_a_number_past_int64_is_not_a_position() -> None:
    assert seq_filter_for("at step 999999999999999999999") is None


@pytest.mark.asyncio
async def test_ask_applies_the_position_only_when_the_namespace_stores_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search = MemorySearchInput(org="o", namespace="n", query="q")

    async def numbered(org: str, namespace: str, *, ch: object = None) -> bool:
        return True

    monkeypatch.setattr("server.memory.app.ask.seq_filter.any_numbered", numbered)
    at = await with_seq_filter(search, "At step 18, what action did the agent execute?")
    between = await with_seq_filter(search, "What happened between step 40 and step 44?")
    followed = await with_seq_filter(search, "What action followed step 10?")
    assert at.seq == 18
    assert (between.seq_from, between.seq_to) == (41, 43)
    assert followed.seq == 11

    async def unnumbered(org: str, namespace: str, *, ch: object = None) -> bool:
        return False

    monkeypatch.setattr("server.memory.app.ask.seq_filter.any_numbered", unnumbered)
    plain = await with_seq_filter(search, "At step 18, what action did the agent execute?")
    assert plain.seq is None

    async def down(org: str, namespace: str, *, ch: object = None) -> bool:
        raise RuntimeError("memory unread")

    monkeypatch.setattr("server.memory.app.ask.seq_filter.any_numbered", down)
    fallen = await with_seq_filter(search, "at step 18")
    assert fallen.seq is None
