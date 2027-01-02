"""The decision counts of a removal preview (`decision_lineage.removal_effects`), of a
deleted document's row (`restorable_counts`) and of a restore's answer
(`restore_for_document`) name only the decisions whose row the caller is served, and a
restore restores only those. A mined decision can carry a removal (`reach_removed`), from
its document's label or joined from the decisions its placement showed the model, so once
the removal's rule lapses its row is hidden from a reader who lacks the removed namespace,
whatever role that reader holds on the decision's namespace.

The tests of the counts run two worlds that differ by one decision mined from the
document whose row carries a removal the caller does not hold; those of the deleted list,
by a document deleted in the derived shadow at the same address. A defect these fail on:
an answer, a count, an id, a degradation note, a restore or an audit row, or the
request's `Server-Timing` that differs between the two worlds; a hidden decision that
takes a place under the restore's cap; a worker or an auth-off call that leaves the
hidden decision out, or, in an org that holds no labelled row, holds its figures back; a
label scope that cannot be built and is answered as no hidden decision; and a deleted
document stored in the derived shadow that is offered the target's decisions at its
address, which no restore of it brings back.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import label_scope, request_work
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.app.document_state import RemovalEvent
from server.knowledge.store import documents
from server.memory.app import decision_lineage, decision_review
from server.memory.app.decision_lineage import RestorableCounts
from server.memory.store import decision_sources
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_decision_lineage_app import M1, M3, M4, _edge, _Removal, _Restore, _row
from tests.unit.test_knowledge_list_deleted import AT, NOW, _World, doc
from tests.unit.test_knowledge_list_deleted import world as world  # the fixture

# The removal the hidden decision carries, lapsed, and not held by the caller.
REMOVED = "eng#1:public"


def _gone() -> dict[str, Any]:
    return {"tombstoned_at": datetime.now(UTC), "source_trace": "decision_cascade:deleted"}


def _served() -> Any:
    return _row("decision:seen", memory_id=M1, **_gone())


def _hidden(**over: Any) -> Any:
    fields = {"memory_id": M3, "reach_removed": [REMOVED], **_gone(), **over}
    return _row("decision:hidden", **fields)


def _retired(row: Any) -> Any:
    return _edge(row, state="retired", changed_at=datetime.now(UTC).replace(tzinfo=None))


def _unfrozen(fake: _Removal) -> Any:
    """`_Removal`'s served unfrozen decision."""
    return next(r for r in fake.rows.values() if r.memory_key == "decision:unfrozen")


@pytest.fixture
def lapsed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...] | None]:
    """A loader whose scope leaves out the rows that carry REMOVED, as a request whose
    caller lacks the removed namespace reads them; the targets each build asked."""
    asked: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append(targets)
        return LabelScope(targets=targets, unheld={t: (REMOVED,) for t in targets or ()})

    monkeypatch.setattr(label_scope, "_loader", load)
    return asked


@pytest.fixture
def no_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform's loader, which a request with no caller (a worker, auth off) asks."""
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)


@contextmanager
def _request(*, caller: bool = True) -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them, of a caller's
    token, or of no caller (auth off)."""
    auth = (
        AuthInfo(subject="ana", org="o", namespaces=("ns",), roles=(), is_service_account=True)
        if caller
        else None
    )
    token = current_auth_var.set(auth)
    try:
        with request_work.http_owner({}):
            yield request_work.begin()
    finally:
        current_auth_var.reset(token)


async def _run(call: str) -> None:
    """One of the three functions over `a.md`, deleted now."""
    if call == "restorable_counts":
        await decision_lineage.restorable_counts("o", "docs", {"a.md": datetime.now(UTC)})
    elif call == "restore_for_document":
        await decision_lineage.restore_for_document("o", "docs", "a.md")
    else:
        await decision_lineage.removal_effects("o", "docs", ["a.md"])


async def _unlabelled(org: str) -> bool:
    """An org that holds no removal entry and no label set."""
    return False


def _counting_reads(monkeypatch: pytest.MonkeyPatch, heads_of: Any) -> None:
    """Fold a summary into the request for each read of edges and heads (`heads_of`), its
    rows read growing with what the read answers, as the ClickHouse client folds it."""
    edges_of = decision_sources.edges_of_documents

    def note(answered: int) -> None:
        read = answered + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )

    async def edges(*args: Any, **kw: Any) -> Any:
        found = await edges_of(*args, **kw)
        note(len(found))
        return found

    async def heads(*args: Any, **kw: Any) -> Any:
        found = await heads_of(*args, **kw)
        note(len(found))
        return found

    monkeypatch.setattr(decision_sources, "edges_of_documents", edges)
    monkeypatch.setattr(decision_lineage, "_heads", heads)


@pytest.mark.usefixtures("lapsed")
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a hidden decision"])
async def test_restorable_counts_name_no_decision_the_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    served, hidden = _served(), _hidden()
    rows = [served, hidden] if beside else [served]
    _Restore(monkeypatch, [_retired(r) for r in rows], rows)
    deleted_at = datetime.now(UTC) - timedelta(days=1)
    got = (await decision_lineage.restorable_counts("o", "docs", {"a.md": deleted_at}))["a.md"]
    assert (got.retired, got.restorable, got.ids) == (1, 1, (M1,))


@pytest.mark.usefixtures("lapsed")
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a hidden decision"])
async def test_a_restore_restores_counts_and_notes_only_the_decisions_the_caller_is_served(
    monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """The hidden decision is left to the cascade (R3), as memory.restore restores no row
    its caller is not served: it is not restored, its restore cannot fail, and no audit row
    or degradation note names it."""
    served, hidden = _served(), _hidden()
    rows = [served, hidden] if beside else [served]
    noted: list[str] = []
    monkeypatch.setattr(
        decision_lineage.degradations, "partial", lambda op, effect, e: noted.append(effect)
    )
    fake = _Restore(
        monkeypatch,
        [_retired(r) for r in rows],
        rows,
        restore={"decision:hidden": BackendUnavailableError("down")},
    )
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.restored == ["decision:seen"]
    assert fake.audited == [("ns", [M1])]
    assert [(ids, kw["state"], kw.get("kept_by", "")) for ids, kw in fake.written] == [
        ([M1], "retired", "document"),
        ([M1], "live", ""),
    ]
    assert noted == []


async def test_a_document_whose_only_decision_is_hidden_restores_and_counts_none(
    monkeypatch: pytest.MonkeyPatch, lapsed: list[tuple[str, ...] | None]
) -> None:
    fake = _Restore(monkeypatch, [_retired(_hidden())], [_hidden()])
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 0, 0)
    assert (fake.restored, fake.audited) == ([], [])
    assert lapsed == [("ns",)]


@pytest.mark.usefixtures("lapsed")
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a hidden decision"])
async def test_the_restore_cap_counts_only_decisions_the_caller_is_served_in_key_order(
    monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """Under a cap of two, three served decisions read in reverse key order, and a hidden
    one whose key sorts first, read first: the first two served keys are restored and
    counted in both worlds. Fails when the cap is taken before the hidden decision is left
    out, which then takes a place, or in the order the edges were read."""
    monkeypatch.setattr(decision_lineage, "RESTORE_DECISIONS_MAX", 2)
    served = [_row(f"decision:{k}", memory_id=M1, **_gone()) for k in ("d", "c", "b")]
    hidden = _row("decision:a", memory_id=M3, reach_removed=[REMOVED], **_gone())
    rows = [hidden, *served] if beside else served
    fake = _Restore(monkeypatch, [_retired(r) for r in rows], rows)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (2, 0, 0)
    assert sorted(fake.restored) == ["decision:b", "decision:c"]


async def test_a_scope_that_cannot_be_built_counts_and_restores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each count (`restorable_counts`, `removal_effects`) raises, and a restore raises
    before any decision is restored: `knowledge.restore` answers no decision restored and
    notes `decisions_deferred`, its document restored, and the cascade restores them
    (R3)."""
    from server.knowledge.app import restore as knowledge_restore

    async def unread(org: str, targets: Any) -> LabelScope:
        raise RuntimeError("label state unread")

    monkeypatch.setattr(label_scope, "_loader", unread)
    noted: list[str] = []
    monkeypatch.setattr(
        decision_lineage.degradations, "partial", lambda op, effect, e: noted.append(effect)
    )
    served = _served()
    fake = _Restore(monkeypatch, [_retired(served)], [served])
    with pytest.raises(RuntimeError, match="label state unread"):
        await decision_lineage.restorable_counts("o", "docs", {"a.md": datetime.now(UTC)})
    with pytest.raises(RuntimeError, match="label state unread"):
        await decision_lineage.restore_for_document("o", "docs", "a.md")
    doc = SimpleNamespace(org="o", namespace="docs", source_uri="a.md")
    assert await knowledge_restore._restore_decisions(doc) == (0, 0, 0)  # type: ignore[arg-type]
    assert noted == ["decisions_deferred"]
    assert (fake.restored, fake.written, fake.audited) == ([], [], [])
    _Removal(monkeypatch)
    with pytest.raises(RuntimeError, match="label state unread"):
        await decision_lineage.removal_effects("o", "docs", ["a.md"])


@pytest.mark.usefixtures("lapsed")
@pytest.mark.parametrize(
    "beside",
    ["", "hidden", "gone"],
    ids=["alone", "beside a hidden head's earlier edge", "beside an edge whose row is gone"],
)
async def test_an_edge_of_a_hidden_head_or_of_no_row_counts_in_no_outcome(
    monkeypatch: pytest.MonkeyPatch, beside: str
) -> None:
    """An earlier incarnation's edge whose key's head the caller is not served counts in
    no outcome, and so does an edge in a namespace the caller reads whose row is gone: a
    gone row is served to nobody, as `restorable_counts` and `removal_effects` count it."""
    served = _served()
    later = _hidden(memory_id=M4)
    rows = [served, later] if beside == "hidden" else [served]
    edges = [_retired(served)]
    if beside == "hidden":
        edges.append(replace(_retired(later), memory_id=M3))
    elif beside == "gone":
        edges.append(_retired(_row("decision:gone", memory_id=M4, **_gone())))
    fake = _Restore(monkeypatch, edges, rows)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.restored == ["decision:seen"]


async def test_removal_effects_count_no_decision_the_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, lapsed: list[tuple[str, ...] | None]
) -> None:
    """`knowledge.inspect` with `decisions_of`: `_Removal`'s served unfrozen and pinned
    decisions count, and the same unfrozen decision with a removal the caller does not
    hold counts in neither."""
    fake = _Removal(monkeypatch)

    async def label_hidden(org: str, ns: str, uris: Any, **kw: Any) -> set[str]:
        return set()  # no other document of the decisions is hidden from the caller

    monkeypatch.setattr(documents, "label_hidden", label_hidden)
    alone = await decision_lineage.removal_effects("o", "docs", ["a.md", "c.md"])
    _unfrozen(fake).reach_removed = [REMOVED]
    beside = await decision_lineage.removal_effects("o", "docs", ["a.md", "c.md"])
    assert alone == {"a.md": (1, 1), "c.md": (0, 0)}
    assert beside == {"a.md": (0, 1), "c.md": (0, 0)}
    # The caller's scopes of the decisions' namespace and of the other documents', built in
    # the request.
    assert lapsed and set(lapsed) == {("ns",), ("docs",)}


@pytest.mark.usefixtures("no_caller")
async def test_a_worker_and_an_auth_off_call_count_every_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served, hidden = _served(), _hidden()
    rows = [served, hidden]
    _Restore(monkeypatch, [_retired(r) for r in rows], rows)
    deleted_at = datetime.now(UTC) - timedelta(days=1)
    got = (await decision_lineage.restorable_counts("o", "docs", {"a.md": deleted_at}))["a.md"]
    assert (got.retired, got.restorable, got.ids) == (2, 2, (M1, M3))
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (2, 0, 0)
    _unfrozen(_Removal(monkeypatch)).reach_removed = [REMOVED]
    assert await decision_lineage.removal_effects("o", "docs", ["a.md"]) == {"a.md": (1, 1)}


@pytest.mark.usefixtures("lapsed")
@pytest.mark.parametrize(
    "call",
    ["restorable_counts", "restore_for_document", "removal_effects"],
)
async def test_the_store_figures_do_not_tell_a_hidden_decision_from_none(
    monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """The edges at a document's address are of decisions of any label and in any
    namespace, read whatever the caller is served, so the request's `Server-Timing` is
    the same with and without the hidden decision's edge and head."""
    timings, heads_of = [], decision_lineage._heads
    for beside in (False, True):
        served, hidden = _served(), _hidden()
        rows = [served, hidden] if beside else [served]
        _Restore(monkeypatch, [_retired(r) for r in rows], rows)
        _counting_reads(monkeypatch, heads_of)
        with _request():
            await _run(call)
            timings.append(server_timing_header(1, narrowed=False))
    assert timings[0] == timings[1], timings
    assert timings[0] == "app;dur=1"
    # With no caller no row is hidden: the platform's loader reads the plain filter, and in
    # an org that holds no labelled row the request keeps its figures.
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_labels_possible", _unlabelled)
    with _request(caller=False):
        await _run(call)
        assert "ch;" in server_timing_header(1, narrowed=False)


@pytest.mark.parametrize(
    "call",
    ["restorable_counts", "restore_for_document", "removal_effects"],
)
async def test_a_callers_figures_do_not_tell_a_decision_of_a_namespace_it_may_not_read(
    monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """In an org that holds no labelled row, under the platform's loader, no scope reads a
    label column and the org check holds nothing back (`_admitted_heads`), while the
    edges at the document's address include a decision of a namespace the caller may not
    read (`secret`). Three worlds: a decision the caller is served, the same beside a
    retired edge whose row is in `secret`, and that edge alone, where no key is in a
    namespace the caller reads. With a caller, the request's `Server-Timing` is the same
    in all three and carries no store figure: fails when a call holds none
    (`_hold_figures`); the next case fails when it holds them only after its first
    read."""
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_labels_possible", _unlabelled)
    heads_of = decision_lineage._heads
    walled = _row("decision:walled", namespace="secret", memory_id=M4, **_gone())
    timings = []
    for rows in ([_served()], [_served(), walled], [walled]):
        _Restore(monkeypatch, [_retired(r) for r in rows], rows)
        _counting_reads(monkeypatch, heads_of)
        with _request():
            await _run(call)
            timings.append(server_timing_header(1, narrowed=False))
    assert timings == ["app;dur=1"] * 3, timings


@pytest.mark.parametrize("fails", ["in the edges read", "at the label scope"])
@pytest.mark.parametrize(
    "call",
    ["restorable_counts", "restore_for_document", "removal_effects"],
)
async def test_a_call_that_fails_answers_no_store_figure_of_what_it_read(
    monkeypatch: pytest.MonkeyPatch, call: str, fails: str
) -> None:
    """With a caller, a call that fails inside the edges read at the document's address,
    once a statement of that read has noted its figures, or at a label scope that cannot
    be built after that read: the request's error answer carries no store figure. Fails
    when a call holds the figures back only after its edges read, or only after its label
    scope is built, which the raise then never reaches (`_hold_figures`)."""

    async def unread(org: str, targets: Any) -> LabelScope:
        raise RuntimeError("label state unread")

    async def cut(*args: Any, **kw: Any) -> Any:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 4096, "elapsed_ns": 1})
        raise RuntimeError("edges read cut")

    monkeypatch.setattr(label_scope, "_loader", unread)
    served = _served()
    _Restore(monkeypatch, [_retired(served)], [served])
    if call == "removal_effects":
        _Removal(monkeypatch)  # its live edges, which a removal preview reads
    _counting_reads(monkeypatch, decision_lineage._heads)
    if fails == "in the edges read":
        monkeypatch.setattr(decision_sources, "edges_of_documents", cut)
    with _request():
        with pytest.raises(RuntimeError, match="edges read cut|label state unread"):
            await _run(call)
        assert server_timing_header(1, narrowed=False) == "app;dur=1"


def _shadow_doc(uri: str, at: datetime) -> dict[str, Any]:
    return doc(uri, at=at) | {"namespace": shadow_of("eng")}


async def test_a_document_deleted_in_the_derived_shadow_offers_no_decision(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.list` with `deleted_only`: the edges at an address filed under the
    namespace are the target's row's, and no decision is ever mined from a document stored
    in the shadow, so a restore of a shadow's document brings none of them back. Two
    worlds: the target's deleted document alone, and beside a document deleted in the
    shadow at the same address an hour before it. The target's row is counted from its own
    deletion in both; the shadow's offers no decision."""
    asked: list[dict[str, datetime]] = []
    counts = RestorableCounts(retired=4, restorable=3, until=NOW + timedelta(days=12), ids=("m1",))

    async def restorable(org: str, ns: str, deleted: Any) -> Any:
        asked.append(dict(deleted))
        return {u: counts for u in deleted}

    monkeypatch.setattr(decision_lineage, "restorable_counts", restorable)
    world.events = {"q4.md": RemovalEvent("knowledge.delete", "human:ana", AT.replace(tzinfo=UTC))}
    pages = []
    for beside in (False, True):
        world.rows = [doc("q4.md"), *([_shadow_doc("q4.md", AT - timedelta(hours=1))] * beside)]
        pages.append((await world.page()).rows)
    target = {"q4.md": AT.replace(tzinfo=UTC)}
    assert asked == [target, target]
    alone, beside_shadow = pages
    by_namespace = {r["namespace"]: r for r in beside_shadow}
    assert alone[0] == by_namespace["eng"]
    assert (alone[0]["decisions_retired"], alone[0]["decisions_restorable"]) == (4, 3)
    shadow = by_namespace[shadow_of("eng")]
    assert (shadow["decisions_retired"], shadow["decisions_restorable"]) == (0, 0)
    assert (shadow["decisions_restorable_until"], shadow["decisions_restorable_ids"]) == (None, [])


async def test_a_page_with_only_a_shadows_document_reads_no_edge(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[dict[str, datetime]] = []

    async def restorable(org: str, ns: str, deleted: Any) -> Any:
        asked.append(dict(deleted))
        return {}

    monkeypatch.setattr(decision_lineage, "restorable_counts", restorable)
    world.rows = [_shadow_doc("q4.md", AT)]
    (row,) = (await world.page()).rows
    assert (row["decisions_retired"], row["decisions_restorable"]) == (0, 0)
    assert asked == [{}]


# ---- memory.restore itself, on clickhouse-local --------------------------------------

_DELETED = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=1)


def _stored_decision(key: str, memory_id: str, **over: Any) -> dict[str, Any]:
    """The extractor's row of `key` in `ns`, which the cascade retired."""
    from server.core.hashing import sha256_value
    from server.memory.store.rows import build_first_version_row

    return build_first_version_row(
        {
            "org": "o",
            "namespace": "ns",
            "agent": decision_lineage.EXTRACTOR_AGENT,
            "user_id": "-",
            "session_id": "-",
            "memory_id": memory_id,
            "memory_key": key,
            "memory_type": "semantic",
            "value": '"ship on Fridays"',
            "content_sha256": sha256_value("ship on Fridays"),
            "confidence": 1.0,
            "version": 100,
            "tombstoned_at": _DELETED,
            "source_trace": "decision_cascade:deleted",
            **over,
        },
        now=_DELETED - timedelta(days=1),
    )


@pytest.fixture
def restoring(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """memory.restore's database on clickhouse-local, with the key's lease, its
    announcement, its graph reopen and its audit row left out."""
    from server.memory.app import restore, triple_projections, webhooks
    from server.memory.store import key_write_lock
    from tests.unit import clickhouse_local
    from tests.unit.clickhouse_local import KeptCH, ddl

    local = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        clickhouse_local.view("memory_versions_mv"),
        clickhouse_local.ddl_less_vector_codec("memory_embeddings"),
    )
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    monkeypatch.setattr(restore, "get_client", lambda: local)

    @asynccontextmanager
    async def no_lease(*_key: str) -> AsyncIterator[None]:
        yield

    async def nothing(*_: Any, **__: Any) -> Any:
        return True

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    monkeypatch.setattr(webhooks, "announce", nothing)
    monkeypatch.setattr(triple_projections, "reconcile_row_facts", nothing)
    monkeypatch.setattr("server.observability.audit.emit_strict", nothing)
    return local


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.usefixtures("lapsed", "no_blacklisted_values")
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a hidden decision"])
async def test_memory_restore_serves_no_hidden_decision_so_the_restore_leaves_it_to_the_cascade(
    restoring: Any, monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """The real memory.restore reads the key under the request's label scope, so a hidden
    decision's head answers as none (`restored=false`): a restore of the document never
    asks it for one, restores the served decision alone, and leaves the hidden one deleted
    with its edge `retired` for the cascade. Fails when the hidden decision is handed to
    memory.restore."""
    from server.memory.api.models_crud import MemoryRestoreInput
    from server.memory.app import restore

    stored = [_stored_decision("decision:seen", M1)]
    edges = [_retired(_served())]
    if beside:
        stored.append(_stored_decision("decision:hidden", M3, reach_removed=[REMOVED]))
        edges.append(_retired(_hidden()))
    await restoring.insert("loom.memory", stored)
    asked: list[str] = []
    written: list[str] = []
    audited: list[tuple[str, list[str]]] = []
    real = restore.handle_memory_restore

    async def handle(input: MemoryRestoreInput) -> Any:
        asked.append(input.memory_key)
        return await real(input)

    async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
        return [e for e in edges if e.source_uri in uris]

    async def set_edge_state(found: Any, **kw: Any) -> int:
        written.extend(f"{e.memory_id}:{kw['state']}" for e in found)
        return len(found)

    @asynccontextmanager
    async def review_lease(org: str, memory_id: str, **kw: Any) -> AsyncIterator[None]:
        yield

    async def in_scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
        return True

    async def no_writer(*_: Any, **__: Any) -> None:
        return None

    async def emit_many(event: str, *, namespace: str, subjects: Any, **kw: Any) -> None:
        audited.append((namespace, [s["memory_id"] for s in subjects]))

    monkeypatch.setattr(restore, "handle_memory_restore", handle)
    monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
    monkeypatch.setattr(decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(decision_review, "review_lease", review_lease)
    monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
    monkeypatch.setattr(decision_lineage.records, "live_writer_record", no_writer)
    monkeypatch.setattr(decision_lineage.audit, "emit_many", emit_many)
    with _request():
        assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
        if beside:
            hidden = MemoryRestoreInput(
                org="o",
                namespace="ns",
                agent=decision_lineage.EXTRACTOR_AGENT,
                user_id="-",
                session_id="-",
                memory_key="decision:hidden",
            )
            assert not (await real(hidden)).restored
    assert asked == ["decision:seen"]
    assert (written, audited) == ([f"{M1}:retired", f"{M1}:live"], [("ns", [M1])])
    keys = [("ns", decision_lineage.EXTRACTOR_AGENT, "-", "-", r["memory_key"]) for r in stored]
    after = await decision_lineage._heads("o", keys, include_tombstoned=True)
    live = {k[4] for k, row in after.items() if row.tombstoned_at is None}
    assert (live, set(after)) == ({"decision:seen"}, set(keys))
