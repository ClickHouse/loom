"""The decision counts of a removal preview (`decision_lineage.removal_effects`), of a
deleted document's row (`restorable_counts`) and of a restore's answer
(`restore_for_document`) name only the decisions whose row the caller is served. A mined
decision can carry a removal (`reach_removed`), joined from the decisions its placement
showed the model, so once the removal's rule lapses its row is hidden from a reader who
lacks the removed namespace, whatever role that reader holds on the decision's namespace.

The tests of the counts run two worlds that differ by one decision mined from the
document whose row carries a removal the caller does not hold; those of the deleted list,
by a document deleted in the derived shadow at the same address. A defect these fail on: an answer, a count,
an id, a degradation note or the request's `Server-Timing` that differs between the two
worlds; a worker or an auth-off call that leaves the hidden decision out of its counts; a
restore that leaves the hidden decision retired; and a deleted document stored in the
derived shadow that is offered the target's decisions at its address, which no restore of
it brings back.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope, request_work
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.app.document_state import RemovalEvent
from server.memory.app import decision_lineage
from server.memory.app.decision_lineage import RestorableCounts
from server.memory.store import decision_sources
from server.transport.http import server_timing_header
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
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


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
async def test_a_restore_counts_and_notes_no_decision_the_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """The hidden decision is restored all the same, and its failure is the lineage
    worker's to revive: the answer notes no deferral for it."""
    served, hidden = _served(), _hidden()
    rows = [served, hidden] if beside else [served]
    noted: list[str] = []
    monkeypatch.setattr(
        decision_lineage.degradations, "partial", lambda op, effect, e: noted.append(effect)
    )
    fake = _Restore(monkeypatch, [_retired(r) for r in rows], rows)
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.restored == [r.memory_key for r in rows]
    fake = _Restore(
        monkeypatch,
        [_retired(r) for r in rows],
        rows,
        restore={"decision:hidden": BackendUnavailableError("down")},
    )
    assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert noted == []


@pytest.mark.usefixtures("lapsed")
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a hidden decision"])
async def test_a_hidden_head_counts_as_no_head_in_a_replaced_restore(
    monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """An earlier incarnation's edge whose key's head the caller is not served counts in
    no outcome, as an edge of no decision does."""
    served = _served()
    later = _hidden(memory_id=M4)
    rows = [served, later] if beside else [served]
    edges = [_retired(served), *([replace(_retired(later), memory_id=M3)] if beside else [])]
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
    alone = await decision_lineage.removal_effects("o", "docs", ["a.md", "c.md"])
    _unfrozen(fake).reach_removed = [REMOVED]
    beside = await decision_lineage.removal_effects("o", "docs", ["a.md", "c.md"])
    assert alone == {"a.md": (1, 1), "c.md": (0, 0)}
    assert beside == {"a.md": (0, 1), "c.md": (0, 0)}
    # The caller's scope over the namespaces it reads, built in the request.
    assert lapsed and set(lapsed) == {("ns",)}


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
            if call == "restorable_counts":
                await decision_lineage.restorable_counts("o", "docs", {"a.md": datetime.now(UTC)})
            elif call == "restore_for_document":
                await decision_lineage.restore_for_document("o", "docs", "a.md")
            else:
                await decision_lineage.removal_effects("o", "docs", ["a.md"])
            timings.append(server_timing_header(1, narrowed=False))
    assert timings[0] == timings[1], timings
    assert timings[0] == "app;dur=1"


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
