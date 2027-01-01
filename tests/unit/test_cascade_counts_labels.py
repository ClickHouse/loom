"""The cascade's counts of a namespace's decisions (`knowledge.inspect`'s `cascade`,
`knowledge.source.inspect`'s and `knowledge.source.list`'s `cascade`) on clickhouse-local
against the real tables count only the edges whose decision row the caller is served
(`decision_lineage.cascade_counts`, `cascade_by_source`, `cascade_by_sources`).

An edge of `loom.decision_sources` is served only with its decision, a `loom.memory` row
read under the caller's label scope (`label_scope.DERIVED_TABLES`), so counting one serves
it. Each case runs one request against worlds that differ by one decision: its row
carries a removal entry the caller does not hold, it has no row, a move stored it in a set
of the shadow the caller does not read, or it is not there at all. The answer, every
statement with what it was asked, the label scope loads and whether the request holds its
store figures back must be the same in each: the count reads the hidden row before the
condition leaves it out, so the scope and the org decide the hold before the first
counted statement (`request_work.withhold_store_parts_under`). A purged decision's
`deleted` edge counts by the label its purge recorded (`purged_label`). An edge whose
decision has no row (an earlier incarnation's) and a purged one whose label is not known
cannot be judged, so they count only for a caller whose scope leaves no row of the
namespace out."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import decision_lineage
from server.memory.app.decision_lineage import CascadeTally
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT, MOVED_CAUSE, PurgedLabel
from server.memory.store import decision_sources
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

NS = "ns"
SHADOW = shadow_of(NS)
REMOVED = "e1#4:everyone"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _row(
    key: str,
    n: int,
    *,
    removed: bool = False,
    retired: bool = False,
    moved: bool = False,
    label_set: int = 0,
) -> str:
    """The extractor's decision `key` of `NS` with the id `_id(n)`, tombstoned by the
    cascade when `retired`, carrying the removal entry `REMOVED` when `removed`. With
    `label_set`, its row in that set of the shadow; with `moved`, the tombstone a move
    into the shadow leaves under `NS` (`labels.SUPERSEDED_TRACE`)."""
    entries = f"['{REMOVED}']" if removed else "[]"
    tombstoned = "'2026-01-02 00:00:00'" if retired or moved else "NULL"
    name, inputs = (SHADOW, f"['{NS}']") if label_set else (NS, "[]")
    trace = SUPERSEDED_TRACE if moved else ""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, status, reach_removed, tombstoned_at, "
        "label_set_id, input_namespaces, source_trace, created_at, updated_at) "
        f"VALUES ('o', '{name}', '{EXTRACTOR_AGENT}', '-', '-', '{key}', '{_id(n)}', "
        f"'decision', '\"Decided.\"', 3, 'active', {entries}, {tombstoned}, {label_set}, "
        f"{inputs}, '{trace}', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
    )


def _edge(
    key: str,
    n: int,
    uri: str,
    state: str,
    *,
    source: str = "calls",
    label: PurgedLabel | None = None,
    cause: str = "",
) -> str:
    """An edge of the decision `key` with the id `_id(n)` to `uri` in `NS`, of the source
    `source`, in `state` with `cause`; a `deleted` edge names no address, as the purge
    leaves it, and records `label` (none known for None)."""
    address = "" if state == "deleted" else uri
    name, entries = label or ("", ())
    recorded = f"('{name}', [{', '.join(repr(e) for e in entries)}])"
    return (
        "INSERT INTO loom.decision_sources (org, namespace, agent, user_id, session_id, "
        "memory_key, doc_namespace, source_uri, memory_id, source_name, origin, item_type, "
        f"state, cause, version, purged_label) VALUES ('o', '{NS}', '{EXTRACTOR_AGENT}', "
        f"'-', '-', '{key}', '{NS}', '{address}', '{_id(n)}', '{source}', 'document', "
        f"'other_document', '{state}', '{cause}', 7, {recorded})"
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
# A kept decision a move stored in the shadow's set 2: the tombstone it left under `NS`, its
# row in the set, and its edge, which stays under `NS`.
_MOVED = (
    _row("decision:moved", 8, moved=True),
    _row("decision:moved", 8, label_set=2),
    _edge("decision:moved", 8, "h.md", "kept"),
)
# A decision a move stored in the shadow's set 2 whose tombstone under `NS` the memory
# retention window removed (each row goes by the window of its own name), with a kept and
# a retired edge.
_EXPIRED_TOMBSTONE = (
    _row("decision:expired", 14, label_set=2),
    _edge("decision:expired", 14, "j.md", "kept"),
    _edge("decision:expired", 14, "k.md", "retired"),
)
# Purged decisions whose `deleted` edge records the plain label of `NS`, one carrying
# `REMOVED`, and the key's other name, which a move's tombstone records.
_PURGED_PLAIN = _edge("decision:purged-plain", 9, "", "deleted", label=(NS, ()))
_PURGED_REMOVED = _edge("decision:purged-removed", 10, "", "deleted", label=(NS, (REMOVED,)))
_PURGED_MOVED = _edge("decision:purged-moved", 11, "", "deleted", label=(SHADOW, ()))
# A decision a labelled write stored in the shadow, whose purge is between its deletes and
# its confirm: its rows under both names are gone, and its kept and retired edges record the
# key's other name, which the purge's fence read off the tombstone the write left here.
_PURGING_MOVED = (
    _edge("decision:purging", 15, "l.md", "kept", label=(SHADOW, ())),
    _edge("decision:purging", 15, "m.md", "retired", label=(SHADOW, ())),
)
# A plain decision at the same point of its purge: its retired edge records the plain label.
_PURGING_PLAIN = _edge("decision:purging-plain", 16, "n.md", "retired", label=(NS, ()))
# A decision a move took to another namespace: the move's purge wrote its edge here
# `deleted` with the cause `moved`, recording the plain label of the head it read.
_LEFT_BY_A_MOVE = _edge("decision:left", 13, "", "deleted", label=(NS, ()), cause=MOVED_CAUSE)


class _World:
    """One request's stores: the rows of `setup` on clickhouse-local, a caller who reads
    `NS`, holds `REMOVED` only when `holds` and reads the shadow's label `sets`, and an org
    that may hold a labelled row unless `labelled_org` is False. `calls` lists each label
    scope load and each statement with its parameters and whether the request held its
    store figures back when it was asked."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *setup: str,
        holds: bool = False,
        labelled_org: bool = True,
        sets: tuple[int, ...] = (),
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
            shadows = {shadow_of(t): sets for t in targets or ()} if sets else {}
            return LabelScope(targets=targets, unheld=unheld, shadows=shadows)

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
    with no decision row included: the hidden decision's, the purged one's and the
    earlier incarnation's. The org may hold a labelled row, so the figures are still
    held."""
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
        decision_lineage.kept_edges("o", NS, 20),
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


async def test_a_caller_who_reads_every_row_of_the_namespace_counts_no_decision_moved_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move into the shadow leaves a plain tombstone under `NS`, and the decision's edges
    stay there: a caller whose scope leaves no row of `NS` out, and who does not read the
    set the move stored the row in, is served the tombstone alone. Fails when its edge
    counts as kept (`kept=3`), or when the statements or the hold differ by the moved
    decision. A caller who reads that set counts it."""
    seen = []
    for setup in ((*_SERVED, *_MOVED), _SERVED):
        world = _World(monkeypatch, *setup, holds=True)
        seen.append(await _seen(world, decision_lineage.cascade_counts("o", NS)))
    assert seen[0][0] == CascadeTally(retired=1, kept=2)
    assert (seen[0][2], _held_at_statements(seen[0])) == (True, {True})
    assert seen[1] == seen[0]
    world = _World(monkeypatch, *_SERVED, *_MOVED, holds=True, sets=(2,))
    got = await _seen(world, decision_lineage.cascade_counts("o", NS))
    assert got[0] == CascadeTally(retired=1, kept=3)
    world = _World(monkeypatch, *_SERVED, *_MOVED, sets=(2,))
    got = await _seen(world, decision_lineage.cascade_by_sources("o", NS, ["calls"]))
    assert got[0] == {"calls": CascadeTally(retired=1, kept=2)}


async def test_a_purged_decision_counts_by_the_label_its_purge_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purged decision has no row: its `deleted` edge counts where the caller's condition
    on `NS`'s own rows admits the label its purge recorded. Fails when a caller who lacks
    `REMOVED` counts the purge that recorded it, a purge whose label is not known or one
    that recorded the key's other name, when it misses the plainly labelled one, or when
    the statements or the hold differ by the purges it does not count. A caller who
    holds `REMOVED` also counts the purge whose label is not known, as every edge with no
    row, but not the one a move's tombstone recorded."""
    purged = (_PURGED_PLAIN, _PURGED_REMOVED, _PURGED_MOVED)
    seen = []
    for setup in ((*_SERVED, *_ROWLESS, *purged), (*_SERVED, *_ROWLESS, _PURGED_PLAIN)):
        world = _World(monkeypatch, *setup)
        seen.append(await _seen(world, decision_lineage.cascade_counts("o", NS)))
    assert seen[0][0] == CascadeTally(retired=1, deleted=1, kept=2)
    assert seen[1] == seen[0]
    world = _World(monkeypatch, *_SERVED, *_ROWLESS, *purged, holds=True)
    got = await _seen(world, decision_lineage.cascade_counts("o", NS))
    assert got[0] == CascadeTally(retired=2, deleted=3, kept=2)
    world = _World(monkeypatch, *_SERVED, *_ROWLESS, *purged, holds=True, labelled_org=False)
    got = await _seen(world, decision_lineage.cascade_counts("o", NS))
    assert got[0] == CascadeTally(retired=2, deleted=4, kept=2)


async def test_a_decision_whose_move_s_tombstone_expired_counts_for_no_reader_of_another_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retention window removed the tombstone a move left under `NS` while the row the
    move stored in the shadow's set 2 stays, so the decision has no row under `NS` at all.
    Fails when a caller who reads every row of `NS` but not that set counts its kept or
    retired edge as an edge with no row, or when the answer, the statements or the hold
    differ from a world without the decision. A reader of set 2 counts both."""
    seen = []
    for setup in ((*_SERVED, *_EXPIRED_TOMBSTONE), _SERVED):
        world = _World(monkeypatch, *setup, holds=True)
        seen.append(await _seen(world, decision_lineage.cascade_counts("o", NS)))
    assert seen[0][0] == CascadeTally(retired=1, deleted=0, kept=2)
    assert seen[0][2] and _held_at_statements(seen[0]) == {True}
    assert seen[1] == seen[0]
    world = _World(monkeypatch, *_SERVED, *_EXPIRED_TOMBSTONE, holds=True, sets=(2,))
    got = await _seen(world, decision_lineage.cascade_counts("o", NS))
    assert got[0] == CascadeTally(retired=2, deleted=0, kept=3)


@pytest.mark.parametrize(
    ("holds", "labelled_org"),
    [(False, True), (True, True), (True, False)],
    ids=["lacks the removal", "reads every row", "org with no labelled row"],
)
async def test_a_decision_a_move_took_elsewhere_counts_as_deleted_for_no_caller(
    monkeypatch: pytest.MonkeyPatch, holds: bool, labelled_org: bool
) -> None:
    """A decision move purges the decision's rows in the namespace it left and writes its
    edges there `deleted` with the cause `moved` (`MOVED_CAUSE`): the decision
    lives on where the move took it, so it was not deleted for good. Fails when a caller
    counts that edge, in the namespace's count or a source's: one whose scope leaves rows
    out, one who reads every row in an org that may hold a labelled row, or one in an org
    that holds none."""

    async def counts() -> tuple[CascadeTally, dict[str, CascadeTally]]:
        return (
            await decision_lineage.cascade_counts("o", NS),
            await decision_lineage.cascade_by_sources("o", NS, ["calls"]),
        )

    seen = []
    for setup in ((*_SERVED, _PURGED_PLAIN, _LEFT_BY_A_MOVE), (*_SERVED, _PURGED_PLAIN)):
        world = _World(monkeypatch, *setup, holds=holds, labelled_org=labelled_org)
        seen.append(await _seen(world, counts()))
    assert seen[0][0] == (
        CascadeTally(retired=1, deleted=1, kept=2),
        {"calls": CascadeTally(retired=1, deleted=1, kept=1)},
    )
    assert seen[1] == seen[0]


async def test_the_kept_edges_hold_the_store_figures_before_their_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The curator's citing check lists the kept edges of decisions whose row the caller
    is served (`decision_lineage.kept_edges`), read under the caller's condition, which
    leaves a hidden row out after reading it: a kept decision whose row carries `REMOVED`,
    or none, answer the same, and the figures are held before the read."""
    hidden = (_row("decision:kept-hidden", 12, removed=True),)
    hidden += (_edge("decision:kept-hidden", 12, "i.md", "kept"),)
    seen = []
    for setup in ((*_SERVED, *hidden), _SERVED):
        world = _World(monkeypatch, *setup)
        call = decision_lineage.kept_edges("o", NS, 20)
        got, calls, held = await _seen(world, call)
        seen.append((sorted(e.key[4] for e in got), calls, held))
    assert seen[0][0] == ["decision:deck", "decision:kept"]
    assert (seen[0][2], _held_at_statements(seen[0])) == (True, {True})
    assert seen[1] == seen[0]


async def test_a_decision_purged_from_the_shadow_counts_for_no_caller_before_its_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge took a decision's rows from the shadow, where a labelled write stored it, and
    its edges wait for the confirm, each recording the label the purge read before any
    delete: the key's other name. Fails when a caller whose scope leaves no row of `NS` out
    counts its kept or retired edge as an edge with no row (`kept=3`, `retired=2`), whether
    or not it reads the set the row was in, or when the statements or the hold differ from
    a world without the decision: its rows were never served to a reader of `NS`'s own
    rows, and its `deleted` edge will count for no caller. A plain decision at the same
    point of its purge still counts for that caller, as every edge with no row does."""
    seen = []
    for setup in ((*_SERVED, *_PURGING_MOVED), _SERVED):
        world = _World(monkeypatch, *setup, holds=True)
        seen.append(await _seen(world, decision_lineage.cascade_counts("o", NS)))
    assert seen[0][0] == CascadeTally(retired=1, kept=2)
    assert seen[0][2] and _held_at_statements(seen[0]) == {True}
    assert seen[1] == seen[0]
    world = _World(monkeypatch, *_SERVED, *_PURGING_MOVED, holds=True, sets=(2,))
    got = await _seen(world, decision_lineage.cascade_by_sources("o", NS, ["calls"]))
    assert got[0] == {"calls": CascadeTally(retired=1, kept=1)}
    world = _World(monkeypatch, *_SERVED, *_PURGING_MOVED, _PURGING_PLAIN, holds=True)
    got = await _seen(world, decision_lineage.cascade_counts("o", NS))
    assert got[0] == CascadeTally(retired=2, kept=2)
