"""What a removal, or a restore, of documents would do to the decisions mined from them,
counted over the decisions and documents the caller is served: a decision row or a
document that carries a removal entry the caller does not hold counts as one with no row,
under either memory authority (`decision_lineage.removal_effects`,
`decision_lineage.restorable_counts`, `decision_lineage.restore_for_document`).

Each case runs one request against two worlds that differ by one row: in the first it
carries a removal entry the caller does not hold, in the second there is no such row. The
answer, the degradation notes, every store read and write with what it was asked (label
scope loads included) and whether the request holds its store figures back must be the
same in both: the reads at keys and addresses read a hidden row before it is judged, so
they hold the figures back by the scope and the org, decided before the read
(`request_work.withhold_store_parts_under`). Each fake of those reads records whether the
figures were held when it was asked."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.store import documents
from server.memory.api.models_crud import MemoryRestoreOutput
from server.memory.app import decision_lineage, decision_review
from server.memory.app import restore as memory_restore
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources, reads
from server.memory.store.rows import MemoryRow, identity_key
from server.observability import degradations

NS = "ns"
# The labelled decision is stored in a namespace of its own, so a scope loaded only for
# the namespaces of the rows a read found would show in the reads.
LABELLED_NS = "ns-labelled"
REMOVED = "e1#4:everyone"
SEEN = "00000000-0000-0000-0000-0000000000a1"
HIDDEN = "00000000-0000-0000-0000-0000000000a2"
NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
GONE = {"tombstoned_at": NOW.replace(tzinfo=None), "source_trace": "decision_cascade:deleted"}

ARMS = ("clickhouse", "postgres")


def _row(key: str, memory_id: str, **over: Any) -> MemoryRow:
    base: dict[str, Any] = dict(
        org="o",
        namespace=NS,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=memory_id,
        memory_type="decision",
        value="Decided.",
        version=3,
        confidence=1.0,
        pinned=False,
        created_at=NOW.replace(tzinfo=None),
        expires_at=None,
        tags=["decision"],
    )
    base.update(over)
    return MemoryRow(**base)


def _labelled(key: str, memory_id: str, **over: Any) -> MemoryRow:
    """A decision of `LABELLED_NS` whose row carries the removal entry `REMOVED`."""
    return _row(key, memory_id, namespace=LABELLED_NS, reach_removed=[REMOVED], **over)


def _edge(row: MemoryRow, **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=decision_lineage.memory_key_of(row),
        doc_namespace="docs",
        source_uri="a.md",
        memory_id=row.memory_id,
        section="Intro",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        version=7,
    )
    base.update(over)
    return LineageEdge(**base)


def _retired(row: MemoryRow, days: int) -> LineageEdge:
    return _edge(row, state="retired", changed_at=NOW - timedelta(days=days))


class _World:
    """The stores one request reads and writes: the edges `edges`, the decision heads
    `heads` (as the memory authority `arm` answers them), the live documents of `docs`
    other than the ones the call names (address -> whether it carries `REMOVED`), a
    caller who may read every namespace but those of `unreadable` and holds no removal
    entry unless `holds`, and an org that may hold a labelled row unless `labelled_org` is
    False. memory.restore restores a head as it reads it, under the caller's scope.
    `calls` lists every read and write with what it was asked, and each read at keys or
    addresses whether the request held its store figures back when it was asked. No token
    is bound, so `current_auth` sees no caller and `decision_lineage._hold_figures` holds
    nothing: the "caller" is the scope the `label_scope` loader answers, and every hold
    here comes from that scope and the org."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        arm: str,
        edges: list[LineageEdge],
        heads: list[MemoryRow],
        *,
        docs: dict[str, bool] | None = None,
        holds: bool = False,
        labelled_org: bool = True,
        unreadable: frozenset[str] = frozenset(),
    ) -> None:
        self.calls: list[tuple[Any, ...]] = []
        stored = {identity_key(h): h.model_dump() for h in heads}
        live = docs or {}

        async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
            self.calls.append(("edges_of_documents", dns, sorted(uris)))
            return [e for e in edges if e.source_uri in uris]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            self.calls.append(("edges_of_decisions", sorted(keys)))
            return {k: [e for e in edges if e.key == k] for k in keys}

        async def authors(org: str, ns: str, pairs: Any, **kw: Any) -> dict[str, str]:
            self.calls.append(("content_authors", ns, sorted(pairs)))
            return {k: "worker:knowledge-source-sync" for k, _ in pairs}

        async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
            held = request_work.store_parts_withheld()
            self.calls.append(("head_facts", ns, sorted(uris), held))
            head = HeadFacts(1, False, None, "-", "d", 1, {}, ())
            return {u: head for u in uris if u in live}

        async def label_hidden(org: str, ns: str, uris: Any, **kw: Any) -> set[str]:
            self.calls.append(("label_hidden", ns, sorted(uris)))
            return {u for u in uris if live.get(u) and not holds}

        async def in_scope(org: str, ns: str, role: Any, **kw: Any) -> bool:
            self.calls.append(("row_in_scope", ns))
            return ns not in unreadable

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            self.calls.append(("label_scope", targets))
            unheld = {} if holds else {t: (REMOVED,) for t in targets or ()}
            return LabelScope(targets=targets, unheld=unheld)

        async def possible(org: str) -> bool:
            return labelled_org

        def found(keys: Any, include_tombstoned: bool) -> dict[Any, dict[str, Any]]:
            return {
                k: stored[k]
                for k in keys
                if k in stored and (include_tombstoned or stored[k]["tombstoned_at"] is None)
            }

        async def sliced(ch: Any, sql: str, params: dict[str, Any], key: str, **kw: Any) -> Any:
            held = request_work.store_parts_withheld()
            self.calls.append(("clickhouse heads", sorted(params[key]), held))
            return list(found(params[key], "tombstoned_at IS NULL" not in sql).values())

        async def heads_by_keys(keys: Any, *, include_tombstoned: bool = False, **kw: Any) -> Any:
            held = request_work.store_parts_withheld()
            self.calls.append(("postgres heads", sorted(keys), held))
            return found(keys, include_tombstoned)

        async def live_writer_record(org: str, ns: str, key: str, **kw: Any) -> Any:
            self.calls.append(("live_writer_record", ns, key))
            return None

        async def handle_memory_restore(input: Any) -> MemoryRestoreOutput:
            self.calls.append(("memory.restore", input.namespace, input.memory_key))
            key = ("o", input.namespace, input.agent, "-", "-", input.memory_key)
            row = stored.get(key)
            if row is None or (row["reach_removed"] and not holds):
                return MemoryRestoreOutput(restored=False)
            return MemoryRestoreOutput(
                restored=True, memory_id=row["memory_id"], version=row["version"] + 1
            )

        async def set_edge_state(written: Any, **kw: Any) -> int:
            self.calls.append(("set_edge_state", sorted(e.memory_id for e in written)))
            return len(written)

        @contextlib.asynccontextmanager
        async def review_lease(org: str, memory_id: str, **kw: Any) -> AsyncIterator[None]:
            self.calls.append(("review_lease", memory_id))
            yield

        async def emit_many(event: str, *, namespace: str, subjects: Any, **kw: Any) -> None:
            self.calls.append(("audit", event, namespace, [s["memory_id"] for s in subjects]))

        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(decision_sources, "content_authors", authors)
        monkeypatch.setattr(decision_sources, "set_edge_state", set_edge_state)
        monkeypatch.setattr(decision_review, "review_lease", review_lease)
        monkeypatch.setattr(document_state, "head_facts", head_facts)
        monkeypatch.setattr(documents, "label_hidden", label_hidden)
        monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
        monkeypatch.setattr(decision_lineage, "utc_now", lambda: NOW)
        monkeypatch.setattr(decision_lineage.records, "live_writer_record", live_writer_record)
        monkeypatch.setattr(decision_lineage.audit, "emit_many", emit_many)
        monkeypatch.setattr(memory_restore, "handle_memory_restore", handle_memory_restore)
        monkeypatch.setattr(label_scope, "_loader", load)
        monkeypatch.setattr(label_scope, "_labels_possible", possible)
        monkeypatch.setattr(pg, "enabled", lambda: arm == "postgres")
        monkeypatch.setattr(reads, "_default_client", lambda: object())
        monkeypatch.setattr(reads, "query_all_sliced", sliced)
        monkeypatch.setattr(reads.pg_memory, "heads_by_keys", heads_by_keys)


Seen = tuple[Any, list[str], list[tuple[Any, ...]], bool]


async def _seen(world: _World, call: Any) -> Seen:
    """What one request running `call` answers, notes, reads and writes, and whether it
    holds its store figures back."""
    work = request_work.RequestWork()
    with request_work.bind(work), degradations.scoped():
        got = await call
        return got, degradations.current(), world.calls, work.store_parts_withheld


_KEYED_READS = ("clickhouse heads", "postgres heads", "head_facts")


def _held_at_reads(seen: Seen) -> set[bool]:
    """Whether the figures were held when each read at keys or addresses was asked: {True}
    when every one of them read under the hold."""
    return {c[-1] for c in seen[2] if c[0] in _KEYED_READS}


async def _effects(world: _World) -> Seen:
    return await _seen(world, decision_lineage.removal_effects("o", "docs", ["a.md"]))


@pytest.mark.parametrize("arm", ARMS)
async def test_a_removal_preview_counts_no_decision_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """Two decisions mined from `a.md`: one every reader of `ns` reads, and one of
    `ns-labelled` whose row carries a removal entry the caller does not hold, or no row at
    all. Fails when the hidden row counts as a decision a removal retires
    (`{'a.md': (2, 0)}`), when the reads that follow (the decision's other edges and the
    author of its text) ask for it, when the scope of its namespace is loaded only where a
    row was found, or when the heads read, which reads the hidden row before it is judged,
    holds no store figure back."""
    seen, hidden = _row("decision:seen", SEEN), _labelled("decision:hidden", HIDDEN)
    edges = [_edge(seen), _edge(hidden)]
    there = await _effects(_World(monkeypatch, arm, edges, [seen, hidden]))
    gone = await _effects(_World(monkeypatch, arm, edges, [seen]))
    assert (there[0], there[3], _held_at_reads(there)) == ({"a.md": (1, 0)}, True, {True})
    assert there == gone


@pytest.mark.parametrize("arm", ARMS)
async def test_a_removal_preview_counts_a_labelled_decision_for_a_reader_of_its_label(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """The same decision counts for a caller who holds the removal entry it carries. Its
    scope reads no label column, so the org check decides the hold: the org holds the
    entry, and a read at the keys can take a shadow row sorted beside them."""
    seen, held = _row("decision:seen", SEEN), _labelled("decision:held", HIDDEN)
    world = _World(monkeypatch, arm, [_edge(seen), _edge(held)], [seen, held], holds=True)
    got = await _effects(world)
    assert (got[0], got[3], _held_at_reads(got)) == ({"a.md": (2, 0)}, True, {True})


@pytest.mark.parametrize("arm", ARMS)
async def test_a_count_with_no_caller_in_an_org_that_holds_no_labelled_row_keeps_its_figures(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """A request with no caller (a worker, or a call with auth off), with no removal entry
    and no label set in the org: every reader reads every row at the keys, so the
    preview, the deleted list and the restore keep their figures. Fails when the hold is
    set whatever the scope and the org. A caller's figures are held back in any org
    (`decision_lineage._hold_figures`; `test_decision_counts_served_rows.py`)."""
    seen = _row("decision:seen", SEEN)
    edges = [_edge(seen), _edge(seen, source_uri="b.md")]
    plain = _World(
        monkeypatch, arm, edges, [seen], docs={"b.md": False}, holds=True, labelled_org=False
    )
    got = await _effects(plain)
    assert (got[3], _held_at_reads(got)) == (False, {False})
    gone = _row("decision:seen", SEEN, **GONE)
    plain = _World(monkeypatch, arm, [_retired(gone, 1)], [gone], holds=True, labelled_org=False)
    got = await _restorable(plain)
    assert (got[3], _held_at_reads(got)) == (False, {False})
    plain = _World(monkeypatch, arm, [_retired(gone, 1)], [gone], holds=True, labelled_org=False)
    got = await _restored(plain)
    assert (got[3], _held_at_reads(got)) == (False, {False})


@pytest.mark.parametrize("arm", ARMS)
async def test_a_removal_preview_reads_the_other_documents_as_its_caller_is_served_them(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """A decision every reader of `ns` reads, mined from `a.md` and `b.md`, where `b.md`
    is live and carries a removal entry the caller does not hold, or does not exist.
    Either way the caller is told a removal of `a.md` retires the decision, and the store
    figures are held back: fails when the hidden `b.md` keeps it (`{'a.md': (0, 0)}`). A
    caller who holds the entry is told `b.md` keeps it."""
    seen = _row("decision:seen", SEEN)
    edges = [_edge(seen), _edge(seen, source_uri="b.md")]
    there = await _effects(_World(monkeypatch, arm, edges, [seen], docs={"b.md": True}))
    gone = await _effects(_World(monkeypatch, arm, edges, [seen]))
    assert (there[0], there[3], _held_at_reads(there)) == ({"a.md": (1, 0)}, True, {True})
    assert there == gone
    held = _World(monkeypatch, arm, edges, [seen], docs={"b.md": True}, holds=True)
    assert (await _effects(held))[0] == {"a.md": (0, 0)}


async def test_the_other_documents_read_holds_the_store_figures_before_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`document_state.admitted_head_facts` alone, with no heads read before it to hold
    the figures: a live `b.md` that carries a removal entry the caller does not hold
    reads as an address with no row, and the figures are held before the heads of the
    documents are read. Fails when the hold comes after that read (`{False}`)."""
    call = document_state.admitted_head_facts("o", "docs", ["b.md"])
    there = await _seen(_World(monkeypatch, "clickhouse", [], [], docs={"b.md": True}), call)
    call = document_state.admitted_head_facts("o", "docs", ["b.md"])
    gone = await _seen(_World(monkeypatch, "clickhouse", [], []), call)
    assert (there[0], there[3], _held_at_reads(there)) == ({}, True, {True})
    assert there == gone


async def _restorable(world: _World) -> Seen:
    deleted = {"a.md": NOW - timedelta(hours=1)}
    return await _seen(world, decision_lineage.restorable_counts("o", "docs", deleted))


@pytest.mark.parametrize("arm", ARMS)
async def test_the_deleted_list_counts_and_names_no_decision_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """A deleted `a.md` whose cascade retired two decisions, one every reader of `ns`
    reads and, earlier, one whose row carries a removal entry the caller does not hold, or
    no row at all. Fails when the hidden one counts as retired or restorable, names its
    id, or moves the time the first restorable decision stops being restorable."""
    seen = _row("decision:seen", SEEN, **GONE)
    hidden = _labelled("decision:hidden", HIDDEN, **GONE)
    edges = [_retired(seen, 1), _retired(hidden, 2)]
    there = await _restorable(_World(monkeypatch, arm, edges, [seen, hidden]))
    away = await _restorable(_World(monkeypatch, arm, edges, [seen]))
    (counts,) = there[0].values()
    until = NOW - timedelta(days=1) + decision_lineage.MEMORY_RESTORE_WINDOW
    assert (counts.retired, counts.restorable, counts.ids) == (1, 1, (SEEN,))
    assert (counts.until, there[3], _held_at_reads(there)) == (until, True, {True})
    assert there == away
    held = _World(monkeypatch, arm, edges, [seen, hidden], holds=True)
    (counts,) = (await _restorable(held))[0].values()
    assert (counts.retired, counts.ids) == (2, (SEEN, HIDDEN))


async def _restored(world: _World) -> Seen:
    return await _seen(world, decision_lineage.restore_for_document("o", "docs", "a.md"))


@pytest.mark.parametrize("arm", ARMS)
async def test_a_restore_reads_and_writes_nothing_of_a_decision_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """A restored `a.md` whose cascade retired two decisions, one every reader of `ns`
    reads and one whose row carries a removal entry the caller does not hold, or no row at
    all. Both answer one decision restored and count the other in no outcome, with the
    same reads and writes and the store figures held back: fails when the hidden one's
    writer record is read or memory.restore is asked for it, or the heads read holds
    nothing back. A caller who holds the entry restores both."""
    seen = _row("decision:seen", SEEN, **GONE)
    hidden = _labelled("decision:hidden", HIDDEN, **GONE)
    edges = [_retired(seen, 1), _retired(hidden, 1)]
    there = await _restored(_World(monkeypatch, arm, edges, [seen, hidden]))
    gone = await _restored(_World(monkeypatch, arm, edges, [seen]))
    assert (there[0], there[3], _held_at_reads(there)) == ((1, 0, 0), True, {True})
    assert there == gone
    held = _World(monkeypatch, arm, edges, [seen, hidden], holds=True)
    assert (await _restored(held))[0] == (2, 0, 0)


@pytest.mark.parametrize("arm", ARMS)
async def test_a_restore_reads_nothing_of_a_hidden_decision_in_a_namespace_its_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    """As above, with the hidden decision in a namespace the caller may not read, which a
    restore leaves to the cascade (R3) whatever its row: it is neither restored, counted
    nor read. Hidden by its label or with no row, both answer the decision of `ns`
    restored alone, with the same reads and writes and the figures held from the heads
    read on. Fails when the hidden one's writer record is read or memory.restore is asked
    for it. A caller who holds the entry is not served the decision's namespace either,
    so it is not restored for that caller."""
    seen = _row("decision:seen", SEEN, **GONE)
    hidden = _labelled("decision:hidden", HIDDEN, **GONE)
    edges = [_retired(seen, 1), _retired(hidden, 1)]
    walled = frozenset({LABELLED_NS})
    there = await _restored(_World(monkeypatch, arm, edges, [seen, hidden], unreadable=walled))
    gone = await _restored(_World(monkeypatch, arm, edges, [seen], unreadable=walled))
    assert (there[0], there[3], _held_at_reads(there)) == ((1, 0, 0), True, {True})
    assert there == gone
    held = _World(monkeypatch, arm, edges, [seen, hidden], holds=True, unreadable=walled)
    got = await _restored(held)
    assert got[0] == (1, 0, 0)
    assert ("memory.restore", LABELLED_NS, "decision:hidden") not in got[2]


@pytest.mark.parametrize("reads_set", [False, True], ids=["set unread", "set read"])
async def test_the_other_documents_read_leaves_out_a_document_a_labelled_write_moved_out_of_reach(
    monkeypatch: pytest.MonkeyPatch, reads_set: bool
) -> None:
    """`document_state.admitted_head_facts` over the real label check
    (`documents.label_hidden`) and faked keyed reads of the namespace and its derived
    shadow: a labelled write moved `b.md` into the shadow under a set the caller does not
    read, leaving a tombstone under the namespace that carries no label. Fails when that
    tombstone is counted as a deleted head where an address that never held a document
    reads as one with no row, or when the reads differ between the two. A caller who reads
    the set is told of the deleted head."""
    shadow = naming.shadow_of("docs")
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    sent: list[tuple[str, str]] = []

    async def newest(org: str, ns: str, uris: list[str], *_a: Any, **_k: Any) -> Any:
        sent.append(("labels", ns))
        return {u: {"source_uri": u, **r} for u in uris if (r := rows.get((ns, u)))}

    async def head_facts(org: str, ns: str, uris: list[str], **_: Any) -> Any:
        sent.append(("heads", ns))
        return {u: dict(r) for u in uris if (r := rows.get((ns, u)))}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow: (3, 7) if reads_set else (3,)})

    async def possible(org: str) -> bool:
        return True

    monkeypatch.setattr(documents, "_newest", newest)
    monkeypatch.setattr(documents, "head_facts", head_facts)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    plain = {"label_set_id": 0, "reach_removed": [], "input_namespaces": []}
    never = await document_state.admitted_head_facts("o", "docs", ["b.md"]), list(sent)
    sent.clear()
    rows[("docs", "b.md")] = {**plain, "version": 1, "superseded_at": NOW}
    rows[(shadow, "b.md")] = {**plain, "version": 2, "label_set_id": 7, "superseded_at": None}
    moved = await document_state.admitted_head_facts("o", "docs", ["b.md"]), list(sent)
    assert never[0] == {}
    assert {uri: f.deleted for uri, f in moved[0].items()} == ({"b.md": True} if reads_set else {})
    assert moved[1] == never[1] == [("heads", "docs"), ("labels", "docs"), ("labels", shadow)]
