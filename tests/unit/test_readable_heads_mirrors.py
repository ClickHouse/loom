"""`document_reads.readable_heads`, which a write's label reads the documents it cites
through: the newest head under the namespace or its derived shadow that the request's
label scope admits, else the newest admitted copy of a mirror the namespace marks, every
copy checked from metadata together and each mirror's heads read once, with no text read
and no mirror noted as served."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness, document_reads, source_access, source_documents
from server.knowledge.app.source_access import Admitted
from server.knowledge.store import documents as documents_repo

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
MIRROR_A, MIRROR_B = "acl-a", "acl-b"
OWN, ONE, TWO = "guide.md", "plan.md", "notes.md"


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
        found = {
            u: _head(namespace, u, **state["labelled"].get((namespace, u), {}))
            for u in uris
            if u in held
        }
        # One statement, and under the Postgres authority one more for each head found
        # (`documents._newest`), on the request's counted work.
        request_work.note_ch_summary(
            {"read_rows": len(found), "read_bytes": 100 * len(found), "elapsed_ns": 1000}
        )
        for _ in found:
            request_work.note_pg_statement(1.0)
        return found

    async def scope(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        return state["scope"]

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
        (MIRROR_A, [f"{TWO}#s1"]),
        (MIRROR_B, [newer]),
    ]


async def test_an_address_no_copy_admits_is_left_out(world: dict[str, Any]) -> None:
    got = await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert [h["source_uri"] for h in got] == [OWN]
    assert world["head_reads"] == [(NS, sorted([OWN, ONE]))]


async def test_an_unread_mirror_check_refuses(world: dict[str, Any]) -> None:
    """Fails when a mirror whose check could not be read answers its copy as missing,
    which would label the write without the document the caller may read."""
    world["failed"] = True
    with pytest.raises(LabelStateUnavailable):
        await document_reads.readable_heads(ORG, NS, [OWN, ONE])


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(LabelScope(targets=(NS,), shadows_unread=True), id="label sets unread"),
        pytest.param(LabelScope(targets=(NS,), items_unchecked=True), id="items unchecked"),
        pytest.param(
            LabelScope(targets=(NS,), items_past_bound=True, items_past_shared_bound=True),
            id="item rows spent by other reads",
        ),
        pytest.param(
            LabelScope(targets=(NS,), summary_unread=True, removals_unverified=True),
            id="removals unread",
        ),
        pytest.param(
            LabelScope(targets=(NS,), unheld={NS: ("s#1",)}, removals_unverified=True),
            id="lapsed removal unverified",
        ),
    ],
)
async def test_a_scope_that_could_not_read_the_label_sets_whole_refuses(
    world: dict[str, Any], scope: LabelScope
) -> None:
    """Fails when a scope that may leave out a row the caller reads answers it as
    missing: a labelled document the caller may read, or one carrying a removal the caller
    holds, would label the write with nothing. That is a scope whose label sets, a grant
    one names, its removals or a lapsed removal's gate check went unread, or whose set of
    items was refused unchecked or past item rows the request's other reads spent. It
    refuses before any head is read."""
    world["scope"] = scope
    world["heads"][SHADOW] = {ONE}
    world["labelled"][(SHADOW, ONE)] = LABELLED
    with pytest.raises(LabelStateUnavailable):
        await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert world["head_reads"] == [] and world["checks"] == []


async def test_a_set_past_its_own_bound_reads_as_before(world: dict[str, Any]) -> None:
    """Fails when a set past a bound the namespace's own sets pass refuses the read: every
    read refuses it again, so its rows are ones the caller may not read, and a refusal
    would stop every write that cites the namespace for good."""
    world["scope"] = LabelScope(targets=(NS,), items_past_bound=True)
    assert await document_reads.readable_heads(ORG, NS, [OWN]) == [_head(NS, OWN)]


async def test_a_document_stored_in_the_derived_shadow_is_read_with_its_label(
    world: dict[str, Any],
) -> None:
    """Fails when the read leaves out the namespace's derived shadow, where a document
    stored under a label lives: a write that cites it would carry none of its label, and a
    reader without that label would read what was drawn from it. Found there, the address
    reads no mirror."""
    world["scope"] = LabelScope(targets=(NS,), shadows={SHADOW: (7,)})
    world["heads"][SHADOW] = {ONE}
    world["labelled"][(SHADOW, ONE)] = LABELLED
    got = await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert sorted(got, key=lambda h: h["source_uri"]) == [
        _head(NS, OWN),
        _head(SHADOW, ONE, **LABELLED),
    ]
    assert world["head_reads"] == [(NS, sorted([OWN, ONE])), (SHADOW, sorted([OWN, ONE]))]
    assert world["checks"] == []


async def test_the_newer_head_under_either_name_is_read(world: dict[str, Any]) -> None:
    """Fails when the read answers an address held under both names by another head than
    the newer one the scope admits, which `knowledge.get` serves."""
    world["scope"] = LabelScope(targets=(NS,), shadows={SHADOW: (7,)})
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
    world: dict[str, Any],
) -> None:
    """Fails when the shadow's head read counts its statements on the request: under the
    Postgres authority a head found there takes more statements (`documents._newest`), so
    a hidden one would change the call's `Server-Timing` counts and bytes. The
    namespace's own read counts as before."""
    world["scope"] = LabelScope(targets=(NS,), shadows={SHADOW: (8,)})

    async def counted(shadow: set[str]) -> tuple[int, int, int, int]:
        world["heads"][SHADOW] = shadow
        bag = request_work.RequestWork()
        with request_work.bind(bag):
            await document_reads.readable_heads(ORG, NS, [OWN, ONE])
        return bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements

    world["labelled"][(SHADOW, ONE)] = LABELLED
    assert await counted({ONE}) == await counted(set()) == (1, 1, 100, 1)
