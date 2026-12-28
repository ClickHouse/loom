"""Unit tests for server.memory.domain.memory_types — the shared NON_SEARCHABLE_TYPES
constant and is_searchable_type() helper.

The constant is load-bearing: it gates BOTH whether a write produces an
embedding (memory/app/handlers.py) and whether a row appears in unfiltered
search results (memory/app/retrieval/). Removing or renaming a
type here without updating both sides breaks one of them. These tests pin
the contract.
"""

from __future__ import annotations

import pytest

from server.memory.domain.memory_types import (
    NON_SEARCHABLE_TYPES,
    NOT_SEARCHABLE_ADVISORIES,
    is_searchable_type,
)


def test_episodic_is_non_searchable() -> None:
    """episodic is session-scoped, replayed by recency — never embedded."""
    assert "episodic" in NON_SEARCHABLE_TYPES
    assert is_searchable_type("episodic") is False


def test_block_is_non_searchable() -> None:
    """block is always-loaded prompt context, fetched by exact label —
    never embedded. If this assertion fails, blocks.set will start
    writing embedding rows again and memory.search will surface
    persona text in results."""
    assert "profile" in NON_SEARCHABLE_TYPES
    assert is_searchable_type("profile") is False


def test_canonical_types_are_searchable() -> None:
    """The legacy 4-type taxonomy minus episodic is the searchable core."""
    for t in ("semantic", "procedural", "preference"):
        assert is_searchable_type(t), f"{t!r} must be searchable"


def test_custom_types_are_searchable_by_default() -> None:
    """Open-set design: custom memory_types (e.g. 'observation',
    'decision', 'lesson') participate in the searchable workflow
    without explicit opt-in. Only the deny-list excludes."""
    for t in ("observation", "decision", "lesson", "rule", "fact"):
        assert is_searchable_type(t), f"custom type {t!r} must be searchable by default"


def test_non_searchable_is_frozen() -> None:
    """The set is immutable so callers can't accidentally mutate the
    shared state (e.g. a test that did `NON_SEARCHABLE_TYPES.add(...)`
    would persist into subsequent tests)."""
    assert isinstance(NON_SEARCHABLE_TYPES, frozenset)
    with pytest.raises(AttributeError):
        NON_SEARCHABLE_TYPES.add("anything")  # type: ignore[attr-defined]


def test_every_type_memory_search_leaves_out_has_its_advisory() -> None:
    """A write of a type memory.search leaves out says so (`memory.set` advisories), so a
    type added to the set needs its line."""
    assert set(NOT_SEARCHABLE_ADVISORIES) == NON_SEARCHABLE_TYPES


def test_is_searchable_type_handles_empty_string() -> None:
    """Edge case: an empty memory_type isn't in the deny-list, so it's
    technically "searchable" — but the schema and validators upstream
    reject empty strings. Lock the helper's behavior just so the empty-
    string case isn't a future surprise."""
    assert is_searchable_type("") is True


def test_callers_in_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """A type added to the shared exclusions leaves both embedding and default search."""
    from server.memory.app import handlers, write
    from server.memory.domain import memory_types
    from server.memory.domain.search_sql import _build_where
    from server.memory.domain.search_types import SearchQuery

    excluded = NON_SEARCHABLE_TYPES | {"example"}
    monkeypatch.setattr(memory_types, "NON_SEARCHABLE_TYPES", excluded)
    assert handlers.is_searchable_type is is_searchable_type
    assert not handlers.is_searchable_type("example")
    assert not write.is_embedded("example")
    assert write.is_embedded("semantic")

    query = SearchQuery(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        embedding_model="fake",
        query_vec=[0.1],
        top_k=5,
    )
    where, params = _build_where(query)
    assert "e.memory_type NOT IN {non_searchable:Array(String)}" in where
    assert set(params["non_searchable"]) == excluded | memory_types.HIDDEN_FROM_UNFILTERED_SEARCH
