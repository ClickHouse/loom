"""The decision cascade's counts (`decision_sources.cascade_counts` and `cascade_by_sources`),
which the namespace report's `cascade` and `knowledge.source.list`'s and
`knowledge.source.inspect`'s `cascade` show, count an edge in an org that may hold a
labelled row only where the caller's label condition admits the head of its decision. A
decision a move stored in a shadow set the caller does not read (the move leaves a plain
tombstone under the namespace, which admits nothing), one whose head carries a removal the
caller does not hold, and an earlier incarnation's edge count nowhere. A purged decision,
whose row is gone, counts by the label its purge recorded on its edge (`purged_label`):
for a reader whose condition admits that label, and for no reader while it is not known.
The request's `Server-Timing` and ledger figures are those of a namespace without the
hidden decisions. In an org that holds no labelled row no reader is left out of a row,
and every edge counts as stored, with the figures kept. The edge store's other reads that
judge decisions by the label condition (`source_decisions`, behind
`knowledge.source.inspect`'s `decisions`, and `kept_edges`) hold the figures back too.

Real SQL over clickhouse-local (schema.sql); each statement folds the rows it read into
the request, as the client folds a response's summary.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.app import inspect as knowledge_inspect
from server.memory.app import decision_lineage
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, PurgedLabel
from server.memory.store import decision_sources as store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "docs"
SHADOW = shadow_of(NS)
LAPSED = "r#0:default_label"
# The caller reads the shadow's set 1 and does not hold the namespace's lapsed removal.
CALLER = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (LAPSED,)})


@dataclasses.dataclass(frozen=True)
class _Decision:
    """A mined decision: its edge's state and source, and its head (`stored` None for a
    purged decision, whose row is gone; SHADOW for one a move stored there, which leaves
    the namespace's version tombstoned with `SUPERSEDED_TRACE`). `head_id` names the id of
    a later incarnation the key's head holds, which makes the edge an earlier one's."""

    key: str
    memory_id: str
    state: str
    source: str
    stored: str | None = NS
    label_set_id: int = 0
    removed: tuple[str, ...] = ()
    tombstoned: bool = False
    head_id: str | None = None
    label: PurgedLabel | None = None


SERVED = (
    _Decision("decision:retired", "00000000-0000-0000-0000-0000000000a1", "retired", "calls",
              tombstoned=True),
    _Decision("decision:kept", "00000000-0000-0000-0000-0000000000a2", "kept", "calls"),
    _Decision("decision:mine", "00000000-0000-0000-0000-0000000000a3", "retired", "calls",
              stored=SHADOW, label_set_id=1, tombstoned=True),
    _Decision("decision:live", "00000000-0000-0000-0000-0000000000a4", "live", "calls"),
    # An earlier incarnation's edge: the key was mined again under another id.
    _Decision("decision:again", "00000000-0000-0000-0000-0000000000a5", "retired", "calls",
              head_id="00000000-0000-0000-0000-0000000000a6"),
    # A purged decision whose plain head every reader of the namespace was served.
    _Decision("decision:gone", "00000000-0000-0000-0000-0000000000a7", "deleted", "calls",
              stored=None, label=(NS, ())),
)  # fmt: skip
HIDDEN = (
    _Decision("decision:shadowed", "00000000-0000-0000-0000-0000000000b1", "kept", "decks",
              stored=SHADOW, label_set_id=2),
    _Decision("decision:removed", "00000000-0000-0000-0000-0000000000b2", "retired", "calls",
              removed=(LAPSED,), tombstoned=True),
    # Purged with no label known (an older build's purge), with a removal the caller does
    # not hold, and an edge a move brought from another namespace, whose label names it.
    _Decision("decision:purged", "00000000-0000-0000-0000-0000000000b3", "deleted", "calls",
              stored=None),
    _Decision("decision:purged-removed", "00000000-0000-0000-0000-0000000000b5", "deleted",
              "calls", stored=None, label=(NS, (LAPSED,))),
    _Decision("decision:purged-elsewhere", "00000000-0000-0000-0000-0000000000b6", "deleted",
              "decks", stored=None, label=("other", ())),
    _Decision("decision:unread", "00000000-0000-0000-0000-0000000000b4", "live", "calls",
              stored=SHADOW, label_set_id=2),
)  # fmt: skip


class _CountedCH(KeptCH):
    """clickhouse-local whose every read folds the rows it read into the request's bag."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        read = self.rows_read(sql, params)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        return rows


def _edge(d: _Decision) -> LineageEdge:
    return LineageEdge(
        org=ORG,
        key=(NS, EXTRACTOR_AGENT, "-", "-", d.key),
        doc_namespace=NS,
        source_uri="" if d.state == "deleted" else f"{d.key}.md",
        memory_id=d.memory_id,
        source_name=d.source,
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=d.state,
        cause="deleted",
        kept_by="pinned" if d.state == "kept" else "",
        pass_id="",
        doc_user_id="",
        version=1,
    )


async def _head(ch: _CountedCH, d: _Decision, namespace: str, version: int, **over: Any) -> None:
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": d.key,
        "memory_id": d.head_id or d.memory_id,
        "memory_type": "decision",
        "value": "x",
        "version": version,
        "status": "active",
        "tombstoned_at": "2026-01-02 00:00:00" if d.tombstoned else None,
        "source_trace": "",
        "label_set_id": d.label_set_id,
        "input_namespaces": [NS] if d.label_set_id else [],
        "reach_removed": list(d.removed),
    }
    await ch.insert("loom.memory", [row | over])


async def _world(tmp_path: Path, decisions: tuple[_Decision, ...]) -> _CountedCH:
    ch = _CountedCH(tmp_path, ddl("decision_sources"), ddl("memory"))
    for d in decisions:
        # As named fields: the local insert infers a JSON array as an array.
        label = {"namespace": d.label[0], "reach_removed": d.label[1]} if d.label else None
        label = {"purged_label": label} if label else {}
        await ch.insert(store.TABLE, [store._row(_edge(d), 1) | label])
        if d.stored == SHADOW:
            # The move: the namespace's plain version, then its tombstone at the same id,
            # beside the labelled row in the shadow.
            plain: dict[str, Any] = {
                "tombstoned_at": None,
                "label_set_id": 0,
                "input_namespaces": [],
            }
            await _head(ch, d, NS, 1, **plain)
            gone = {"tombstoned_at": "2026-01-01 00:00:00", "source_trace": SUPERSEDED_TRACE}
            await _head(ch, d, NS, 2, **(plain | gone))
        if d.stored is not None:
            await _head(ch, d, d.stored, 2)
    return ch


@pytest.fixture
def labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope, bool], None]:
    """Install the caller's scope over the targets asked and the org's label check."""

    def install(scope: LabelScope, possible: bool) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(scope, targets=targets)

        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_loader", load)
        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


Read = Callable[[], Awaitable[Any]]
READS: dict[str, Read] = {
    "namespace report": lambda: knowledge_inspect._cascade(ORG, NS),
    "source inspect": lambda: decision_lineage.cascade_by_source(ORG, NS, "calls"),
    "source list": lambda: decision_lineage.cascade_by_sources(ORG, NS, ["calls", "decks"]),
}


async def _kept_keys() -> list[str]:
    return [e.key[4] for e in await store.kept_edges(ORG, NS, 20)]


# The edge store's other reads under the label condition, and what each answers of the
# decisions served.
JUDGED: dict[str, tuple[Read, Any]] = {
    "source decisions": (
        lambda: decision_lineage.source_decisions(ORG, NS, "calls"),
        decision_lineage.SourceTally(unfrozen=1),
    ),
    "kept edges": (_kept_keys, ["decision:kept"]),
}


async def _figures(read: Read) -> tuple[Any, str, dict[str, str]]:
    """The answer of `read` in its own HTTP request, its `Server-Timing` and the store
    figures of its ledger row."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger


async def _in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: str, read: Read) -> Any:
    ch = await _world(tmp_path / world, SERVED + (HIDDEN if world == "hidden" else ()))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    return await _figures(read)


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_decision_the_caller_is_not_served_counts_nowhere_and_moves_no_figure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when an edge of a decision a move stored in a shadow set the caller does not
    read, of one whose head carries a removal the caller does not hold, of a purged one
    whose label is not known, carries such a removal or names another namespace, or an
    earlier incarnation's is counted, when a purged decision of a plain head goes
    uncounted, or when the request keeps its store figures, which grow with those rows:
    the answer, `Server-Timing` and the ledger row are the same with and without them."""
    labels(CALLER, True)
    alone = await _in(tmp_path, monkeypatch, "alone", READS[name])
    beside = await _in(tmp_path, monkeypatch, "hidden", READS[name])
    assert beside == alone
    assert alone[1:] == ("app;dur=5", {})
    assert alone[0] == _judged(name, retired=2, deleted=1, kept=1)


def _judged(name: str, *, retired: int, deleted: int, kept: int, decks: int = 0) -> Any:
    """What `name` answers where the counts judge each decision by its head or the label
    its purge recorded: `decks` its kept decisions, none of them purged that counts."""
    calls = decision_lineage.CascadeTally(retired=retired, deleted=deleted, kept=kept)
    if name == "namespace report":
        return CascadeCounts(retired=retired, deleted=deleted, kept=kept + decks)
    if name == "source inspect":
        return calls
    return {"calls": calls, "decks": decision_lineage.CascadeTally(kept=decks)}


@pytest.mark.parametrize("name", sorted(JUDGED))
async def test_the_other_judged_reads_hold_their_figures_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when a read that judges the decisions' heads by the label condition after
    their merge keeps the request's store figures, which grow with a head the caller is
    not served."""
    labels(CALLER, True)
    read, served = JUDGED[name]
    alone = await _in(tmp_path, monkeypatch, "alone", read)
    beside = await _in(tmp_path, monkeypatch, "hidden", read)
    assert beside == alone == (served, "app;dur=5", {})


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_reader_of_the_set_counts_its_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when the head of a decision stored in a shadow set the caller reads, or one
    whose removal the caller holds, does not admit its edge, or the recorded label of a
    purged one carrying that removal does not. A purged decision whose label is not known,
    or names another namespace, and an earlier incarnation's edge count for this reader
    neither."""
    labels(LabelScope(targets=(NS,), shadows={SHADOW: (1, 2)}), True)
    answer, timing, _ = await _in(tmp_path, monkeypatch, "hidden", READS[name])
    assert answer == _judged(name, retired=3, deleted=2, kept=1, decks=1)
    assert timing == "app;dur=5"


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_plain_reader_where_labels_may_be_counts_the_namespace_s_own_heads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when a caller whose condition reads no label column, in an org that may hold
    a labelled row, counts as stored: a decision moved into the shadow counts for it by
    the plain tombstone its move left, and a purged one whose label is not known as a
    count. It reads the namespace's own heads and recorded labels, those carrying a
    removal included, as no removal lapsed for it, and holds its figures back."""
    labels(LabelScope(targets=(NS,)), True)
    answer, timing, ledger = await _in(tmp_path, monkeypatch, "hidden", READS[name])
    assert answer == _judged(name, retired=2, deleted=2, kept=1)
    assert (timing, ledger) == ("app;dur=5", {})


@pytest.mark.parametrize("name", sorted(READS))
async def test_an_org_that_holds_no_labelled_row_counts_every_edge_and_keeps_its_figures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
    name: str,
) -> None:
    """Fails when the counts of an org whose every reader reads every row leave an edge
    out, a purged decision's or an earlier incarnation's included, or when its request
    loses its store figures."""
    labels(LabelScope(targets=(NS,)), False)
    world = tuple(
        d
        for d in SERVED + HIDDEN
        if d.stored != SHADOW and not d.removed and not (d.label and d.label[1])
    )
    ch = await _world(tmp_path, world)
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    answer, timing, ledger = await _figures(READS[name])
    counts = {
        "namespace report": CascadeCounts(retired=2, deleted=3, kept=1),
        "source inspect": decision_lineage.CascadeTally(retired=2, deleted=2, kept=1),
        "source list": {
            "calls": decision_lineage.CascadeTally(retired=2, deleted=2, kept=1),
            "decks": decision_lineage.CascadeTally(deleted=1),
        },
    }
    assert answer == counts[name]
    assert "ch;" in timing and ledger["out_ch_statements"] == "1"


async def _labels_of(ch: _CountedCH) -> dict[tuple[str, str], tuple[str, str, list[str], int]]:
    """(key, address) → (state, recorded name, recorded removals, version) of each edge."""
    rows = await ch.query_all(
        "SELECT memory_key, source_uri, state, purged_label.namespace AS name,"
        " purged_label.reach_removed AS removed, version FROM loom.decision_sources FINAL"
    )
    return {
        (r["memory_key"], r["source_uri"]): (
            r["state"],
            r["name"],
            list(r["removed"]),
            int(r["version"]),
        )
        for r in rows
    }


async def test_a_purge_s_deleted_edge_counts_by_the_label_it_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    labels: Callable[[LabelScope, bool], None],
) -> None:
    """Fails when the label a purge records of each head is not written on the edges of the
    head's own id (an earlier incarnation's edge, and a deleted one, keep no label), when a
    second recording over the same heads writes again, when the purge's `deleted` edge does
    not keep the label recorded or another writer's `deleted` edge (a move's) does, or when
    the counts do not take that edge by the label for the reader whose condition admits it
    and leave it out for the one whose does not."""
    plain = _Decision("decision:plain", "00000000-0000-0000-0000-0000000000c1", "live", "calls")
    removed = _Decision("decision:removed", "00000000-0000-0000-0000-0000000000c2", "live",
                        "calls", removed=(LAPSED,))  # fmt: skip
    moved = _Decision("decision:moved", "00000000-0000-0000-0000-0000000000c3", "live", "calls")
    gone = _Decision("decision:gone", "00000000-0000-0000-0000-0000000000c4", "deleted", "calls",
                     stored=None)  # fmt: skip
    ch = await _world(tmp_path, (plain, removed, moved, gone))
    earlier = dataclasses.replace(
        _edge(plain), source_uri="old.md", memory_id="00000000-0000-0000-0000-0000000000c0"
    )
    await ch.insert(store.TABLE, [store._row(earlier, 1)])
    heads = {
        _edge(plain).key: (plain.memory_id, (NS, ())),
        _edge(removed).key: (removed.memory_id, (NS, (LAPSED,))),
        _edge(moved).key: (moved.memory_id, (NS, ())),
        _edge(gone).key: (gone.memory_id, (NS, ())),
    }
    await store.record_purged_labels(ORG, heads, ch=ch)
    recorded = await _labels_of(ch)
    assert recorded == {
        ("decision:plain", "decision:plain.md"): ("live", NS, [], 2),
        ("decision:plain", "old.md"): ("live", "", [], 1),
        ("decision:removed", "decision:removed.md"): ("live", NS, [LAPSED], 2),
        ("decision:moved", "decision:moved.md"): ("live", NS, [], 2),
        ("decision:gone", ""): ("deleted", "", [], 1),
    }
    await store.record_purged_labels(ORG, heads, ch=ch)
    assert await _labels_of(ch) == recorded

    keys = [_edge(d).key for d in (plain, removed, moved)]
    edges = await store.edges_of_decisions(ORG, keys, ch=ch)
    purged = [e for d in (plain, removed) for e in edges[_edge(d).key] if e.source_uri != "old.md"]
    assert await store.set_edge_state(
        purged, state="deleted", cause="deleted", recorded_label=True, ch=ch
    ) == 2  # fmt: skip
    assert await store.set_edge_state(edges[_edge(moved).key], state="deleted", ch=ch) == 1
    deleted = {k: v[:3] for k, v in (await _labels_of(ch)).items() if v[0] == "deleted"}
    assert deleted == {
        ("decision:plain", ""): ("deleted", NS, []),
        ("decision:removed", ""): ("deleted", NS, [LAPSED]),
        ("decision:moved", ""): ("deleted", "", []),
        ("decision:gone", ""): ("deleted", "", []),
    }

    monkeypatch.setattr(store, "_default_client", lambda: ch)
    labels(CALLER, True)
    assert (await decision_lineage.cascade_counts(ORG, NS)).deleted == 1
    labels(LabelScope(targets=(NS,)), True)
    assert (await decision_lineage.cascade_counts(ORG, NS)).deleted == 2
    labels(LabelScope(targets=(NS,)), False)
    assert (await decision_lineage.cascade_counts(ORG, NS)).deleted == 4


async def _deleted_labels(ch: _CountedCH) -> dict[str, tuple[str, list[str]]]:
    """document namespace → (recorded name, recorded removals) of each address-less row."""
    rows = await ch.query_all(
        "SELECT doc_namespace, purged_label.namespace AS name,"
        " purged_label.reach_removed AS removed FROM loom.decision_sources FINAL"
        " WHERE state = 'deleted'"
    )
    return {r["doc_namespace"]: (r["name"], list(r["removed"])) for r in rows}


async def test_a_purge_s_deleted_row_keeps_one_label_whatever_its_edges_versions(
    tmp_path: Path,
) -> None:
    """Fails when the address-less row a purge writes for a key and document namespace takes
    the label of whichever of its edges has the highest version: an edge of the decision's
    id written after the record, or an earlier incarnation's edge beside it, records none,
    and would leave the purged decision counted for no reader. The row keeps the label the
    key's edges of that id record; a document namespace only an earlier incarnation's edge
    cites records none."""
    a = _Decision("decision:a", "00000000-0000-0000-0000-0000000000e1", "live", "calls")
    earlier_id = "00000000-0000-0000-0000-0000000000e0"
    ch = await _world(tmp_path, (a,))
    key = _edge(a).key
    await store.record_purged_labels(ORG, {key: (a.memory_id, (NS, (LAPSED,)))}, ch=ch)
    # Written after the record, at higher versions, so they record no label: another edge
    # of the decision, and earlier incarnations' edges here and at another namespace.
    later = dataclasses.replace(_edge(a), source_uri="later.md")
    beside = dataclasses.replace(_edge(a), source_uri="old.md", memory_id=earlier_id)
    elsewhere = dataclasses.replace(beside, doc_namespace="old-docs")
    rows = [store._row(later, 10), store._row(beside, 12), store._row(elsewhere, 12)]
    await ch.insert(store.TABLE, rows)
    edges = (await store.edges_of_decisions(ORG, [key], ch=ch))[key]
    assert len(edges) == 4
    written = await store.set_edge_state(
        edges, state="deleted", cause="deleted", recorded_label=True, ch=ch
    )
    assert written == 4
    assert await _deleted_labels(ch) == {NS: (NS, [LAPSED]), "old-docs": ("", [])}


async def test_the_edge_rewrites_keep_a_recorded_label(tmp_path: Path) -> None:
    """Fails when a rewrite of an edge between a purge's record and its confirm drops the
    label recorded: a state change, a re-mine's rewrite, a fold, a pin, the erasure's
    lineage scrub stamp and a decision move's copy each keep it (the copy names the
    namespace it was recorded under, so it counts for no reader of the copy's)."""
    from server.erasure.store import steps_lineage
    from server.memory.store import decision_moves

    a = _Decision("decision:a", "00000000-0000-0000-0000-0000000000f1", "live", "calls")
    ch = await _world(tmp_path, (a,))
    key = _edge(a).key
    label = (NS, [LAPSED])
    await store.record_purged_labels(ORG, {key: (a.memory_id, (NS, (LAPSED,)))}, ch=ch)

    async def read() -> LineageEdge:
        (edge,) = (await store.edges_of_decisions(ORG, [key], ch=ch))[key]
        return edge

    async def recorded() -> tuple[str, list[str]]:
        (r,) = await ch.query_all(
            "SELECT purged_label.namespace AS name, purged_label.reach_removed AS removed"
            " FROM loom.decision_sources FINAL WHERE namespace = {ns:String}",
            {"ns": NS},
        )
        return (r["name"], list(r["removed"]))

    assert await store.set_edge_state([await read()], state="retired", cause="deleted", ch=ch)
    assert await recorded() == label
    edge = await read()
    remined = dataclasses.replace(edge, section="Elsewhere")
    assert not await store.rewrite_edges([(remined, edge.version)], ch=ch)
    assert await recorded() == label
    assert await store.pin_edges(ORG, [await read()], a.memory_id, ch=ch) == 1
    assert await recorded() == label
    assert await store.fold_edges(ORG, [await read()], ch=ch)
    assert await recorded() == label
    edge = await read()
    await steps_lineage._stamp_slice(ch, ORG, [(store.edge_key(edge), edge.version)], "", None)
    assert await recorded() == label and (await read()).cause == "erasure"
    # The local client answers no rows written, so the copy's own check reads it as cut.
    await decision_moves.copy_edges(
        ORG, key[4], from_namespace=NS, to_namespace="moved", to_key=key[4], scope="", ch=ch
    )
    (copy,) = await ch.query_all(
        "SELECT purged_label.namespace AS name, purged_label.reach_removed AS removed"
        " FROM loom.decision_sources FINAL WHERE namespace = 'moved'"
    )
    assert (copy["name"], list(copy["removed"])) == label


async def test_a_purge_s_recorded_removals_are_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom reconcile`'s read of the removal entries stored rows carry
    (`label_sets.carried_removals`) misses one a purge recorded of a purged decision's head:
    after a Postgres restore the summary would lack it, and the counts would admit the
    decision for every reader its removal leaves out."""
    from server.core import ch as core_ch
    from server.memory.store import label_sets

    other = "r#1:default_label"
    gone = _Decision("decision:gone", "00000000-0000-0000-0000-0000000000d1", "deleted", "calls",
                     stored=None, label=(NS, (LAPSED,)))  # fmt: skip
    plain = _Decision("decision:plain", "00000000-0000-0000-0000-0000000000d2", "deleted",
                      "calls", stored=None, label=(NS, ()))  # fmt: skip
    kept = _Decision("decision:kept", "00000000-0000-0000-0000-0000000000d3", "kept", "calls",
                     removed=(other,))  # fmt: skip
    ch = await _world(tmp_path, (gone, plain, kept))
    # Every other carrying table, empty; a vector codec refuses a local table.
    others = sorted(label_sets.CARRYING_TABLES - ch.tables)
    ch.create(*(ddl_less_vector_codec(t.removeprefix("loom.")) for t in others))
    monkeypatch.setattr(core_ch, "get_client", lambda: ch)
    assert await label_sets.carried_removals() == [(ORG, NS, LAPSED), (ORG, NS, other)]
