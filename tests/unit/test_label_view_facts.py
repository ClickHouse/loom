"""What a row's label view offers the caller (`disclosure.row_facts`): Publish to the row's
own target (`can_disclose`, `disclosure_target`) only on a person's dashboard session that
holds the declassify role on every item's collection, is on every item's list, writes the
target and reads sources that allow disclosure; Share (`can_share`) only on a kept row of
the caller's own in a target's shadow, within the item limit; Request publication
(`can_request_publication`) on a kept row of the caller's own it cannot publish. A row
with an audience person entry offers none, a row kept in a personal collection offers
Publish only to the target of the person's own open request and never Share, and a page
of rows reads its items' documents and mirrors together and the sources' controls once per
source, as plain reads: a disclosure's own check reads them again as decision
statements."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core import ch, request_work
from server.core.label_scope import ItemRef, RequestedRow
from server.knowledge.app import item_check
from server.memory.app import disclosure
from server.settings import settings

H = "h@acme.example"
X = "x@acme.example"
P = ItemRef("kb-docs", "https://wiki.acme.example/p")
Q = ItemRef("hr-docs", "https://wiki.acme.example/q")
LABELLED = ["eng", "kb"]
KEPT_X = ["t", f"user:{X}#kept"]
MEMORY_ID = "6f1c2a52-9d4e-4b8a-9c5e-1f2a3b4c5d6e"
# A row of no kind (`labels.is_kind_row`), which every fact may be offered on.
FACT: dict[str, Any] = {"memory_type": "semantic", "tags": ()}
SHA = "c" * 64


@dataclass
class World:
    """The facts each check reads, as the test sets them."""

    session: bool = True
    person: str = H
    writes: set[str] = field(default_factory=lambda: {"eng", "t"})
    declassifies: set[str] = field(default_factory=lambda: {"kb"})
    listed: set[ItemRef] = field(default_factory=lambda: {P, Q})
    off: set[str] = field(default_factory=set)
    items: tuple[ItemRef, ...] = (P,)
    # The items of a label set by id, past `items` for every other set.
    sets: dict[int, tuple[ItemRef, ...]] = field(default_factory=dict)
    controls_reads: list[list[Any]] = field(default_factory=list)
    document_reads: list[list[Any]] = field(default_factory=list)
    owner_reads: list[list[Any]] = field(default_factory=list)
    set_reads: int = 0
    # Each mirror, document and controls read: whether it was a decision statement and
    # whether it read with sequential consistency.
    scopes: list[tuple[bool, bool]] = field(default_factory=list)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    collection = {P.mirror: "kb", Q.mirror: "hr"}

    def scoped() -> None:
        w.scopes.append((ch.decision_reads_var.get(), ch.sequential_reads_active()))

    async def items_of_sets(org: str, wanted: Any) -> dict[Any, Any]:
        w.set_reads += 1
        held = {(ns, n): w.sets.get(n, w.items) for ns, n in wanted}
        return {pair: (pair[1] if items else 0, items) for pair, items in held.items()}

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace in w.writes

    async def declassifies(org: str, namespace: str) -> bool:
        return namespace in w.declassifies

    async def items_admitted(org: str, items: Any) -> frozenset[ItemRef]:
        return frozenset(i for i in items if i in w.listed)

    async def owners_of(keys: Any, *, live_only: bool) -> dict[tuple[str, str], str]:
        w.owner_reads.append(list(keys))
        scoped()
        return {(o, m): collection[m] for o, m in keys}

    async def documents(org: str, pairs: Any) -> dict[tuple[str, str], dict[str, Any]]:
        w.document_reads.append(list(pairs))
        scoped()
        return {
            (m, u): {"source_uri": u, "tags": [f"source_id:{m}"], "title": "Handbook"}
            for m, u in pairs
        }

    async def active_sources(org: str, namespaces: Any) -> list[dict[str, Any]]:
        return [
            {"namespace": c, "source_id": m, "name": f"{c}-wiki"}
            for m, c in collection.items()
            if c in namespaces
        ]

    async def read_controls_across(org: str, keys: Any) -> dict[Any, Any]:
        w.controls_reads.append(list(keys))
        scoped()
        sid = {c: m for m, c in collection.items()}
        return {
            k: {"source_id": sid[k[0]], "disclosure": "off" if k[0] in w.off else ""} for k in keys
        }

    monkeypatch.setattr(disclosure, "person_session", lambda: w.session)
    monkeypatch.setattr(disclosure.labels, "request_person", lambda: w.person)
    monkeypatch.setattr(disclosure.labels, "items_of_sets", items_of_sets)
    monkeypatch.setattr(disclosure.authz, "row_reach", row_reach)
    monkeypatch.setattr(disclosure.declassify, "declassifies", declassifies)
    monkeypatch.setattr(disclosure.namespace_labels, "items_admitted", items_admitted)
    monkeypatch.setattr(item_check.mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(item_check, "_documents", documents)
    monkeypatch.setattr(item_check, "source_id", lambda uri, tags: tags[0].split(":", 1)[1])
    monkeypatch.setattr(item_check.store, "active_sources", active_sources)
    monkeypatch.setattr(item_check.controls_store, "read_controls_across", read_controls_across)
    return w


def _facts(
    namespace: str,
    entries: list[str],
    label_set_id: int = 7,
    *,
    content: str = SHA,
    memory_type: str = "semantic",
    tags: tuple[str, ...] = (),
) -> disclosure.RowFacts:
    async def run() -> disclosure.RowFacts:
        with request_work.bind(request_work.RequestWork()):
            return await disclosure.row_facts(
                "acme",
                namespace,
                entries,
                label_set_id,
                MEMORY_ID,
                content,
                memory_type=memory_type,
                tags=tags,
            )

    return asyncio.run(run())


# Fails when a holder of every right is not offered Publish to the labelled row's own
# target, or when the target offered is not the one the row is written to.
def test_a_holder_on_its_dashboard_session_may_publish_a_labelled_row(world: World) -> None:
    assert _facts("eng~derived", LABELLED) == disclosure.RowFacts(
        can_disclose=True, disclosure_target="eng", can_share=False
    )


# Fails when Publish is offered off a person's own dashboard session (a CLI login, a
# personal agent, a bot, a delegated or acting-for call), or when such a call reads a
# labelled row's items, which can offer it nothing there.
def test_no_publish_off_the_dashboard(world: World) -> None:
    world.session = False
    assert _facts("eng~derived", LABELLED) == disclosure.NO_FACTS
    assert world.set_reads == 0


# Fails when the declassify role on the target stands in for the role on the item's
# collection.
def test_the_role_is_held_on_the_items_collection(world: World) -> None:
    world.declassifies = {"eng", "t"}
    assert not _facts("eng~derived", LABELLED).can_disclose


# Fails when a caller an item's list leaves out, or a source set to `off`, is offered
# Publish.
def test_each_item_admits_and_allows_it(world: World) -> None:
    world.listed = {Q}
    assert not _facts("eng~derived", LABELLED).can_disclose
    world.listed = {P, Q}
    world.off = {"kb"}
    assert not _facts("eng~derived", LABELLED).can_disclose


# Fails when a row whose label holds an audience person entry offers an action.
def test_an_audience_person_entry_offers_nothing(world: World) -> None:
    assert _facts("eng~derived", [*LABELLED, f"user:{H}"]) == disclosure.NO_FACTS


# Fails when a row of the caller's own kept in a target's shadow is not offered Publish to
# that target and Share, when Share outlives the item limit or writer on the target, or when
# a row its person cannot publish is not offered Request publication.
def test_a_kept_row_of_ones_own_in_a_target(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.person = X
    world.declassifies = {"kb"}
    assert _facts("t~derived", KEPT_X) == disclosure.RowFacts(
        can_disclose=True, disclosure_target="t", can_share=True
    )
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    world.items = (P, Q)
    world.declassifies = {"kb", "hr"}
    facts = _facts("t~derived", KEPT_X)
    assert facts.can_disclose and not facts.can_share
    world.writes = {"eng"}
    assert _facts("t~derived", KEPT_X) == disclosure.RowFacts(can_request_publication=True)


# Fails when the person's kept decision, or kept row tagged a decision, whose copy would be
# stored apart, or a labelled one rewritten in the shadow, is offered Publish or Request
# publication, which every disclosure of it refuses, or when any kind's row is offered
# Share, which revises it where it is stored and is refused for one in the shadow. One whose
# label names only its person, copied into the target, is offered Publish.
@pytest.mark.parametrize(
    ("memory_type", "tags"), [("decision", ()), ("semantic", ("decision",))], ids=["kind", "tagged"]
)
def test_a_kept_kind_row_stored_apart_offers_no_publication(
    world: World, memory_type: str, tags: tuple[str, ...]
) -> None:
    kind = {"memory_type": memory_type, "tags": tags}
    assert _facts("eng~derived", LABELLED, **kind) == disclosure.NO_FACTS
    world.person = X
    assert _facts("t~derived", KEPT_X, **kind) == disclosure.NO_FACTS
    assert _facts("t~derived", KEPT_X) == disclosure.RowFacts(
        can_disclose=True, disclosure_target="t", can_share=True
    )
    alone = [f"user:{X}#kept"]
    assert _facts("t~derived", alone, **kind) == disclosure.RowFacts(
        can_disclose=True, disclosure_target="t"
    )
    world.writes = {"eng"}
    assert _facts("t~derived", KEPT_X, **kind) == disclosure.NO_FACTS
    assert _facts("t~derived", KEPT_X) == disclosure.RowFacts(can_request_publication=True)


# Fails when the label a read serves with a row judges its facts by another type and tags
# than the row's own (`labels.view_of`): a kept decision offered Share or Publish, or a
# kept fact offered neither.
@pytest.mark.parametrize(
    ("memory_type", "tags", "offered"),
    [("decision", [], False), ("semantic", ["decision"], False), ("semantic", [], True)],
    ids=["kind", "tagged", "fact"],
)
def test_a_reads_label_judges_the_rows_own_type_and_tags(
    world: World, memory_type: str, tags: list[str], offered: bool
) -> None:
    from server.memory.app import labels

    world.person = X
    row = {
        "namespace": "t~derived",
        "input_namespaces": KEPT_X,
        "reach_removed": [],
        "label_set_id": 7,
        "memory_id": MEMORY_ID,
        "content_sha256": SHA,
        "memory_type": memory_type,
        "tags": tags,
    }

    async def run() -> Any:
        with request_work.bind(request_work.RequestWork()):
            return await labels.view_of("acme", row, disclosable=True)

    view = asyncio.run(run())
    assert view is not None and view.namespaces == ["t"]
    assert (view.can_share, view.can_disclose, view.can_request_publication) == (
        offered,
        offered,
        False,
    )


# Fails when another person's kept row offers an action, or when a row kept in the caller's
# personal collection, which has no target of its own, offers more than Request
# publication.
def test_no_target_offers_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _facts("t~derived", KEPT_X) == disclosure.NO_FACTS
    world.person = X
    world.writes = {"t", "personal-x"}
    monkeypatch.setattr(disclosure.sharing, "is_personal", lambda ns: ns == "personal-x")
    kept = ["personal-x", f"user:{X}#kept"]
    assert _facts("personal-x~derived", kept) == disclosure.RowFacts(can_request_publication=True)


# Fails when a row kept in the caller's personal collection, named in its own open request
# to `t`, is offered Share against the requested target (sharing such a row is a move), or
# is not offered Publish to `t`; or when a request on another version offers anything.
def test_a_personal_row_named_in_its_own_request_publishes_to_its_target(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.person = X
    monkeypatch.setattr(disclosure.sharing, "is_personal", lambda ns: ns == "personal-x")
    requested = {"personal-x~derived": (RequestedRow(MEMORY_ID, 7, SHA, "t"),)}

    async def requested_rows(org: str) -> Any:
        return requested

    monkeypatch.setattr(disclosure.namespace_labels, "requested_rows", requested_rows)
    kept = ["personal-x", f"user:{X}#kept"]
    assert _facts("personal-x~derived", kept) == disclosure.RowFacts(
        can_disclose=True, disclosure_target="t", can_share=False
    )
    assert _facts("personal-x~derived", kept, content="d" * 64) == disclosure.RowFacts(
        can_request_publication=True
    )


# Fails when the person of a row kept in a target's shadow, named in their own open request
# to another target, is judged against the row's own target, which they do not write, and so
# is not offered Publish to the requested one; or when one who writes the row's own target is
# offered another.
def test_a_kept_row_named_in_its_own_request_elsewhere_publishes_there(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.person = X
    world.writes = {"u"}
    requested = {"t~derived": (RequestedRow(MEMORY_ID, 7, SHA, "u"),)}

    async def requested_rows(org: str) -> Any:
        return requested

    monkeypatch.setattr(disclosure.namespace_labels, "requested_rows", requested_rows)
    assert _facts("t~derived", KEPT_X) == disclosure.RowFacts(
        can_disclose=True, disclosure_target="u"
    )
    world.writes = {"t", "u"}
    assert _facts("t~derived", KEPT_X) == disclosure.RowFacts(
        can_disclose=True, disclosure_target="t", can_share=True
    )


# Fails when a row that carries no item set, or one stored outside a shadow, offers an
# action.
def test_a_row_without_items_offers_nothing(world: World) -> None:
    assert _facts("eng~derived", LABELLED, label_set_id=0) == disclosure.NO_FACTS
    assert _facts("eng", LABELLED) == disclosure.NO_FACTS
    world.items = ()
    assert _facts("eng~derived", LABELLED) == disclosure.NO_FACTS


# Fails when a page of rows reads a source's controls more than once in a request.
def test_a_page_reads_each_sources_controls_once(world: World) -> None:
    world.items = (P, Q)
    world.declassifies = {"kb", "hr"}

    async def page() -> list[disclosure.RowFacts]:
        with request_work.bind(request_work.RequestWork()):
            return [
                await disclosure.row_facts("acme", "eng~derived", LABELLED, n, **FACT)
                for n in range(1, 51)
            ]

    facts = asyncio.run(page())
    assert all(f.can_disclose for f in facts)
    assert sum(len(keys) for keys in world.controls_reads) == 2
    assert len(world.controls_reads) <= 2


# Fails when a page whose rows draw on different items reads their documents or their
# mirrors once per row: the page reads them for all its rows together first.
def test_a_page_of_rows_on_different_items_reads_their_documents_once(world: World) -> None:
    world.declassifies = {"kb", "hr"}
    world.sets = {1: (P,), 2: (Q,)}
    rows = [
        {"namespace": "eng~derived", "input_namespaces": LABELLED, "label_set_id": n}
        for n in (1, 2)
    ]

    async def page() -> list[disclosure.RowFacts]:
        with request_work.bind(request_work.RequestWork()):
            await disclosure.prime_row_facts("acme", rows)
            return [
                await disclosure.row_facts("acme", "eng~derived", LABELLED, n, **FACT)
                for n in (1, 2)
            ]

    facts = asyncio.run(page())
    assert all(f.can_disclose for f in facts)
    assert world.document_reads == [sorted([(P.mirror, P.source_uri), (Q.mirror, Q.source_uri)])]
    assert len(world.owner_reads) == 1


# Fails when a page reads the documents or sources of a row with an item in a collection
# whose declassify role the caller does not hold: no such row may be offered Publish.
def test_a_page_reads_no_source_of_a_row_the_caller_cannot_declassify(world: World) -> None:
    world.sets = {1: (P,), 2: (Q,)}
    rows = [
        {"namespace": "eng~derived", "input_namespaces": LABELLED, "label_set_id": n}
        for n in (1, 2)
    ]

    async def page() -> list[bool]:
        with request_work.bind(request_work.RequestWork()):
            await disclosure.prime_row_facts("acme", rows)
            facts = [
                await disclosure.row_facts("acme", "eng~derived", LABELLED, n, **FACT)
                for n in (1, 2)
            ]
            return [f.can_disclose for f in facts]

    world.declassifies = set()
    assert asyncio.run(page()) == [False, False]
    assert world.document_reads == [] and world.controls_reads == []
    world.declassifies = {"kb"}
    assert asyncio.run(page()) == [True, False]
    assert world.document_reads == [[(P.mirror, P.source_uri)]]


# Fails when a fact that cannot be read offers an action: the row's item set, or its
# sources' controls, which leave Share alone.
def test_an_unread_fact_offers_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> Any:
        raise ConnectionError("store unreachable")

    world.person = X
    monkeypatch.setattr(item_check.controls_store, "read_controls_across", down)
    assert _facts("t~derived", KEPT_X) == disclosure.RowFacts(
        can_share=True, can_request_publication=True
    )
    monkeypatch.setattr(disclosure.labels, "items_of_sets", down)
    assert _facts("t~derived", KEPT_X) == disclosure.NO_FACTS


# Fails when a row's facts read as decision statements, which every page of the list
# path would pay for, or when a disclosure's own check is answered by those plain reads.
def test_a_rows_facts_read_plainly_and_a_decision_reads_again(world: World) -> None:
    async def run() -> tuple[disclosure.RowFacts, int, bool]:
        with request_work.bind(request_work.RequestWork()):
            facts = await disclosure.row_facts("acme", "eng~derived", LABELLED, 7, **FACT)
            shown = len(world.scopes)
            return facts, shown, await disclosure.may_disclose("acme", [P], decision=True)

    facts, shown, decided = asyncio.run(run())
    assert facts.can_disclose and decided
    assert shown and world.scopes[:shown] == [(False, False)] * shown
    assert world.scopes[shown:] == [(True, True)] * 3


# Fails when a writer check of the target that cannot be verified offers a disclosure or
# a share, or marks the read the server's: the row is served whole either way, and a kept
# row of the caller's own it cannot disclose offers a publication request.
def test_an_unverified_writer_check_offers_nothing_and_marks_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unverified(org: str, namespace: str, role: Any) -> None:
        return None

    async def run(namespace: str, entries: list[str]) -> tuple[disclosure.RowFacts, bool]:
        bag = request_work.RequestWork()
        with request_work.bind(bag):
            facts = await disclosure.row_facts("acme", namespace, entries, 7, **FACT)
        return facts, bag.answered_unverified

    world.person = X
    offered = disclosure.RowFacts(can_disclose=True, disclosure_target="t", can_share=True)
    assert asyncio.run(run("t~derived", KEPT_X)) == (offered, False)
    monkeypatch.setattr(disclosure.authz, "row_reach", unverified)
    requested = disclosure.RowFacts(can_request_publication=True)
    for namespace, entries, answer in (
        ("eng~derived", LABELLED, disclosure.NO_FACTS),
        ("t~derived", KEPT_X, requested),
    ):
        assert asyncio.run(run(namespace, entries)) == (answer, False)
