"""A hold's counts, and the hold fields of a source read, against a document the caller is
not served: one stored in the namespace with a removal entry the caller does not hold, and
one in the namespace's derived shadow under a label set the caller does not read.

Each case runs the same request in two worlds that differ only by that document (and the
records that wait on it). A hold's answer is the record of what it keeps and of what its
release lets run, every document of the namespace counted: a caller whose labels hide
nothing there is answered its counts whole, any other caller none of them, so the answer
is the same in both worlds. A source read counts the held documents the caller is served.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_legal_holds import (
    HoldTargetInput,
    KnowledgeLegalHoldGetInput,
    KnowledgeLegalHoldListInput,
    KnowledgeLegalHoldPlaceInput,
    KnowledgeLegalHoldReleaseInput,
    KnowledgeLegalHoldUpdateInput,
)
from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import Target, target_key, would_run_sha256
from server.knowledge.store import legal_holds as store
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture

SHADOW = naming.shadow_of(NS)
# A removal entry of the namespace that lapsed, which the partial reader does not hold.
ENTRY = "hr#1:everyone"
HIDDEN = "docs://a/hidden"

# The label state each kind of caller reads under: the same in both worlds.
SCOPES: dict[str, dict[str, Any]] = {
    # A lapsed removal of the namespace the caller does not hold.
    "removal": {"unheld": {NS: (ENTRY,)}},
    # A label set of the namespace's shadow the caller does not read.
    "shadow": {"loaded": {SHADOW: frozenset({7})}},
}


def _install(monkeypatch: pytest.MonkeyPatch, kind: str | None) -> None:
    """The request's label scope: a partial reader of `kind`, or (None) one who reads
    every row of the namespace and its shadow."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if kind is None:
            return LabelScope(
                targets=names, shadows={SHADOW: (7,)}, loaded={SHADOW: frozenset({7})}
            )
        return LabelScope(targets=names, **SCOPES[kind])

    async def labelled(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)


@pytest.fixture
def corpus(world: HoldsWorld, monkeypatch: pytest.MonkeyPatch) -> HoldsWorld:
    """H-7 over sources a and b and a document, on a namespace where nothing waits on an
    erasure yet."""
    world.source("a")
    world.source("b")
    for n in range(3):
        world.doc(f"docs://a/{n}", "a", title=f"A {n}")
    world.doc("docs://b/0", "b", title="B 0")
    world.seed(7, ("source", "a"), ("source", "b"), ("document", HIDDEN))
    world.defer("docs://a/0", "a", "retention")
    world.waits = []  # type: ignore[attr-defined]

    async def waiting(org: str, namespaces: Any, **_: Any) -> list[Any]:
        return list(world.waits)  # type: ignore[attr-defined]

    async def finishing(org: str, ns: str, no: int, gone: Any, **_: Any) -> list[Any]:
        return [(w[1], w[2], w[6], 99) for w in world.waits]  # type: ignore[attr-defined]

    monkeypatch.setattr(store, "waiting_erasure_counts", waiting)
    monkeypatch.setattr(store, "would_run_erasures", finishing)
    return world


def _hide(w: HoldsWorld, kind: str) -> None:
    """The second world: one held document the caller is not served, and what waits on
    it."""
    if kind == "removal":
        w.doc(HIDDEN, "a", title="Hidden", reach_removed=[ENTRY])
        w.defer(HIDDEN, "a", "retention")
    else:
        # A waiting erasure's rows in the shadow count under the namespace.
        w.waits.append((NS, "e-1", "", "a", "", "", 1, 0))  # type: ignore[attr-defined]


def _run(op: str) -> dict[str, Any]:
    """The answer of `op` on H-7, dumped as the wire carries it."""
    src = HoldTargetInput(kind="source", value="b")
    calls: dict[str, Callable[[], Any]] = {
        "get": lambda: legal_holds.handle_knowledge_legal_hold_get(
            KnowledgeLegalHoldGetInput(org=ORG, namespace=NS, hold_id="H-7", documents=True)
        ),
        "list": lambda: legal_holds.handle_knowledge_legal_hold_list(
            KnowledgeLegalHoldListInput(org=ORG, namespace=NS)
        ),
        "place": lambda: legal_holds.handle_knowledge_legal_hold_place(
            KnowledgeLegalHoldPlaceInput(
                org=ORG,
                namespace=NS,
                reason="Matter",
                targets=[HoldTargetInput(kind="source", value="a")],
                dry_run=True,
            )
        ),
        "update": lambda: legal_holds.handle_knowledge_legal_hold_update(
            KnowledgeLegalHoldUpdateInput(
                org=ORG, namespace=NS, hold_id="H-7", remove_targets=[src], dry_run=True
            )
        ),
        "release": lambda: legal_holds.handle_knowledge_legal_hold_release(
            KnowledgeLegalHoldReleaseInput(org=ORG, namespace=NS, hold_id="H-7", dry_run=True)
        ),
    }

    async def call() -> Any:
        return (await calls[op]()).model_dump()

    return asyncio.run(call())


def _holds(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return answer["holds"] if "holds" in answer else [answer["hold"]]


OPS = ("get", "list", "place", "update", "release")


@pytest.mark.parametrize("kind", sorted(SCOPES))
@pytest.mark.parametrize("op", OPS)
def test_a_hold_answer_tells_nothing_of_a_held_document_the_caller_is_not_served(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, kind: str
) -> None:
    """Fails when a hold's answer to a caller whose labels hide a document of the
    namespace differs with that document: its coverage, its deferred deletions, its
    waiting erasures, its documents page, what a release or a removal lets run, or the
    hash a confirm sends."""
    _install(monkeypatch, kind)
    without = _run(op)
    _hide(corpus, kind)
    assert _run(op) == without
    for hold in _holds(without):
        assert hold["counts_withheld"] is True
        assert hold["documents"] is None and hold["deferred_deletions"] is None
        assert hold["waiting_erasures"] is None and hold["conflicts"] is None
        assert {c["documents"] for c in hold["coverage"]} == {None}
    if "would_run" in without:
        run = without["would_run"]
        assert run["counts_withheld"] is True and run["documents_let_go"] is None
        assert run["deferred_deletions"] is None and run["erasures"] is None


def test_a_document_target_the_caller_is_not_served_reads_as_no_row(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hold names the title of a document target whose head the caller's
    labels hide, or lists the document: it reads as an address with no row."""
    _install(monkeypatch, "removal")
    _hide(corpus, "removal")
    got = _run("get")
    assert [t["title"] for t in got["hold"]["targets"] if t["kind"] == "document"] == [None]
    assert HIDDEN not in [d["source_uri"] for d in got["documents"]]


@pytest.mark.parametrize("op", OPS)
def test_a_caller_who_reads_every_row_is_answered_the_whole_counts(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a caller whose labels hide no row of the namespace is not answered what
    the hold keeps, the document other readers are not served counted."""
    _install(monkeypatch, None)
    _hide(corpus, "removal")
    got = _run(op)
    for hold in _holds(got):
        assert hold["counts_withheld"] is False
        # H-7 keeps sources a and b, a's hidden document among them; the dry runs of a
        # placement over a and of the removal of b keep a alone.
        assert hold["documents"] == (4 if op in ("place", "update") else 5)
        if op != "place":
            assert hold["deferred_deletions"] == {"retention": 2}
    if op == "get":
        assert HIDDEN in [d["source_uri"] for d in got["documents"]]


@pytest.mark.parametrize("op", ("update", "release"))
def test_a_change_whose_counts_are_withheld_needs_a_confirm_bound_to_its_targets(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a change whose counts are withheld goes through without a confirm, or
    when its hash binds anything but the hold and the targets it lets go."""
    _install(monkeypatch, "removal")
    got = _run(op)["would_run"]
    gone = ["source:b"] if op == "update" else ["source:a", "source:b", f"document:{HIDDEN}"]
    keys = [target_key(Target(*k.split(":", 1))) for k in gone]
    assert got["preview_sha256"] == would_run_sha256(
        "H-7",
        keys,
        groups=(),
        counts={},
        erasures=(),
        still_held=(),
        truncated=False,
        withheld=True,
    )
    body: dict[str, Any] = {"org": ORG, "namespace": NS, "hold_id": "H-7"}
    if op == "update":
        body["remove_targets"] = [HoldTargetInput(kind="source", value="b")]
    model = KnowledgeLegalHoldUpdateInput if op == "update" else KnowledgeLegalHoldReleaseInput
    handler = getattr(legal_holds, f"handle_knowledge_legal_hold_{op}")
    with pytest.raises(Exception, match="preview_sha256"):
        asyncio.run(handler(model(**body)))
    done = asyncio.run(
        handler(model(**body, confirm="H-7", preview_sha256=got["preview_sha256"]))
    ).model_dump()
    assert done["would_run"]["counts_withheld"] is True


@pytest.mark.parametrize("op", OPS)
def test_a_hold_op_holds_its_store_figures_back_before_its_first_statement(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a hold op sends a statement before it holds the request's store figures
    back: its counts read every row of the namespace, whatever the caller reads."""
    _install(monkeypatch, None)

    async def held_back(org: str) -> None:
        corpus.statements.append("held back")

    monkeypatch.setattr(request_work, "withhold_store_parts_in", held_back)
    _run(op)
    assert corpus.statements[0] == "held back"


@pytest.mark.parametrize(("labelled", "recorded"), [(True, False), (False, True)])
def test_the_audit_row_records_counts_only_where_no_reader_is_hidden_a_row(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, labelled: bool, recorded: bool
) -> None:
    """Fails when a hold op's audit row, which every reader of the namespace lists,
    records its counts in an org that may hold a row some reader is not served, or
    records none in an org that holds no such row."""
    _install(monkeypatch, None)

    async def possible(org: str) -> bool:
        return labelled

    monkeypatch.setattr(label_scope, "_labels_possible", possible)

    async def subjects() -> tuple[dict[str, Any], dict[str, Any]]:
        place = KnowledgeLegalHoldPlaceInput(
            org=ORG,
            namespace=NS,
            reason="Matter",
            targets=[HoldTargetInput(kind="source", value="a")],
            dry_run=True,
        )
        placed = await legal_holds.handle_knowledge_legal_hold_place(place)
        release = KnowledgeLegalHoldReleaseInput(org=ORG, namespace=NS, hold_id="H-7", dry_run=True)
        released = await legal_holds.handle_knowledge_legal_hold_release(release)
        return (
            legal_holds.place_audit_subject(place, placed.model_dump()),
            legal_holds.release_audit_subject(release, released.model_dump()),
        )

    place, release = asyncio.run(subjects())
    assert (place["documents"] is not None) is recorded
    assert (release["would_run"]["documents"] is not None) is recorded


@pytest.mark.parametrize("kind", sorted(SCOPES))
def test_a_source_read_counts_the_held_documents_the_caller_is_served(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when a source read's hold fields differ with a held document the caller is
    not served: `documents_on_hold` counts the documents the caller is served, and
    `deferred_deletions`, which counts every record, is withheld."""
    _install(monkeypatch, kind)

    def read() -> list[dict[str, Any]]:
        entries = [SimpleNamespace(name="a"), SimpleNamespace(name="b")]
        asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
        return [vars(e) for e in entries]

    without = read()
    _hide(corpus, kind)
    assert read() == without
    assert without[0]["documents_on_hold"] == 3
    assert without[0]["deferred_deletions"] is None
    assert without[0]["hold_counts_withheld"] is True


def test_a_source_read_answers_a_whole_reader_every_count(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row of the namespace is not answered the
    deferred deletions, or is told its counts are withheld."""
    _install(monkeypatch, None)
    _hide(corpus, "removal")
    entries = [SimpleNamespace(name="a")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert vars(entries[0]) == {
        "name": "a",
        "on_hold": True,
        "hold_ids": ["H-7"],
        "documents_on_hold": 4,
        "deferred_deletions": {"retention": 2},
        "hold_counts_withheld": None,
    }


@pytest.mark.parametrize(
    ("scope", "whole"),
    [
        (LabelScope(targets=(NS,)), True),
        (LabelScope(targets=(NS,), shadows={SHADOW: (7,)}, loaded={SHADOW: frozenset({7})}), True),
        (LabelScope(targets=(NS,), unheld={"other": (ENTRY,)}), True),
        (LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}), False),
        (LabelScope(targets=(NS,), summary_unread=True), False),
        (LabelScope(targets=(NS,), shadows_unread=True), False),
        (LabelScope(targets=(NS,), loaded={SHADOW: frozenset({7})}), False),
        (LabelScope(targets=(NS,), shadows={SHADOW: (7,)}, capped=frozenset({SHADOW})), False),
        (
            LabelScope(
                targets=(NS,),
                shadows={SHADOW: (7,)},
                loaded={SHADOW: frozenset({7})},
                per_item={SHADOW: frozenset({7})},
            ),
            False,
        ),
        (
            LabelScope(
                targets=(NS,), loaded={SHADOW: frozenset({7})}, own_only={SHADOW: frozenset({7})}
            ),
            False,
        ),
        (LabelScope(targets=(NS,), shadows_only=True), False),
    ],
)
def test_a_scope_keeps_every_row_only_where_its_label_state_hides_none(
    scope: LabelScope, whole: bool
) -> None:
    """Fails when `keeps_every_row` answers a scope that may leave out a row of the
    namespace or its shadow as one that keeps them all, or the reverse."""
    assert label_scope.keeps_every_row(scope, NS) is whole
