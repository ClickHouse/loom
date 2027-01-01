"""The label a decision purge records of each purged decision (`purged_label`), which the
cascade's counts judge its `deleted` edge by once its rows are gone
(`decision_sources.record_purged_labels`, `set_edge_state(..., recorded_label=True)`).

The purge records the label of each head it reads inside its fence on the edges of its key, joined
with the label each edge records, so no record loosens a known label; it reads the edges back and
writes again those a rewrite took between its read and its write. Its confirming `deleted` write
keeps one label per key and document namespace: the labels the key's edges record, joined into the
one that admits a reader only where each of them does. Every other rewrite of an edge keeps the
label recorded, and `loom reconcile` reads the removal entries a recorded label carries.

Real SQL over clickhouse-local (schema.sql).
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import decision_lineage, decision_purge
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, PurgedLabel
from server.memory.store import decision_sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "docs"
SHADOW = shadow_of(NS)
LAPSED = "r#0:default_label"
# What a move's tombstone records (`lineage.purged_label`): the key's other name.
MOVED: PurgedLabel = (SHADOW, ())


def _unmarked(uncertain: bool) -> None:
    """The fence mark of a record that runs in no fence block."""


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _edge(
    key: str, n: int, uri: str, *, state: str = "live", doc_namespace: str = NS
) -> LineageEdge:
    """An edge of the extractor's decision `key` of `NS` with the id `_id(n)` to `uri`."""
    return LineageEdge(
        org=ORG,
        key=(NS, EXTRACTOR_AGENT, "-", "-", key),
        doc_namespace=doc_namespace,
        source_uri="" if state == "deleted" else uri,
        memory_id=_id(n),
        source_name="calls",
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause="deleted",
        kept_by="",
        pass_id="",
        doc_user_id="",
        version=1,
    )


def _stored(edge: LineageEdge, version: int = 1, label: PurgedLabel | None = None) -> dict:
    """`edge` as a row at `version`, recording `label` (the column's default for None)."""
    row: dict[str, Any] = store._row(edge, version)
    if label is not None:
        # As named fields: the local insert infers a JSON array as an array.
        row["purged_label"] = {"namespace": label[0], "reach_removed": list(label[1])}
    return row


async def _world(tmp_path: Path, *rows: dict) -> KeptCH:
    ch = KeptCH(tmp_path, ddl("decision_sources"), ddl("memory"))
    await ch.insert(store.TABLE, list(rows))
    return ch


async def _labels_of(ch: KeptCH) -> dict[tuple[str, str], tuple[str, PurgedLabel, int]]:
    """(key, address) → (state, recorded label, version) of each edge."""
    rows = await ch.query_all(
        "SELECT memory_key, source_uri, state, purged_label.namespace AS name,"
        " purged_label.reach_removed AS removed, version FROM loom.decision_sources FINAL"
    )
    return {
        (r["memory_key"], r["source_uri"]): (
            r["state"],
            (r["name"], tuple(r["removed"])),
            int(r["version"]),
        )
        for r in rows
    }


async def _deleted_labels(ch: KeptCH) -> dict[tuple[str, str], PurgedLabel]:
    """(key, document namespace) → the label its address-less row records."""
    rows = await ch.query_all(
        "SELECT memory_key, doc_namespace, purged_label.namespace AS name,"
        " purged_label.reach_removed AS removed FROM loom.decision_sources FINAL"
        " WHERE state = 'deleted'"
    )
    return {(r["memory_key"], r["doc_namespace"]): (r["name"], tuple(r["removed"])) for r in rows}


def _install(monkeypatch: pytest.MonkeyPatch, scope: LabelScope, possible: bool) -> None:
    """The caller's scope over the targets asked, and the org's label check."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(scope, targets=targets)

    async def check(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", check)


async def test_a_purge_records_each_head_s_label_and_its_deleted_edge_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the label a purge records of each head is not written on the edges of
    the head's own id (an earlier incarnation's edge, and a deleted one, keep no label),
    when a second recording over the same heads writes again, when the purge's `deleted`
    edge does not keep the label recorded or another writer's `deleted` edge does, or when
    the counts do not take that edge by the label: a caller who lacks `LAPSED` counts only
    the plain one, a caller who reads every row of the namespace every label of it and
    each one not known, and no caller the one a move's tombstone recorded."""
    plain = _edge("decision:plain", 1, "plain.md")
    earlier = dataclasses.replace(plain, source_uri="old.md", memory_id=_id(10))
    removed = _edge("decision:removed", 2, "removed.md")
    moved = _edge("decision:moved", 3, "moved.md")
    other = _edge("decision:other", 4, "other.md")
    gone = _edge("decision:gone", 5, "", state="deleted")
    ch = await _world(
        tmp_path, *(_stored(e) for e in (plain, earlier, removed, moved, other, gone))
    )
    heads = {
        plain.key: (plain.memory_id, (NS, ())),
        removed.key: (removed.memory_id, (NS, (LAPSED,))),
        moved.key: (moved.memory_id, MOVED),
        gone.key: (gone.memory_id, (NS, ())),
    }
    await store.record_purged_labels(ORG, heads, uncertain=_unmarked, ch=ch)
    recorded = await _labels_of(ch)
    assert recorded == {
        ("decision:plain", "plain.md"): ("live", (NS, ()), 2),
        ("decision:plain", "old.md"): ("live", ("", ()), 1),
        ("decision:removed", "removed.md"): ("live", (NS, (LAPSED,)), 2),
        ("decision:moved", "moved.md"): ("live", MOVED, 2),
        ("decision:other", "other.md"): ("live", ("", ()), 1),
        ("decision:gone", ""): ("deleted", ("", ()), 1),
    }
    await store.record_purged_labels(ORG, heads, uncertain=_unmarked, ch=ch)
    assert await _labels_of(ch) == recorded

    keys = [e.key for e in (plain, removed, moved)]
    edges = await store.edges_of_decisions(ORG, keys, ch=ch)
    purged = [e for es in edges.values() for e in es if e.source_uri != "old.md"]
    written = await store.set_edge_state(
        purged, state="deleted", cause="deleted", recorded_label=True, ch=ch
    )
    assert written == 3
    (left,) = (await store.edges_of_decisions(ORG, [other.key], ch=ch))[other.key]
    assert await store.set_edge_state([left], state="deleted", ch=ch) == 1
    assert await _deleted_labels(ch) == {
        ("decision:plain", NS): (NS, ()),
        ("decision:removed", NS): (NS, (LAPSED,)),
        ("decision:moved", NS): MOVED,
        ("decision:other", NS): ("", ()),
        ("decision:gone", NS): ("", ()),
    }

    monkeypatch.setattr(store, "_default_client", lambda: ch)
    _install(monkeypatch, LabelScope(targets=(NS,), unheld={NS: (LAPSED,)}), True)
    assert (await decision_lineage.cascade_counts(ORG, NS)).deleted == 1
    _install(monkeypatch, LabelScope(targets=(NS,)), True)
    assert (await decision_lineage.cascade_counts(ORG, NS)).deleted == 4
    _install(monkeypatch, LabelScope(targets=(NS,)), False)
    assert (await decision_lineage.cascade_counts(ORG, NS)).deleted == 5


async def test_a_record_never_loosens_a_known_label(tmp_path: Path) -> None:
    """Fails when a record writes a head's label over a known one that admits fewer
    readers, or the label not known of an earlier incarnation's edge over a known one: a
    later purge call of the key, whose head no longer shows what an earlier call's fence
    recorded, would widen the count. Each edge records its label joined with the one it
    takes: removal entries add up, the key's other name stays, an earlier incarnation's
    known label stays, and a label not known takes the head's."""
    removed = _edge("decision:removed", 1, "removed.md")
    moved = _edge("decision:moved", 2, "moved.md")
    earlier = dataclasses.replace(moved, source_uri="old.md", memory_id=_id(20))
    blank = _edge("decision:blank", 3, "blank.md")
    ch = await _world(
        tmp_path,
        _stored(removed, label=(NS, (LAPSED,))),
        _stored(moved, label=MOVED),
        _stored(earlier, label=(NS, ())),
        _stored(blank),
    )
    other = "r#1:default_label"
    heads = {
        removed.key: (removed.memory_id, (NS, (other,))),
        moved.key: (moved.memory_id, (NS, ())),
        blank.key: (blank.memory_id, (NS, (other,))),
    }
    await store.record_purged_labels(ORG, heads, uncertain=_unmarked, ch=ch)
    assert await _labels_of(ch) == {
        ("decision:removed", "removed.md"): ("live", (NS, (LAPSED, other)), 2),
        ("decision:moved", "moved.md"): ("live", MOVED, 1),
        ("decision:moved", "old.md"): ("live", (NS, ()), 1),
        ("decision:blank", "blank.md"): ("live", (NS, (other,)), 2),
    }


async def test_a_record_replaces_a_label_a_decision_move_copied_from_another_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision move's copy carries the label the purge of the namespace it left recorded
    on its edges, where that purge did not delete. Fails when this namespace's record joins
    that label, which names another namespace and wins the join: the decision's purge here
    would count for no caller, not even one who reads every row of `NS`. A label that names
    neither of the key's two names is replaced: the head's id takes the head's label, and an
    earlier incarnation's edge none."""
    copied = ("elsewhere", (LAPSED,))
    a = _edge("decision:a", 1, "a.md")
    earlier = dataclasses.replace(a, source_uri="old.md", memory_id=_id(10))
    ch = await _world(tmp_path, _stored(a, label=copied), _stored(earlier, label=copied))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    await store.record_purged_labels(
        ORG, {a.key: (a.memory_id, (NS, ()))}, uncertain=_unmarked, ch=ch
    )
    assert {address: label for address, (_, label, _) in (await _labels_of(ch)).items()} == {
        ("decision:a", "a.md"): (NS, ()),
        ("decision:a", "old.md"): ("", ()),
    }
    assert await _confirmed(ch, monkeypatch, a) == ((NS, ()), 1)


class _Racing(KeptCH):
    """clickhouse-local on which another writer rewrites the edge at `address` (a state
    change, which carries the label the edge records) between a label record's read and
    each of its first `times` writes."""

    def __init__(self, path: Path, *setup: str, address: str, times: int) -> None:
        super().__init__(path, *setup)
        self.address, self.times, self.records = address, times, 0

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if sql == store._RECORD_LABELS:
            self.records += 1
            if self.times:
                self.times -= 1
                key = params["keys"][0][:5] if params else ()
                edges = (await store.edges_of_decisions(ORG, [key], ch=self))[key]
                (edge,) = [e for e in edges if e.source_uri == self.address]
                await store.set_edge_state([edge], state="retired", cause="deleted", ch=self)
        return await super().execute(sql, params, **kw)


async def _raced(tmp_path: Path, times: int) -> tuple[_Racing, LineageEdge]:
    """A decision whose two edges record its plain label, and a store on which the edge
    `a.md` is rewritten before each of the next record's first `times` writes."""
    a = _edge("decision:a", 1, "a.md")
    b = dataclasses.replace(a, source_uri="b.md")
    ch = _Racing(tmp_path, ddl("decision_sources"), ddl("memory"), address="a.md", times=0)
    await ch.insert(store.TABLE, [_stored(a, 1, (NS, ())), _stored(b, 1, (NS, ()))])
    ch.times = times
    return ch, a


async def test_a_record_writes_again_an_edge_a_rewrite_took_from_it(tmp_path: Path) -> None:
    """The head moved into the shadow after the first record, so the purge records the
    move's label (inside its fence), while the cascade rewrites one edge between that
    record's read and its write, carrying the plain label forward. Fails when that edge
    keeps the plain label: the confirm would then join two labels of the decision, and
    a caller who reads every row of the namespace but not the shadow's set would count it.
    The edge is read back and written again from its new head."""
    ch, a = await _raced(tmp_path, times=1)
    await store.record_purged_labels(ORG, {a.key: (a.memory_id, MOVED)}, uncertain=_unmarked, ch=ch)
    assert ch.records == 2
    assert await _labels_of(ch) == {
        ("decision:a", "a.md"): ("retired", MOVED, 3),
        ("decision:a", "b.md"): ("live", MOVED, 2),
    }
    edges = (await store.edges_of_decisions(ORG, [a.key], ch=ch))[a.key]
    written = await store.set_edge_state(
        edges, state="deleted", cause="deleted", recorded_label=True, ch=ch
    )
    assert written == 2
    assert await _deleted_labels(ch) == {("decision:a", NS): MOVED}


async def test_a_record_that_rewrites_keep_taking_stops_the_purge(tmp_path: Path) -> None:
    """Fails when the record returns while an edge still records an earlier label, after
    a rewrite took each of its writes: the purge would go on to delete, and its confirm
    would count on that label. It raises once its writes run out, and the purge stops
    before its deletes."""
    ch, a = await _raced(tmp_path, times=store._RECORD_ROUNDS)
    mark = _Mark()
    with pytest.raises(PreconditionFailedError):
        await store.record_purged_labels(ORG, {a.key: (a.memory_id, MOVED)}, uncertain=mark, ch=ch)
    assert ch.records == store._RECORD_ROUNDS
    assert (await _labels_of(ch))[("decision:a", "a.md")][1] == (NS, ())
    assert mark.values == [True, False] * store._RECORD_ROUNDS


class _Mark:
    """A fence block's mark of a write whose outcome is unknown: the block leaves its
    stripes to expire when the mark stands as it ends, and releases them otherwise
    (`lease_writes.fenced_many`)."""

    def __init__(self) -> None:
        self.values: list[bool] = []

    def __call__(self, uncertain: bool) -> None:
        self.values.append(uncertain)

    @property
    def held(self) -> bool:
        return bool(self.values) and self.values[-1]


class _Failing(KeptCH):
    """clickhouse-local on which one step of a label record fails on the client: its write,
    once the server took it (the fence's deadline, a timeout, a closed connection), or its
    first or second label read (`step` "read 1", "read 2")."""

    def __init__(self, path: Path, *setup: str, step: str) -> None:
        super().__init__(path, *setup)
        self.step, self.reads = step, 0

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        written = await super().execute(sql, params, **kw)
        if sql == store._RECORD_LABELS and self.step == "write":
            raise BackendUnavailableError("the write was cut", operation="insert")
        return written

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if sql == store._DECISION_LABELS:
            self.reads += 1
            if self.step == f"read {self.reads}":
                raise BackendUnavailableError("the read failed", operation="select")
        return await super().query_all(sql, params, **kw)


@pytest.mark.parametrize(
    ("step", "held"),
    [("write", True), ("read 1", False), ("read 2", False)],
    ids=["a write cut after the server took it", "the label read", "the read back"],
)
async def test_a_record_holds_its_fence_only_while_a_cut_write_may_land(
    tmp_path: Path, step: str, held: bool
) -> None:
    """The purge passes the record its fence block's mark. Fails when a write cut on the
    client leaves the mark clear: the block would release its stripes while the server may
    still commit the write, so another purge call of the key could record a tighter label
    and read it back, and the cut write, landing later at the same version, would replace
    it. Fails too when a read that raises leaves the mark set, before any write or once
    every write returned: no write is in flight, and the block would leave every stripe of
    the namespace to expire, refusing its writes busy until then."""
    a = _edge("decision:a", 1, "a.md")
    ch = _Failing(tmp_path, ddl("decision_sources"), ddl("memory"), step=step)
    await ch.insert(store.TABLE, [_stored(a)])
    mark = _Mark()
    with pytest.raises(BackendUnavailableError):
        await store.record_purged_labels(
            ORG, {a.key: (a.memory_id, (NS, ()))}, uncertain=mark, ch=ch
        )
    assert mark.held is held


def _head(edge: LineageEdge, namespace: str = NS, **over: Any) -> Any:
    """`edge`'s decision row as the purge reads its head: a plain row under `namespace`."""
    row = {
        "memory_id": edge.memory_id,
        "tombstoned_at": None,
        "source_trace": "",
        "reach_removed": [],
        **over,
    }
    return SimpleNamespace(namespace=namespace, **row)


def _tombstone(edge: LineageEdge, namespace: str = NS) -> Any:
    """The tombstone a move left of `edge`'s decision under `namespace`: under `NS` a move
    into the shadow's, under the shadow's name a move back into `NS`'s."""
    return _head(
        edge,
        namespace,
        tombstoned_at=datetime(2026, 1, 2, tzinfo=UTC),
        source_trace=SUPERSEDED_TRACE,
    )


def _answering(monkeypatch: pytest.MonkeyPatch, found: dict[tuple[str, ...], Any]) -> None:
    """The purge's head reads answer `found` (identity → row) of the identities asked."""

    async def heads(identities: list[tuple[str, ...]], **_: Any) -> dict[tuple, Any]:
        return {i: found[i] for i in identities if i in found}

    monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", heads)


async def _purged_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[KeptCH, LineageEdge, tuple[str, ...]]:
    """A decision with two live edges recording no label, on a store the purge's
    statements reach, with its edge and its identity."""
    a = _edge("decision:k", 1, "a.md")
    b = dataclasses.replace(a, source_uri="b.md")
    ch = await _world(tmp_path, _stored(a), _stored(b))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    return ch, a, (ORG, *a.key)


# A caller who reads every row of `NS` but no set of the shadow, and one who lacks
# `LAPSED`, whose scope leaves rows out.
READS_EVERY_ROW = LabelScope(targets=(NS,))
LACKS_LAPSED = LabelScope(targets=(NS,), unheld={NS: (LAPSED,)})


async def _confirmed(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    edge: LineageEdge,
    scope: LabelScope = READS_EVERY_ROW,
) -> tuple[PurgedLabel, int]:
    """The purge's confirm over `edge`'s decision: the label its `deleted` row keeps, and
    the `deleted` count of a caller with `scope`, in an org that may hold a labelled
    row."""
    edges = (await store.edges_of_decisions(ORG, [edge.key], ch=ch))[edge.key]
    written = await store.set_edge_state(
        edges, state="deleted", cause="retention", recorded_label=True, ch=ch
    )
    assert written == len(edges)
    _install(monkeypatch, scope, True)
    (label,) = (await _deleted_labels(ch)).values()
    return label, (await decision_lineage.cascade_counts(ORG, NS)).deleted


async def test_a_purge_s_fence_records_a_move_s_label_over_the_plain_label_an_earlier_call_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier purge call's fence read the plain head and recorded its label, and its deletes
    failed after the record; the decision then moved into the shadow, which left the plain tombstone
    under `NS`. Fails when this call's fence, which reads the tombstone, keeps the plain label: its
    confirm would keep it, and a caller who reads every row of the namespace but not the shadow's
    set would count the decision. The key's other name joined with the plain label is the other
    name."""
    ch, a, ident = await _purged_world(tmp_path, monkeypatch)
    _answering(monkeypatch, {ident: _head(a)})
    await decision_purge._record_labels(ORG, [ident], _unmarked)  # the earlier call
    assert {label for _, label, _ in (await _labels_of(ch)).values()} == {(NS, ())}
    _answering(monkeypatch, {ident: _tombstone(a)})
    await decision_purge._record_labels(ORG, [ident], _unmarked)
    assert await _confirmed(ch, monkeypatch, a) == (MOVED, 0)


async def test_a_purge_records_the_label_of_a_row_the_retention_window_left_under_the_other_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory retention window takes each row by the window of its own name, so it may
    remove the tombstone a move left under `NS` while the row the move stored in the
    shadow stays. Fails when the purge, finding no head under `NS`, records nothing: its
    `deleted` row would record no label, which a caller who reads every row of `NS` but
    not the shadow's set counts. The purge reads the key under its other name, and that
    row's label names the shadow."""
    ch, a, ident = await _purged_world(tmp_path, monkeypatch)
    stored = _head(a, namespace=SHADOW)
    other = (ORG, SHADOW, *a.key[1:])
    _answering(monkeypatch, {other: stored})
    await decision_purge._record_labels(ORG, [ident], _unmarked)
    assert await _confirmed(ch, monkeypatch, a) == (MOVED, 0)


async def test_a_move_s_tombstone_under_the_other_name_records_nothing_over_a_recorded_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision moved from the shadow back into `NS`, which left a tombstone under the
    shadow's name, and its row there carries `LAPSED`. A purge call's fence records that
    label; the rows under `NS` are gone and the call does not confirm. The next call finds
    no head under `NS` and only the move's tombstone under the other name. Fails when that
    call records the tombstone's label, `NS` with no entry, over `LAPSED`'s: its confirm
    would keep it, and a caller who lacks `LAPSED` would count the decision. A move's
    tombstone under the other name stands for no head, and no record loosens a known
    label."""
    ch, a, ident = await _purged_world(tmp_path, monkeypatch)
    _answering(monkeypatch, {ident: _head(a, reach_removed=[LAPSED])})
    await decision_purge._record_labels(ORG, [ident], _unmarked)  # the first call, inside its fence
    _answering(monkeypatch, {(ORG, SHADOW, *a.key[1:]): _tombstone(a, SHADOW)})
    await decision_purge._record_labels(ORG, [ident], _unmarked)  # the next call, inside its fence
    assert await _confirmed(ch, monkeypatch, a, LACKS_LAPSED) == ((NS, (LAPSED,)), 0)


async def test_a_move_s_tombstone_the_retention_window_left_under_the_other_name_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision moved from the shadow back into `NS`, and its row there carries
    `LAPSED`. The memory retention window takes each row by the window of its own name, so
    it removed that row while the tombstone the move left under the shadow's name stays.
    Fails when the purge, finding no head under `NS`, records the tombstone's label, `NS`
    with no entry: a caller who lacks `LAPSED` would count the decision, which the label
    not known counts for no such caller."""
    ch, a, ident = await _purged_world(tmp_path, monkeypatch)
    _answering(monkeypatch, {(ORG, SHADOW, *a.key[1:]): _tombstone(a, SHADOW)})
    await decision_purge._record_labels(ORG, [ident], _unmarked)
    assert await _confirmed(ch, monkeypatch, a, LACKS_LAPSED) == (("", ()), 0)


@pytest.mark.parametrize("namespace", [NS, SHADOW], ids=["here", "under the other name"])
async def test_a_later_incarnation_leaves_the_label_an_earlier_call_s_fence_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    """A purge call's fence reads the tombstone a move into the shadow left and records
    the key's other name; its deletes take the rows under `NS` and it does not confirm. A
    later write stores the key again under a new id, here or in the shadow, and the next
    call's fence reads that head. Fails when that call records the label not known, as of
    an earlier incarnation's edge, over the other name: its confirm would keep it, and a
    caller who reads every row of `NS` but not the shadow's set would count the decision.
    No record loosens a known label."""
    ch, a, ident = await _purged_world(tmp_path, monkeypatch)
    _answering(monkeypatch, {ident: _tombstone(a)})
    await decision_purge._record_labels(ORG, [ident], _unmarked)  # the first call, inside its fence
    later = _head(a, namespace, memory_id=_id(2))
    _answering(monkeypatch, {(ORG, namespace, *a.key[1:]): later})
    await decision_purge._record_labels(ORG, [ident], _unmarked)  # the next call, inside its fence
    assert await _confirmed(ch, monkeypatch, a) == (MOVED, 0)


class _Sequential(KeptCH):
    """clickhouse-local that notes, at each label record's write, whether the statement
    reads with sequential consistency."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sequential: list[bool] = []

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if sql == store._RECORD_LABELS:
            self.sequential.append(sequential_reads_active())
        return await super().execute(sql, params, **kw)


async def test_a_record_s_write_reads_the_version_its_read_answered(tmp_path: Path) -> None:
    """The record's `INSERT ... SELECT` rewrites an edge from its stored head only at the
    version the record's read answered. Fails when the write runs without sequential
    consistency: on a replica behind the read it finds no head at that version, writes
    nothing, and after its writes run out stops a purge that met no rewrite."""
    a = _edge("decision:a", 1, "a.md")
    ch = _Sequential(tmp_path, ddl("decision_sources"), ddl("memory"))
    await ch.insert(store.TABLE, [_stored(a)])
    await store.record_purged_labels(
        ORG, {a.key: (a.memory_id, (NS, ()))}, uncertain=_unmarked, ch=ch
    )
    assert ch.sequential == [True]
    assert (await _labels_of(ch))[("decision:a", "a.md")][1] == (NS, ())


async def test_the_labels_of_one_decision_keep_the_one_that_admits_the_fewest(
    tmp_path: Path,
) -> None:
    """The edges of one decision may record two labels (a record whose rewrite was cut, an
    edge a copy brought): the `deleted` row keeps the one that admits a reader only where
    each does. Fails when it takes either label, or none: two sets of removals keep both
    sets, a plain label beside the move's keeps the move's, which no reader counts, and an
    edge whose label was lost (an older build's rewrite) leaves the other's."""
    removed_a = _edge("decision:entries", 1, "a.md")
    removed_b = dataclasses.replace(removed_a, source_uri="b.md")
    plain = _edge("decision:moved", 2, "a.md")
    moved = dataclasses.replace(plain, source_uri="b.md")
    known = _edge("decision:lost", 3, "a.md")
    lost = dataclasses.replace(known, source_uri="b.md")
    ch = await _world(
        tmp_path,
        _stored(removed_a, label=(NS, (LAPSED,))),
        _stored(removed_b, label=(NS, ("r#1:default_label",))),
        _stored(plain, label=(NS, ())),
        _stored(moved, label=MOVED),
        _stored(known, label=(NS, (LAPSED,))),
        _stored(lost),
    )
    keys = [e.key for e in (removed_a, plain, known)]
    edges = [e for es in (await store.edges_of_decisions(ORG, keys, ch=ch)).values() for e in es]
    written = await store.set_edge_state(
        edges, state="deleted", cause="deleted", recorded_label=True, ch=ch
    )
    assert written == 6
    assert await _deleted_labels(ch) == {
        ("decision:entries", NS): (NS, (LAPSED, "r#1:default_label")),
        ("decision:moved", NS): MOVED,
        ("decision:lost", NS): (NS, (LAPSED,)),
    }


async def test_a_purge_s_deleted_row_keeps_one_label_whatever_its_edges_versions(
    tmp_path: Path,
) -> None:
    """Fails when the address-less row a purge writes for a key and document namespace takes
    the label of whichever of its edges has the highest version: an edge of the decision's
    id written after the record, or an earlier incarnation's edge beside it, records none.
    The row keeps the label the key's edges of that id record; a document namespace only an
    earlier incarnation's edge cites records none."""
    a = _edge("decision:a", 1, "a.md")
    ch = await _world(tmp_path, _stored(a))
    await store.record_purged_labels(
        ORG, {a.key: (a.memory_id, (NS, (LAPSED,)))}, uncertain=_unmarked, ch=ch
    )
    # Written after the record, at higher versions, so they record no label: another edge
    # of the decision, and earlier incarnations' edges here and at another namespace.
    later = dataclasses.replace(a, source_uri="later.md")
    beside = dataclasses.replace(a, source_uri="old.md", memory_id=_id(10))
    elsewhere = dataclasses.replace(beside, doc_namespace="old-docs")
    await ch.insert(store.TABLE, [_stored(later, 10), _stored(beside, 12), _stored(elsewhere, 12)])
    edges = (await store.edges_of_decisions(ORG, [a.key], ch=ch))[a.key]
    assert len(edges) == 4
    written = await store.set_edge_state(
        edges, state="deleted", cause="deleted", recorded_label=True, ch=ch
    )
    assert written == 4
    assert await _deleted_labels(ch) == {
        ("decision:a", NS): (NS, (LAPSED,)),
        ("decision:a", "old-docs"): ("", ()),
    }


async def test_the_edge_rewrites_keep_a_recorded_label(tmp_path: Path) -> None:
    """Fails when a rewrite of an edge between a purge's record and its confirm drops the
    label recorded: a state change, a re-mine's rewrite, a fold, a pin, the erasure's
    lineage scrub stamp and a decision move's copy each keep it (the copy names the
    namespace it was recorded under, so it counts for no reader of the copy's)."""
    from server.erasure.store import steps_lineage
    from server.memory.store import decision_moves

    a = _edge("decision:a", 1, "a.md")
    ch = await _world(tmp_path, _stored(a))
    label = (NS, (LAPSED,))
    await store.record_purged_labels(ORG, {a.key: (a.memory_id, label)}, uncertain=_unmarked, ch=ch)

    async def read() -> LineageEdge:
        (edge,) = (await store.edges_of_decisions(ORG, [a.key], ch=ch))[a.key]
        return edge

    async def recorded(namespace: str = NS) -> PurgedLabel:
        (r,) = await ch.query_all(
            "SELECT purged_label.namespace AS name, purged_label.reach_removed AS removed"
            " FROM loom.decision_sources FINAL WHERE namespace = {ns:String}",
            {"ns": namespace},
        )
        return (r["name"], tuple(r["removed"]))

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
        ORG, a.key[4], from_namespace=NS, to_namespace="moved", to_key=a.key[4], scope="", ch=ch
    )
    assert await recorded("moved") == label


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
    gone = _edge("decision:gone", 1, "", state="deleted")
    plain = _edge("decision:plain", 2, "", state="deleted")
    kept = dataclasses.replace(_edge("decision:kept", 3, "kept.md"), state="kept")
    ch = await _world(
        tmp_path, _stored(gone, label=(NS, (LAPSED,))), _stored(plain, label=(NS, ()))
    )
    await ch.insert(
        "loom.memory",
        [
            {
                "org": ORG,
                "namespace": NS,
                "agent": EXTRACTOR_AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": "decision:kept",
                "memory_id": kept.memory_id,
                "memory_type": "decision",
                "value": "x",
                "version": 1,
                "status": "active",
                "reach_removed": [other],
            }
        ],
    )
    # Every other carrying table, empty; a vector codec refuses a local table.
    others = sorted(label_sets.CARRYING_TABLES - ch.tables)
    ch.create(*(ddl_less_vector_codec(t.removeprefix("loom.")) for t in others))
    monkeypatch.setattr(core_ch, "get_client", lambda: ch)
    assert await label_sets.carried_removals() == [(ORG, NS, LAPSED), (ORG, NS, other)]
