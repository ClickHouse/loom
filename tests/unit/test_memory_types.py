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


def test_the_built_in_types_hold_every_type_loom_names() -> None:
    """`BUILT_IN_TYPES` is the one list of the memory types Loom ships. Fails when a type
    one of this module's sets names, the default of a write, the type a procedure is
    stored under or a type `memory.search` and `memory.ask` take as a filter is missing
    from it, or when it holds a name that is none of them."""
    from typing import get_args

    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.domain import memory_types, procedural_contract

    def filters(model: type) -> set[str]:
        options = get_args(model.model_fields["memory_type"].annotation)
        return {name for option in options for name in get_args(option)}

    named = (
        memory_types.NON_SEARCHABLE_TYPES
        | memory_types.HIDDEN_FROM_UNFILTERED_SEARCH
        | memory_types.KEY_IDENTIFIED_TYPES
        | filters(MemorySearchInput)
        | filters(MemoryAskInput)
        | {MemorySetInput.model_fields["memory_type"].default, procedural_contract.PROCEDURAL_TYPE}
    )
    assert memory_types.BUILT_IN_TYPES == named
    assert {"semantic", "preference", "procedural"} <= filters(MemorySearchInput)
    assert isinstance(memory_types.BUILT_IN_TYPES, frozenset)
    assert set(NOT_SEARCHABLE_ADVISORIES) <= memory_types.BUILT_IN_TYPES


def test_the_provenance_page_lists_every_built_in_type() -> None:
    """The page that says which names a count serves as written lists the memory types
    Loom ships. Fails when its list and `BUILT_IN_TYPES` differ."""
    import re
    from pathlib import Path

    from server.memory.domain.memory_types import BUILT_IN_TYPES

    page = Path(__file__).parents[2] / "docs" / "features" / "provenance.md"
    said = r"A memory type Loom ships is served as written there \(([^)]*)\)"
    (listed,) = re.findall(said, page.read_text(encoding="utf-8"))
    assert set(re.findall(r"`([a-z_]+)`", listed)) == BUILT_IN_TYPES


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
