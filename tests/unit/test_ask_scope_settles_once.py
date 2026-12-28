"""memory.ask reads the deployment's default namespace scope once: the searches that
widen its pool carry the scope its first search settled."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.ask import pool
from server.memory.app.search.telemetry import _build_trace_row
from server.observability import genai
from server.settings import settings

COMPOUND = "How many cats do I have? Additionally, how many dogs do I have?"


@pytest.mark.parametrize(
    ("asked", "sent"), [(None, [None, "all_mine"]), ("this", ["this", "this"])]
)
async def test_the_widening_searches_read_the_scope_the_first_search_settled(
    monkeypatch: pytest.MonkeyPatch, asked: str | None, sent: list[str | None]
) -> None:
    """Fails when the search of the second part of a compound question is sent with no
    scope: it then reads the deployment default again, which here changed after the
    first search settled it, and one ask pools rows of two scopes."""
    default = ["all_mine"]
    scopes: list[str | None] = []

    async def _search(search_input: MemorySearchInput) -> NS:
        scopes.append(search_input.namespace_scope)
        settled = search_input.model_copy(
            update={"namespace_scope": search_input.namespace_scope or default[0]}
        )
        default[0] = "this"  # the default changes once the first search settled
        return NS(results=[], _settled_input=settled)

    async def _no_masks(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr(pool, "superseded_rows_for_pool", _no_masks)
    run = pool._AskRun(
        search_input=MemorySearchInput(
            org="o", namespace="ns", query=COMPOUND, namespace_scope=asked
        ),
        question=COMPOUND,
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
        held_out=True,
    )
    await pool._retrieve(run)
    await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    assert scopes == sent


CHAIN = "Which office does the manager of the example.com data team work from?"


@pytest.mark.parametrize(
    ("pooled", "stored"),
    [
        (["asserted", "derived"], "derived"),
        (["asserted", "external"], "external"),
        (["asserted", ""], "imported"),
    ],
)
async def test_the_entity_follow_search_names_the_class_of_the_pool_it_was_drawn_from(
    monkeypatch: pytest.MonkeyPatch, pooled: list[str], stored: str
) -> None:
    """The follow search's query holds a name drawn from the pool's hits, so its trace row
    stores their class: copied when a pooled hit is, or names none, else `derived`. No
    read tells whether a memory holds a rolling copy's words, so the row stores no query
    text, even where the namespace captures text. Fails when the search is sent with no
    class, which the trace log reads as the caller's own query, or marked as holding no
    rolling copy."""
    sent: list[tuple[str, str]] = []

    async def _search(search_input: MemorySearchInput) -> NS:
        row = _build_trace_row(search_input, NS(results=[]), NS(model_name="m"), 1)
        sent.append((row["source_class"], row["query"]))
        return NS(results=[])

    async def _no_rows(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr(pool, "bridge_entities", lambda *_a, **_k: ["Robin Doe"])
    monkeypatch.setattr(pool, "bridge_rows_by_key", _no_rows)
    run = pool._AskRun(
        search_input=MemorySearchInput(org="o", namespace="ns", query=CHAIN),
        question=CHAIN,
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
        held_out=True,
    )
    run.ranked = [NS(memory_key=f"k{i}", source_class=cls) for i, cls in enumerate(pooled)]
    genai.set_identity(org="o", namespace="ns", capture_level="all")
    try:
        await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    finally:
        genai.set_identity()
    assert sent == [(stored, "")]
