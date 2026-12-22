"""Memory search and list reads take their namespace condition from `label_scope`.

Under a request whose scope leaves out rows of the namespace (a removal entry lapsed and
the reader does not hold it), every serving read of `loom.memory` and its embeddings
tests `reach_removed` where versions are resolved (a FINAL WHERE), and a read before the
merge (a PREWHERE, a pre-FINAL key subquery, a fetch of located versions) takes the
namespace names alone. With nothing left out the condition is the plain namespace filter.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app.retrieval.label import labelled
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.store import Identity, inspect
from server.memory.store import reads as memory_reads
from tests.unit.ch_fake import RecordingCH
from tests.unit.memory_rows import projection_row

ORG, NS = "acme", "team"
ENTRY = "finance#0:default_label"
HIDING = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
TESTS = "NOT hasAny(reach_removed, {ls_u0:Array(String)})"


@pytest.fixture
def hiding(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, tuple[str, ...]]]]:
    """A loader whose scope of the namespace leaves out the rows carrying `ENTRY`; the
    (org, targets) of every call it answers."""
    asked: list[tuple[str, tuple[str, ...]]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, tuple(targets or ())))
        return replace(HIDING, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    yield asked


def _q(**overrides: Any) -> SearchQuery:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "scope": "private",
        "agent": "bot",
        "embedding_model": "m",
        "query_vec": [0.1, 0.2],
        "top_k": 5,
    }
    return SearchQuery(**{**base, **overrides})


def _identity() -> Identity:
    return Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")


async def test_a_search_reads_under_the_scope_it_loads_once(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a search leg renders the plain filter under a scope that leaves rows
    out, or loads the scope again for a query that carries it."""
    q = await labelled(_q())
    assert q.label == HIDING and hiding == [(ORG, (NS,))]
    assert await labelled(q) is q and len(hiding) == 1
    where, params = _build_where(q)
    assert "((e.namespace = {ls_t0:String}) AND NOT hasAny(e.reach_removed, " in where[1]
    assert params["ls_t0"] == NS and params["ls_u0"] == [ENTRY]


def test_a_query_with_no_scope_reads_the_plain_filter_without_a_loader() -> None:
    where, params = _build_where(_q())
    assert where[1] == "(e.namespace = {ls_t0:String})" and params["ls_t0"] == NS
    assert not any("reach_removed" in term for term in where)


def test_a_query_that_skipped_the_load_is_refused_under_a_loader(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a leg renders the plain filter for a query whose scope was never loaded
    while a loader is installed: it would serve the rows the request's removals hide."""
    with pytest.raises(RuntimeError, match="label scope was not loaded"):
        _build_where(_q())
    assert hiding == []


async def test_the_list_and_its_count_test_the_removals_after_the_merge(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a list page or its count serves a row the scope leaves out, or when the
    pinned keys, found before the merge, test a removal an older version lacks."""
    ch = RecordingCH(strict=False)
    await memory_reads.list_by_namespace(
        _identity(), scope=WHOLE_NAMESPACE, pinned_only=True, ch=ch
    )
    await memory_reads.count_by_namespace(
        _identity(), scope=WHOLE_NAMESPACE, pinned_only=True, ch=ch
    )
    for statement in ch.calls:
        final, keys = statement.sql.split("SELECT agent, user_id, session_id, memory_key", 1)
        assert TESTS in final and "FROM loom.memory FINAL" in final
        assert "reach_removed" not in keys and "namespace IN {lk_n:Array(String)}" in keys
        assert statement.params["ls_u0"] == [ENTRY] and statement.params["lk_n"] == [NS]


async def test_a_preview_page_fetches_its_located_versions_by_names_alone(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    ch = RecordingCH(strict=False).on(
        "FROM loom.memory FINAL", [projection_row(org=ORG, namespace=NS, memory_key="k")]
    )
    rows = await memory_reads.list_by_namespace(
        _identity(), scope=WHOLE_NAMESPACE, preview=True, ch=ch
    )
    located, fetched = ch.calls
    assert TESTS in located.sql
    assert "reach_removed" not in fetched.sql
    assert "namespace IN {lk_n:Array(String)}" in fetched.sql
    assert fetched.params["lk_n"] == [NS] and [r.memory_key for r in rows] == ["k"]


async def test_the_inventory_counts_test_the_removals(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    ch = RecordingCH(strict=False)
    await memory_reads.live_tally(ORG, NS, scope=WHOLE_NAMESPACE, ch=ch)
    await memory_reads.live_row_count(ORG, NS, ch=ch)
    await memory_reads.identity_tally(ORG, NS, "agent", scope=WHOLE_NAMESPACE, limit=5, ch=ch)
    assert len(ch.calls) == 3
    for statement in ch.calls:
        assert TESTS in statement.sql and statement.params["ls_u0"] == [ENTRY]


async def test_the_inspect_views_test_the_removals_and_fetch_by_names(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a view of a subject counts, tags, files or lists a row the scope leaves
    out, or when the filings, which hold no label column, are read by the condition."""

    async def served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(inspect, "served_rows", served)
    located = {"id": "00000000-0000-0000-0000-000000000001", "version": 3, "sensitivity": ""}
    ch = RecordingCH(strict=False).on("ORDER BY updated_at DESC", [located])
    args = (ORG, NS, "user", "u1", "own")
    await inspect.view_counts(*args, scope=WHOLE_NAMESPACE, ch=ch)
    await inspect.view_tags(*args, scope=WHOLE_NAMESPACE, limit=5, ch=ch)
    await inspect.view_categories(*args, scope=WHOLE_NAMESPACE, ch=ch)
    await inspect.view_newest(*args, scope=WHOLE_NAMESPACE, limit=5, ch=ch)
    counts, tags, categories, newest, previews = ch.calls
    for statement in (counts, tags, categories, newest):
        assert TESTS in statement.sql
    filings = categories.sql.split("INNER JOIN", 1)[0]
    assert "reach_removed" not in filings and "namespace IN {lk_n:Array(String)}" in filings
    assert "reach_removed" not in previews.sql and previews.params["lk_n"] == [NS]
