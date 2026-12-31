"""The gate's label step marks the answer the server's when it could not read the caller's
reach on a label's namespace (`namespace_labels._held`). The checks of the namespaces a
read names or covers (`readable._gated`) and the role checks that decide which field
classes a read shows of namespaces the caller names or is served (`field_access.held`,
through `field_masking.masking_for`) keep that mark through the private work a request
with a mirror runs its page reads in (`fail_closed.keeping_unverified`). The masking of
an answer's nested models and edges (`field_masking._page`) leaves it dropped there: an
edge is masked under items a link read found past rows the caller may not read."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, namespace_labels
from server.core import request_work
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError

ORG = "acme"
# The namespace whose label's reach could not be read.
HIDDEN = "hidden"


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Iterator[request_work.RequestWork]:
    """A request whose every check of `HIDDEN` stops at a label step that could not read
    the caller's reach on the label's namespace, and admits any other namespace."""
    monkeypatch.setattr(namespace_labels, "_caller_reads", AsyncMock(return_value=None))

    async def check(*a: Any, **k: Any) -> None:
        namespace = k.get("namespace", a[3] if len(a) > 3 else "")
        if namespace != HIDDEN:
            return
        assert await namespace_labels._held(cast(Any, None), ORG, "labels") == "unverified"
        e = PermissionError("refused")
        e.unverified = True  # type: ignore[attr-defined]
        raise e

    monkeypatch.setattr(authz, "check_authorized", check)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        yield bag


def _classed(mp: pytest.MonkeyPatch) -> None:
    """`HIDDEN` declares a field with a class, which the caller reads there only as an
    admin of it: the real `field_access.held` asks the gate whether it is one."""
    from server.auth import field_access
    from server.core.field_classes import Declaration, OrgClasses
    from server.knowledge.app import field_masking
    from server.knowledge.store import field_classes as store

    declared = [Declaration(HIDDEN, "customer", "customer_id", "facet:tickets/customer")]
    mp.setattr(field_masking, "org_classes", AsyncMock(return_value=OrgClasses.build(declared)))
    mp.setattr(field_access, "current_auth", object)
    mp.setattr(field_access, "_listed", AsyncMock(return_value=frozenset()))
    mp.setattr(field_access, "_through", lambda auth, bot: [])
    mp.setattr(store, "item_values", AsyncMock(return_value=[]))


class _Stop(Exception):
    """Raised by the step after the masking, which the case does not need."""


async def _named_lenient(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import readable

    assert await readable.readable_subset(ORG, "team", [HIDDEN]) == ["team"]


async def _named_strict(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import readable

    with pytest.raises(AuthInsufficientError):
        await readable.readable_namespaces(ORG, "team", [HIDDEN])


async def _facet_counts(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import facet_reads
    from server.knowledge.store import document_facets

    _classed(mp)
    found = SimpleNamespace(mirrors=[], where="", params={}, partial=None)
    mp.setattr(facet_reads, "count_set", AsyncMock(return_value=found))
    counts = AsyncMock(return_value=[])
    mp.setattr(document_facets, "counts", counts)
    q = SimpleNamespace(org=ORG, namespaces=(HIDDEN,))
    ask = SimpleNamespace(count_fields=("customer",), count_values=None)
    await facet_reads.counts(cast(Any, q), cast(Any, ask), None)
    assert counts.await_args is not None
    assert counts.await_args.kwargs["masked"] == [(HIDDEN, "customer")]


async def _facet_query(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import facet_reads
    from server.knowledge.domain import facet_query

    _classed(mp)
    mp.setattr(facet_query, "only_dataset", lambda plan: None)
    mp.setattr(facet_reads, "_selected_sources", AsyncMock(return_value={}))
    mp.setattr(facet_reads, "declared_of", AsyncMock(return_value={}))
    columns: list[str] = []

    def resolve(plan: Any, known: Any, *, hidden: Any) -> Any:
        columns.extend(hidden)
        raise _Stop

    mp.setattr(facet_query, "resolve_facets", resolve)
    dataset = SimpleNamespace(sources=None, kinds=None)
    asked = SimpleNamespace(org=ORG, namespace=HIDDEN, datasets=[dataset])
    with pytest.raises(_Stop):
        await facet_reads.query(cast(Any, asked), {})
    assert columns == ["customer"]


async def _refuse_hidden(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import field_masking

    _classed(mp)
    with pytest.raises(AuthInsufficientError):
        await field_masking.refuse_hidden(ORG, [HIDDEN], "knowledge.query")


async def _refuse_classed_items(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import field_masking

    _classed(mp)
    await field_masking.refuse_classed_items(ORG, [(HIDDEN, "t/1")], "knowledge.synthesize")


async def _masked_texts(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import field_masking

    _classed(mp)
    got = await field_masking.masked_texts(ORG, [((HIDDEN, "t/1"), "a ticket")], "search")
    assert [m.text for m in got] == ["a ticket"]


async def _live_results(mp: pytest.MonkeyPatch) -> None:
    from server.core.field_classes import MASKED
    from server.knowledge.app import field_masking
    from server.live.domain.model import LegResult, ResultTable

    _classed(mp)
    rows = (("ACME-7",),)
    table = ResultTable(columns=(("customer", "String"),), rows=rows, total=1, total_exact=True)
    leg = LegResult(
        id="l1",
        namespace=HIDDEN,
        registration_id="r1",
        source_name="db",
        engine="clickhouse",
        operation_id="op",
        credential_mode="service",
        state="ok",  # type: ignore[arg-type]
        reason=None,
        rows=1,
        bytes=0,
        locators=(),
        table=table,
    )
    (out,) = await field_masking.mask_live_results([(ORG, leg)])
    assert out.table is not None and out.table.rows == ((MASKED,),)


async def _link_graph_markdown(mp: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import link_graph
    from server.knowledge.store import document_parses

    _classed(mp)
    mp.setattr(document_parses, "link_targets", AsyncMock(return_value={}))
    hit = SimpleNamespace(_stored_at=None, namespace=HIDDEN, source_uri="t/1", revision=1)
    assert await link_graph._markdown(ORG, [cast(Any, hit)]) == {(HIDDEN, "t/1"): []}


_KEPT: dict[str, Callable[[pytest.MonkeyPatch], Awaitable[None]]] = {
    "named_lenient": _named_lenient,
    "named_strict": _named_strict,
    "facet_counts": _facet_counts,
    "facet_query": _facet_query,
    "refuse_hidden": _refuse_hidden,
    "refuse_classed_items": _refuse_classed_items,
    "masked_texts": _masked_texts,
    "live_results": _live_results,
    "link_graph_markdown": _link_graph_markdown,
}


@pytest.mark.parametrize("site", sorted(_KEPT))
async def test_a_label_step_unverified_over_a_named_or_served_namespace_marks_through_private_work(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """Fails when the private work a mirrored request runs its page reads in drops the
    label step's mark of a check over a namespace the read names or serves: the read left
    a name out, refused it, or showed a field class masked, and the ledger would count
    that answer as whole."""
    with private_work():
        await _KEPT[site](monkeypatch)
    assert work.answered_unverified


@pytest.mark.parametrize("hidden_asserter", [True, False])
async def test_an_edge_masked_under_a_found_item_leaves_the_request_unmarked_whether_it_exists(
    work: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, hidden_asserter: bool
) -> None:
    """`field_masking._page` masks an edge under the items asserting its link, which a
    link read found past rows the caller may not read. One stored in a namespace whose
    label's reach could not be read leaves the answer as it reads without it, and the
    request unmarked under private work, so neither tells whether such an item exists."""
    from server.knowledge.api.models_links import GraphEdge
    from server.knowledge.app import field_masking

    _classed(monkeypatch)
    edge = GraphEdge.model_validate(
        {
            "from": "t/1",
            "to": "t/2",
            "relation": "mentions",
            "direction": "out",
            "authority": "strong",
            "basis": "stated",
            "asserters": ["stated:text"],
            "attributes": {"note": "ACME-7 called"},
            "hop": 1,
        }
    )
    edge._masked_under = (("team", "t/1"), *([(HIDDEN, "t/9")] if hidden_asserter else []))
    with private_work():
        await field_masking.mask_answers(ORG, [(("team", "t/1"), edge)], "search")
    assert edge.attributes == {"note": "ACME-7 called"}
    assert not work.answered_unverified
