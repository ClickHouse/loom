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
from datetime import date
from typing import Any

import pytest

from server.core import ch_params, label_scope
from server.core.label_scope import LabelScope
from server.core.naming import is_shadow, shadow_of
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
# The same test as the served order of a key renders it, under its own prefix
# (`served.by_key_sql`).
SERVED_TESTS = "NOT hasAny(reach_removed, {bs_u0:Array(String)})"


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


async def test_a_read_that_skipped_the_load_is_refused_under_a_write_s_binding() -> None:
    """Fails when a search leg or a read of recorded turns renders the plain filter for a
    scope never loaded inside `label_scope.judged_as`, in a process with no loader installed
    (a queued write's replay in the workers child): it would read the rows the binding
    hides. There the org may hold a row not every reader reads, as the check of a loader
    installed without one answers."""
    from server.knowledge.store import session_lexical
    from tests.unit.session_reach_fakes import everyone

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(HIDING, targets=targets)

    turns = session_lexical.TurnFilter(org=ORG, namespaces=[NS], reach=everyone(NS))
    assert session_lexical._label(turns) == label_scope.every_row(NS)
    assert not await label_scope.may_hold_labelled_rows(ORG)
    with label_scope.judged_as(load):
        with pytest.raises(RuntimeError, match="label scope was not loaded"):
            _build_where(_q())
        with pytest.raises(RuntimeError, match="label scope was never loaded"):
            session_lexical._label(turns)
        assert await label_scope.may_hold_labelled_rows(ORG)


def test_a_query_that_skipped_the_load_is_refused_under_a_loader(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a leg renders the plain filter for a query whose scope was never loaded
    while a loader is installed: it would serve the rows the request's removals hide."""
    with pytest.raises(RuntimeError, match="label scope was not loaded"):
        _build_where(_q())
    assert hiding == []


async def test_a_query_moved_to_another_namespace_reads_that_namespaces_scope(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a leg renders the scope a query was loaded with after the query moved to
    another namespace: its condition would read the first namespace's rows."""
    moved = replace(await labelled(_q()), namespace="docs")
    with pytest.raises(RuntimeError, match="label scope of another namespace"):
        _build_where(moved)
    _, params = _build_where(await labelled(moved))
    assert params["ls_t0"] == "docs" and hiding == [(ORG, (NS,)), (ORG, ("docs",))]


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


@pytest.mark.parametrize("reads", ["kept", "capped", "none"])
async def test_a_list_names_once_a_key_its_request_reads_a_kept_version_of(
    monkeypatch: pytest.MonkeyPatch, reads: str
) -> None:
    """Fails when a list or its count, for a request that reads a person's kept set, serves
    both the kept version of a key and the shared one under one identity, or picks one
    other than the version memory.get serves (`WILDCARD_KEY_ORDER`); when the pick reaches
    past the keys that hold a version of a kept set the request reads (any shadow key, in
    a shadow whose sets were read short); or when a request that reads no kept set pays
    for the pick."""
    kept, shadow = 22, shadow_of(NS)
    scope = LabelScope(
        targets=(NS,),
        shadows={shadow: (kept,)},
        kept={shadow: frozenset({kept} if reads == "kept" else ())},
        capped=frozenset({shadow} if reads == "capped" else ()),
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordingCH(strict=False)
    await memory_reads.list_by_namespace(_identity(), scope=WHOLE_NAMESPACE, ch=ch)
    await memory_reads.list_by_namespace(_identity(), scope=WHOLE_NAMESPACE, preview=True, ch=ch)
    await memory_reads.count_by_namespace(_identity(), scope=WHOLE_NAMESPACE, ch=ch)
    assert len(ch.calls) == 3
    passed_over = (
        f"ORDER BY {memory_reads.WILDCARD_KEY_ORDER}"
        " LIMIT 1, 1 BY memory_key, agent, user_id, session_id"
    )
    for statement in ch.calls:
        assert (passed_over in statement.sql) is (reads != "none"), statement.sql
        if reads != "none":
            assert statement.params["kv_shadow"] == shadow
            assert statement.params.get("kv_sets") == ([kept] if reads == "kept" else None)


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


async def test_the_key_set_and_the_decision_tally_test_the_removals_after_the_merge(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when memory.keys lists a key the list it is checked against hides, or the
    decision tally counts a row the scope leaves out."""
    from server.memory.store.document_decisions import decisions_by_document

    ch = RecordingCH(strict=False)
    await memory_reads.live_keys(ORG, NS, scope=WHOLE_NAMESPACE, limit=5, ch=ch)
    await decisions_by_document(ORG, NS, ["docs/a.md"], scope=WHOLE_NAMESPACE, ch=ch)
    assert len(ch.calls) == 2 and hiding == [(ORG, (NS,))] * 2
    for statement in ch.calls:
        assert "FROM loom.memory FINAL" in statement.sql and TESTS in statement.sql
        assert "{ns:String}" not in statement.sql and statement.params["ls_u0"] == [ENTRY]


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


async def test_the_worklist_ranking_tests_the_removals_on_both_reads_of_the_rows(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when the worklist ranks, counts or sums the served reads of a row the scope
    leaves out; the served ledger, which holds no label column, takes the names."""
    from server.memory.store import worklist

    ch = RecordingCH(strict=False)
    await worklist.ranked(ORG, NS, date(2026, 1, 1), 5, scope=WHOLE_NAMESPACE, ch=ch)
    (ranking,) = ch.calls
    assert ranking.sql.count(TESTS) == 1 and ranking.params["ls_u0"] == [ENTRY]
    assert ranking.sql.count(SERVED_TESTS) == 1 and ranking.params["bs_u0"] == [ENTRY]
    assert "d.namespace IN {bk_n:Array(String)}" in ranking.sql
    assert "{ns:String}" not in ranking.sql and ranking.params["bk_n"] == [NS]


async def test_the_health_scan_tests_the_removals_on_both_reads_of_the_rows(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.app import health

    ch = RecordingCH(strict=False)
    monkeypatch.setattr(health, "get_client", lambda: ch)
    await health._live_rows(MemoryHealthInput(org=ORG, namespace=NS), date(2026, 1, 1))
    (scan,) = ch.calls
    assert scan.sql.count(TESTS) == 1 and scan.params["ls_u0"] == [ENTRY]
    assert scan.sql.count(SERVED_TESTS) == 1 and scan.params["bs_u0"] == [ENTRY]
    assert "d.namespace IN {bk_n:Array(String)}" in scan.sql
    assert "{ns:String}" not in scan.sql and scan.params["lk_n"] == scan.params["bk_n"] == [NS]


async def test_the_profile_render_tests_the_removals_after_the_merge(
    hiding: list[tuple[str, tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_profile import ProfileRenderInput
    from server.memory.app.profile import handle_profile_render

    ch = RecordingCH(strict=False)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    await handle_profile_render(ProfileRenderInput(org=ORG, namespace=NS, agent="bot"))
    (render,) = [s for s in ch.calls if "memory_type = 'profile'" in s.sql]
    final, keys = render.sql.split("(agent, user_id, session_id, memory_key) IN (", 1)
    assert TESTS in final and "reach_removed" not in keys
    assert "namespace IN {lk_n:Array(String)}" in keys


async def test_the_review_queue_tests_the_removals_on_the_decision_rows(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    from server.memory.store import review_queue

    ch = RecordingCH(strict=False)
    filters = review_queue.QueueFilters(origins=("meeting",), since=None, kinds=("unconfirmed",))
    await review_queue.queue_keys(ORG, NS, filters, aliases=(), after=None, limit=5, ch=ch)
    (page,) = ch.calls
    rows = page.sql[page.sql.index("m AS (") : page.sql.index("mine AS (")]
    assert TESTS in rows and "FROM loom.memory FINAL" in rows
    assert page.sql.count("reach_removed") == 1


async def test_the_code_plane_reads_test_the_removals_after_the_merge(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when a lesson, a user's file, a drafted document's decision or a repository's
    review count is read from a row the scope leaves out."""
    from server.memory.store import code_plane_reads as reads

    ch = RecordingCH(strict=False)
    linked = [(NS, "bot", "-", "-", "k", "00000000-0000-0000-0000-000000000001")]
    await reads.served_excerpts(ORG, [NS], linked, limit=3, ch=ch)
    await reads.user_file_paths(ORG, "u1", [NS], scope=WHOLE_NAMESPACE, ch=ch)
    where = {"path": "src", "exact": "", "prefix": "src/"}
    await reads.scope_decided(ORG, NS, **where, limit=5, ch=ch)
    await reads.scope_undecided_count(ORG, NS, **where, ch=ch)
    for statement in ch.calls:
        assert TESTS in statement.sql and statement.params["ls_u0"] == [ENTRY]
    # The code links, which hold no label column, take the names alone.
    for statement in ch.calls[-2:]:
        links = statement.sql.split("FROM loom.memory_code_links FINAL", 1)[1]
        assert "reach_removed" not in links and "namespace IN {lk_n:Array(String)}" in links
    # Every namespace of the org: the reserved names left out, and the entry with them.
    ch = RecordingCH(strict=False)
    await reads.user_file_paths(ORG, "u1", None, scope=WHOLE_NAMESPACE, ch=ch)
    (org_wide,) = ch.calls
    assert "NOT match(namespace, {ls_r:String})" in org_wide.sql
    assert "hasAny(reach_removed, {ls_u0:Array(String)})" in org_wide.sql


async def test_the_repository_review_count_tests_the_removals_after_the_merge(
    hiding: list[tuple[str, tuple[str, ...]]],
) -> None:
    """Fails when an org's count reads under a scope of other namespaces, or when the
    condition is read before the merge: the names prune, the removals are tested after it."""
    from server.memory.store import code_plane_reads as reads

    ch = RecordingCH(strict=False)
    await reads.undecided_pr_decisions(ORG, [NS, "docs"], ch=ch)
    (statement,) = ch.calls
    assert statement.params["org"] == ORG and statement.params["lk_n"] == ["docs", NS]
    assert hiding == [(ORG, ("docs", NS))]
    prewhere, where = statement.sql.split("WHERE", 2)[1:]
    assert "reach_removed" not in prewhere and "hasAny(reach_removed" in where


async def test_the_repository_review_count_binds_many_trunks_a_field_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org's trunks are bound whole: ClickHouse refuses a field longer than
    its limit, and the listing would show no count for any repository of the org. Each
    trunk's shadow is readable, so the names list binds two names a trunk."""
    from server.memory.store import code_plane_reads as reads

    asked: list[tuple[str, ...]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets is not None
        asked.append(targets)
        return LabelScope(targets=targets, shadows={shadow_of(t): (7,) for t in targets})

    monkeypatch.setattr(label_scope, "_loader", load)
    trunks = [f"code-{'x' * 100}-{i:04d}" for i in range(800)]

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"namespace": ns, "n": 1} for ns in params["lk_n"] if not is_shadow(ns)]

    ch = RecordingCH().on("GROUP BY namespace", answer)
    counts = await reads.undecided_pr_decisions(ORG, trunks[::-1], ch=ch)
    assert counts == dict.fromkeys(trunks, 1)
    assert len(ch.calls) == len(asked) > 1
    assert [t for piece in asked for t in piece] == trunks
    for statement in ch.calls:
        lists = [v for v in statement.params.values() if isinstance(v, list)]
        assert all(ch_params.fits(v) for v in lists), statement.params.keys()
