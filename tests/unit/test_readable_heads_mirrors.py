"""`document_reads.readable_heads`, which a write's label reads the documents it cites
through: the newest head under the namespace or its derived shadow, read when it holds a
label set, that the writer's label scope admits, a scope that checks the items of the sets
the shadow's heads carry alone; else the newest admitted copy of a mirror the namespace
marks, every copy checked from metadata together and each mirror's heads read once, with
no text read and no mirror noted as served."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import (
    LabelSetsPastBound,
    LabelStateUnavailable,
    ShadowSet,
    ShadowSets,
)
from server.core import label_scope, naming, per_item_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness, document_reads, source_access, source_documents
from server.knowledge.app.source_access import Admitted
from server.knowledge.store import documents as documents_repo

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
MIRROR_A, MIRROR_B = "acl-a", "acl-b"
OWN, ONE, TWO = "guide.md", "plan.md", "notes.md"
# The store's head read as written, before the fixture replaces it.
_store_head_reach = documents_repo.head_reach


def _head(namespace: str, uri: str, **label: Any) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "namespace": namespace,
        "version": 1,
        "superseded_at": None,
        "revision": 1,
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": [],
        **label,
    }


# The columns of a document stored in the shadow under label set 7, which names `hr`.
LABELLED = {"label_set_id": 7, "input_namespaces": ["hr#0"], "version": 2}
# The shadow's live label sets: 7, and 8, which names `fin`.
SETS = (ShadowSet(7, ("hr#0",)), ShadowSet(8, ("fin#0",)))


def _copy(mirror: str, uri: str, at: int) -> Admitted:
    return Admitted(
        namespace=NS,
        candidate={"namespace": mirror, "source_uri": uri},
        document={"version": 1, "revision": 1, "ingested_at": datetime(2026, 1, at, tzinfo=UTC)},
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "heads": {NS: {OWN}},
        # The columns of a head that differ from `_head`'s defaults, by (namespace, address).
        "labelled": {},
        "scope": LabelScope(targets=(NS,)),
        # The shadow's loaded label sets, none by default, those a read by id finds that
        # the loaded ones lack, the ids each such read asked for, and the sets each scope
        # checked.
        "sets": (),
        "by_id": {},
        "by_id_asked": [],
        "checked": [],
        "admitted": [],
        "checks": [],
        "head_reads": [],
        "failed": False,
    }
    plan = SimpleNamespace(
        org=ORG,
        marked=True,
        failed=False,
        unread=False,
        discovery_sources={(MIRROR_A, "s1"): NS, (MIRROR_B, "s2"): NS, ("acl-c", "s3"): "other"},
    )
    state["plan"] = plan

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    async def head_reach(org: str, namespace: str, uris: list[str]) -> dict[str, Any]:
        state["head_reads"].append((namespace, sorted(uris)))
        held = state["heads"].get(namespace, set())
        return {
            u: _head(namespace, u, **state["labelled"].get((namespace, u), {}))
            for u in uris
            if u in held
        }

    async def scope(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        state["checked"].append(per_item_scope.current().checked_sets)
        return state["scope"]

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(state["sets"] if s == SHADOW else ()) for s in shadows}

    async def live_sets_by_id(org: str, shadow: str, ids: Any) -> tuple[ShadowSet, ...]:
        state["by_id_asked"].append(sorted(ids))
        return tuple(state["by_id"][i] for i in sorted(ids) if i in state["by_id"])

    async def prepare(org: str, names: Any) -> Any:
        return plan

    async def admitted_copies(plan: Any, namespace: str, copies: list[Any]) -> list[Admitted]:
        state["checks"].append(sorted(copies))
        plan.failed = plan.unread = state["failed"]
        return [] if state["failed"] else state["admitted"]

    async def no_get(*_: Any, **__: Any) -> Any:
        raise AssertionError("a copy's text was read")

    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(documents_repo, "head_reach", head_reach)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "live_sets_by_id", live_sets_by_id)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(source_documents, "get", no_get)
    return state


async def test_the_copies_of_every_missing_address_are_checked_together(
    world: dict[str, Any],
) -> None:
    """Fails when an address the namespace does not hold reads its copy's text, one
    address at a time, or reads a mirror's heads once per address."""
    newer, older = f"{ONE}#s2", f"{ONE}#s1"
    world["admitted"] = [
        _copy(MIRROR_A, older, 1),
        _copy(MIRROR_B, newer, 2),
        _copy(MIRROR_A, f"{TWO}#s1", 1),
    ]
    world["heads"].update({MIRROR_A: {older, f"{TWO}#s1"}, MIRROR_B: {newer}})
    got = await document_reads.readable_heads(ORG, NS, [OWN, ONE, TWO])
    assert sorted((h["namespace"], h["source_uri"]) for h in got) == [
        (MIRROR_A, f"{TWO}#s1"),
        (MIRROR_B, newer),
        (NS, OWN),
    ]
    assert world["checks"] == [
        sorted(
            [(MIRROR_A, f"{ONE}#s1"), (MIRROR_A, f"{TWO}#s1")]
            + [(MIRROR_B, f"{ONE}#s2"), (MIRROR_B, f"{TWO}#s2")]
        )
    ]
    assert world["head_reads"] == [
        (NS, sorted([OWN, ONE, TWO])),
        (SHADOW, sorted([OWN, ONE, TWO])),
        (MIRROR_A, [f"{TWO}#s1"]),
        (MIRROR_B, [newer]),
    ]


async def test_an_address_no_copy_admits_is_left_out(world: dict[str, Any]) -> None:
    got = await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert [h["source_uri"] for h in got] == [OWN]
    assert world["head_reads"] == [(NS, sorted([OWN, ONE])), (SHADOW, sorted([OWN, ONE]))]


async def test_an_unread_mirror_check_refuses(world: dict[str, Any]) -> None:
    """Fails when a mirror whose check could not be read answers its copy as missing,
    which would label the write without the document the caller may read."""
    world["failed"] = True
    with pytest.raises(LabelStateUnavailable):
        await document_reads.readable_heads(ORG, NS, [OWN, ONE])


@pytest.mark.parametrize(
    ("scope", "refused"),
    [
        pytest.param(
            LabelScope(targets=(NS,), shadows_unread=True),
            LabelStateUnavailable,
            id="label sets unread",
        ),
        pytest.param(
            LabelScope(targets=(NS,), items_unchecked=True),
            LabelStateUnavailable,
            id="items unchecked",
        ),
        pytest.param(
            LabelScope(targets=(NS,), summary_unread=True, removals_unverified=True),
            LabelStateUnavailable,
            id="removals unread",
        ),
        pytest.param(
            LabelScope(targets=(NS,), unheld={NS: ("s#1",)}, removals_unverified=True),
            LabelStateUnavailable,
            id="lapsed removal unverified",
        ),
        pytest.param(
            LabelScope(targets=(NS,), items_past_bound=True),
            LabelSetsPastBound,
            id="cited sets past a bound",
        ),
    ],
)
async def test_a_scope_that_may_leave_out_a_cited_document_refuses(
    world: dict[str, Any], scope: LabelScope, refused: type[Exception]
) -> None:
    """Fails when a scope that may leave out a document another read of the caller serves
    answers it as missing: a labelled document, or one carrying a removal the caller
    holds, would label the write with nothing. That is a scope whose label sets, a grant
    one names, its removals or a lapsed removal's gate check went unread, or whose cited
    set of items was refused unchecked, each refused as a read a retry may pass, or past a
    bound, which the same write meets again. No mirror is read for the address."""
    world["scope"] = scope
    world["sets"] = SETS
    world["heads"][SHADOW] = {ONE}
    world["labelled"][(SHADOW, ONE)] = LABELLED
    with pytest.raises(LabelStateUnavailable) as e:
        await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert type(e.value) is refused
    assert world["checks"] == []


async def test_a_document_stored_in_the_derived_shadow_is_read_with_its_label(
    world: dict[str, Any],
) -> None:
    """Fails when the read leaves out the namespace's derived shadow, where a document
    stored under a label lives: a write that cites it would carry none of its label, and a
    reader without that label would read what was drawn from it. Found there, the address
    reads no mirror."""
    world["scope"] = LabelScope(targets=(NS,), shadows={SHADOW: (7,)})
    world["sets"] = SETS
    world["heads"][SHADOW] = {ONE}
    world["labelled"][(SHADOW, ONE)] = LABELLED
    got = await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert sorted(got, key=lambda h: h["source_uri"]) == [
        _head(NS, OWN),
        _head(SHADOW, ONE, **LABELLED),
    ]
    assert world["head_reads"] == [(NS, sorted([OWN, ONE])), (SHADOW, sorted([OWN, ONE]))]
    assert world["checks"] == []


async def test_the_scope_checks_the_items_of_the_sets_the_shadows_heads_carry_alone(
    world: dict[str, Any],
) -> None:
    """Fails when the scope checks the items of the shadow's other sets, whose bounds would
    then decide whether a cited document is read, or when a shadow whose loaded sets hold
    none is left unread: its first set may have been stored since they were loaded, and
    the set a head there carries is read by its id. A set the loaded ones hold is not."""
    world["heads"][SHADOW] = {ONE}
    world["labelled"][(SHADOW, ONE)] = LABELLED
    world["by_id"] = {7: SETS[0]}
    await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert world["head_reads"] == [(NS, sorted([OWN, ONE])), (SHADOW, sorted([OWN, ONE]))]
    # The request's own scope, which the withhold is judged under as `knowledge.get`
    # judges it, is built outside the block (None); the block's first build, which the
    # cited heads' removals are judged by, checks no set.
    assert set(world["checked"]) == {None, frozenset(), frozenset({(SHADOW, 7)})}
    assert world["by_id_asked"] == [[7]]
    world["sets"], world["checked"] = SETS, []
    await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert set(world["checked"]) == {None, frozenset(), frozenset({(SHADOW, 7)})}
    assert world["by_id_asked"] == [[7]]


async def test_the_newer_head_under_either_name_is_read(world: dict[str, Any]) -> None:
    """Fails when the read answers an address held under both names by another head than
    the newer one the scope admits, which `knowledge.get` serves."""
    world["scope"] = LabelScope(targets=(NS,), shadows={SHADOW: (7,)})
    world["sets"] = SETS
    world["heads"][SHADOW] = {OWN}
    world["labelled"][(SHADOW, OWN)] = LABELLED
    assert await document_reads.readable_heads(ORG, NS, [OWN]) == [_head(SHADOW, OWN, **LABELLED)]
    world["labelled"][(NS, OWN)] = {"version": 3}
    assert await document_reads.readable_heads(ORG, NS, [OWN]) == [_head(NS, OWN, version=3)]


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(LabelScope(targets=(NS,)), id="no set of the shadow"),
        pytest.param(LabelScope(targets=(NS,), shadows={SHADOW: (8,)}), id="another set"),
    ],
)
@pytest.mark.parametrize(
    "held",
    [
        pytest.param(ONE, id="an address the namespace does not hold"),
        pytest.param(OWN, id="newer than the namespace's head"),
    ],
)
async def test_a_shadow_head_the_scope_does_not_admit_reads_as_a_missing_one(
    world: dict[str, Any], scope: LabelScope, held: str
) -> None:
    """Fails when a shadow head the request's label scope leaves out is answered, or
    changes what the read does: an address the namespace does not hold then reads its
    mirrors' copies, one it holds answers the namespace's older head (not the newest head
    left out after the pick), and the same statements run in the same order as when the
    shadow holds nothing, so nothing the caller sees depends on a document its labels
    hide."""
    world["scope"] = scope
    world["sets"] = SETS
    world["heads"][SHADOW] = set()
    missing = await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    calls = (list(world["head_reads"]), list(world["checks"]))
    world["head_reads"].clear()
    world["checks"].clear()
    world["heads"][SHADOW] = {held}
    world["labelled"][(SHADOW, held)] = LABELLED
    hidden = await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert hidden == missing == [_head(NS, OWN)]
    assert (world["head_reads"], world["checks"]) == calls


async def test_the_shadows_statements_count_in_no_work_of_the_request(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the shadow's head read counts its statements on the request: what it
    costs depends on what the shadow holds (`documents._newest`), so a hidden head would
    change the call's `Server-Timing` counts and bytes. The namespace's own read counts as
    before. The heads are read through the store, each name's in one statement of
    `loom.documents` that finds 100 bytes for each row."""
    world["scope"] = LabelScope(targets=(NS,), shadows={SHADOW: (8,)})
    world["sets"] = SETS

    async def read(
        org: str, namespace: str, uris: list[str], include_superseded: bool, *_: Any
    ) -> list[dict[str, Any]]:
        held = world["heads"].get(namespace, set())
        found = [
            _head(namespace, u, **world["labelled"].get((namespace, u), {}))
            for u in uris
            if u in held
        ]
        request_work.note_ch_summary(
            {"read_rows": len(found), "read_bytes": 100 * len(found), "elapsed_ns": 1000}
        )
        return found

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(documents_repo, "head_reach", _store_head_reach)
    monkeypatch.setattr(documents_repo, "_read", read)

    async def counted(shadow: set[str]) -> tuple[int, int, int, int]:
        world["heads"][SHADOW] = shadow
        bag = request_work.RequestWork()
        with request_work.http_owner({}), request_work.bind(bag):
            await document_reads.readable_heads(ORG, NS, [OWN, ONE])
        return bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements

    world["labelled"][(SHADOW, ONE)] = LABELLED
    assert await counted({ONE}) == await counted(set()) == (1, 1, 100, 0)
