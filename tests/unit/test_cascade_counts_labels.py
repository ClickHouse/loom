"""The cascade's counts of a namespace's decisions (`knowledge.inspect`'s `cascade`,
`knowledge.source.inspect`'s and `knowledge.source.list`'s `cascade`) on clickhouse-local
against the real tables count only the edges whose decision row the caller is served
(`decision_lineage.cascade_counts`, `cascade_by_source`, `cascade_by_sources`).

An edge of `loom.decision_sources` is served only with its decision, a `loom.memory` row
read under the caller's label scope (`label_scope.DERIVED_TABLES`), so counting one serves
it. Each case runs one request against worlds that differ by one decision: its row
carries a removal entry the caller does not hold, it has no row, or it is not there at
all. The answer, every statement with what it was asked, the label scope loads and
whether the request holds its store figures back must be the same in each: the count
reads the hidden row before the condition leaves it out, so the scope and the org decide
the hold before the first counted statement (`request_work.withhold_store_parts_under`).
An edge whose decision has no row (a purged decision's `deleted` edge, an earlier
incarnation's) cannot be judged, so it counts only for a caller whose scope leaves no row
of the namespace out."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.memory.app import decision_lineage
from server.memory.app.decision_lineage import CascadeTally
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_sources
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

NS = "ns"
REMOVED = "e1#4:everyone"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _row(key: str, n: int, *, removed: bool = False, retired: bool = False) -> str:
    """The extractor's decision `key` of `NS` with the id `_id(n)`, tombstoned by the
    cascade when `retired`, carrying the removal entry `REMOVED` when `removed`."""
    entries = f"['{REMOVED}']" if removed else "[]"
    tombstoned = "'2026-01-02 00:00:00'" if retired else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, status, reach_removed, tombstoned_at, "
        "created_at, updated_at) "
        f"VALUES ('o', '{NS}', '{EXTRACTOR_AGENT}', '-', '-', '{key}', '{_id(n)}', "
        f"'decision', '\"Decided.\"', 3, 'active', {entries}, {tombstoned}, "
        "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
    )


def _edge(key: str, n: int, uri: str, state: str, *, source: str = "calls") -> str:
    """An edge of the decision `key` with the id `_id(n)` to `uri` in `NS`, of the source
    `source`, in `state`; a `deleted` edge names no address, as the purge leaves it."""
    address = "" if state == "deleted" else uri
    return (
        "INSERT INTO loom.decision_sources (org, namespace, agent, user_id, session_id, "
        "memory_key, doc_namespace, source_uri, memory_id, source_name, origin, item_type, "
        f"state, version) VALUES ('o', '{NS}', '{EXTRACTOR_AGENT}', '-', '-', '{key}', "
        f"'{NS}', '{address}', '{_id(n)}', '{source}', 'document', 'other_document', "
        f"'{state}', 7)"
    )


# What every caller of `NS` is served: a decision the cascade retired and one it kept,
# each of the source `calls`, and one of `decks` it kept.
_SERVED = (
    _row("decision:retired", 1, retired=True),
    _edge("decision:retired", 1, "a.md", "retired"),
    _row("decision:kept", 2),
    _edge("decision:kept", 2, "b.md", "kept"),
    _row("decision:deck", 3),
    _edge("decision:deck", 3, "c.md", "kept", source="decks"),
)
# Edges whose decision has no row: a purged decision's, and an earlier incarnation's at
# the retired decision's key.
_ROWLESS = (
    _edge("decision:purged", 4, "d.md", "deleted"),
    _edge("decision:retired", 5, "e.md", "retired"),
)
# A decision the cascade retired whose row carries `REMOVED`, with its edge.
_HIDDEN_ROW = _row("decision:hidden", 6, removed=True, retired=True)
_HIDDEN_EDGE = _edge("decision:hidden", 6, "f.md", "retired")


class _World:
    """One request's stores: the rows of `setup` on clickhouse-local, a caller who reads
    `NS` and holds `REMOVED` only when `holds`, and an org that may hold a labelled row
    unless `labelled_org` is False. `calls` lists each label scope load and each statement
    with its parameters and whether the request held its store figures back when it was
    asked."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *setup: str,
        holds: bool = False,
        labelled_org: bool = True,
    ) -> None:
        self.calls: list[tuple[Any, ...]] = []
        world = self

        class _Recorded(LocalCH):
            async def query_all(
                self, sql: str, params: dict[str, Any] | None = None, **kw: Any
            ) -> Any:
                held = request_work.store_parts_withheld()
                world.calls.append(("statement", sql, dict(params or {}), held))
                return await super().query_all(sql, params, **kw)

        ch = _Recorded(ddl("decision_sources"), ddl("memory"), *setup)

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            self.calls.append(("label_scope", targets))
            unheld = {} if holds else {t: (REMOVED,) for t in targets or ()}
            return LabelScope(targets=targets, unheld=unheld)

        async def possible(org: str) -> bool:
            return labelled_org

        monkeypatch.setattr(decision_sources, "_default_client", lambda: ch)
        monkeypatch.setattr(label_scope, "_loader", load)
        monkeypatch.setattr(label_scope, "_labels_possible", possible)


Seen = tuple[Any, list[tuple[Any, ...]], bool]


async def _seen(world: _World, call: Any) -> Seen:
    """What one request running `call` answers, the scope loads and statements it makes,
    and whether it holds its store figures back."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        got = await call
    return got, world.calls, work.store_parts_withheld


def _held_at_statements(seen: Seen) -> set[bool]:
    return {c[-1] for c in seen[1] if c[0] == "statement"}


# The hidden decision with its row, with no row, and not there at all.
_WORLDS = (
    (*_SERVED, *_ROWLESS, _HIDDEN_ROW, _HIDDEN_EDGE),
    (*_SERVED, *_ROWLESS, _HIDDEN_EDGE),
    (*_SERVED, *_ROWLESS),
)


async def test_the_namespace_cascade_counts_no_edge_of_a_decision_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the hidden decision's edge counts as retired (`retired=2`), when an edge
    with no decision row counts for a caller whose scope leaves rows of the namespace out
    (`deleted=1`, `retired=3`), when the statements differ by the hidden row, or when the
    figures are not held before the count."""
    seen = []
    for setup in _WORLDS:
        world = _World(monkeypatch, *setup)
        seen.append(await _seen(world, decision_lineage.cascade_counts("o", NS)))
    there = seen[0]
    assert there[0] == CascadeTally(retired=1, deleted=0, kept=2)
    assert (there[2], _held_at_statements(there)) == (True, {True})
    assert there[1][0] == ("label_scope", (NS,))
    assert seen[1] == there and seen[2] == there


async def test_a_sources_cascade_counts_no_edge_of_a_decision_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`knowledge.source.inspect`'s count of one source and `knowledge.source.list`'s of
    several: fails when the hidden decision's edge counts for `calls`, or a rowless one
    does, or the statements or the hold differ by the hidden row."""
    one, several = [], []
    for setup in _WORLDS:
        world = _World(monkeypatch, *setup)
        one.append(await _seen(world, decision_lineage.cascade_by_source("o", NS, "calls")))
    for setup in _WORLDS:
        world = _World(monkeypatch, *setup)
        call = decision_lineage.cascade_by_sources("o", NS, ["calls", "decks", "notes"])
        several.append(await _seen(world, call))
    assert one[0][0] == CascadeTally(retired=1, kept=1)
    assert several[0][0] == {
        "calls": CascadeTally(retired=1, kept=1),
        "decks": CascadeTally(kept=1),
        "notes": CascadeTally(),
    }
    for seen in (one, several):
        assert (seen[0][2], _held_at_statements(seen[0])) == (True, {True})
        assert seen[1] == seen[0] and seen[2] == seen[0]


async def test_a_caller_who_holds_the_entry_counts_every_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller whose scope leaves no row of the namespace out counts every edge, those
    with no decision row included, as every reader did before labels: the hidden
    decision's, the purged one's and the earlier incarnation's. The org may hold a
    labelled row, so the figures are still held."""
    world = _World(monkeypatch, *_SERVED, *_ROWLESS, _HIDDEN_ROW, _HIDDEN_EDGE, holds=True)
    got = await _seen(world, decision_lineage.cascade_counts("o", NS))
    assert got[0] == CascadeTally(retired=3, deleted=1, kept=2)
    assert (got[2], _held_at_statements(got)) == (True, {True})
    world = _World(monkeypatch, *_SERVED, *_ROWLESS, _HIDDEN_ROW, _HIDDEN_EDGE, holds=True)
    call = decision_lineage.cascade_by_sources("o", NS, ["calls", "decks"])
    got = await _seen(world, call)
    assert got[0] == {
        "calls": CascadeTally(retired=3, deleted=1, kept=1),
        "decks": CascadeTally(kept=1),
    }


async def test_a_count_in_an_org_that_holds_no_labelled_row_keeps_its_store_figures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no removal entry and no label set in the org, every reader reads every row
    and the counts keep their figures. Fails when the hold is set whatever the scope and
    the org."""
    for call in (
        decision_lineage.cascade_counts("o", NS),
        decision_lineage.cascade_by_source("o", NS, "calls"),
        decision_lineage.cascade_by_sources("o", NS, ["calls"]),
        decision_lineage.source_decisions("o", NS, "calls"),
    ):
        world = _World(monkeypatch, *_SERVED, holds=True, labelled_org=False)
        got = await _seen(world, call)
        assert (got[2], _held_at_statements(got)) == (False, {False})


async def test_a_sources_live_decisions_hold_the_store_figures_before_their_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`knowledge.source.inspect`'s and a consolidation's `decisions` read the decision
    rows under the caller's condition (`source_decisions`), which leaves a hidden row out
    after reading it: a live decision of `calls` whose row carries `REMOVED`, or no such
    decision, answer the same, and the figures are held before the read. Fails when the
    read holds nothing back (`{False}`)."""
    hidden = (_row("decision:live", 7, removed=True), _edge("decision:live", 7, "g.md", "live"))
    seen = []
    for setup in ((*_SERVED, *hidden), _SERVED):
        world = _World(monkeypatch, *setup)
        seen.append(await _seen(world, decision_lineage.source_decisions("o", NS, "calls")))
    assert (seen[0][0], seen[0][2], _held_at_statements(seen[0])) == (
        decision_lineage.SourceTally(),
        True,
        {True},
    )
    assert seen[1] == seen[0]
