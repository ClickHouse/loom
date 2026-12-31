"""The documents resting on a decision, as decision.record, decision.outcome and
memory.backlinks name them: readable ones only, listed up to a cap and counted, and the
sentence an answer's `next` carries."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import resting_documents as rd
from server.memory.api.models_decision import RestingDocumentOut
from tests.unit import receipt_fakes

_D = "decision:0123456789abcdef"
_E = "decision:fedcba9876543210"


async def test_lists_twenty_readable_and_counts_readable_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents

    pages = [("docs", f"page-{i:02}.md") for i in range(22)] + [
        ("private", f"page-{i}.md") for i in range(3)
    ]
    removed = ("docs", "page-07.md")
    untitled = ("docs", "page-03.md")  # deleted after its head was read
    asked: dict[str, Any] = {}
    classes = {"page-01.md": "external", "page-02.md": "asserted"}

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        asked["pages"] = (org, namespace, list(keys), limit)
        return pages

    async def readable(org, targets):
        return {t for t in targets if t[0] != "private"}

    async def document_heads(org, targets, *, deleted=False):
        asked["heads"] = list(targets)
        return {t: object() for t in targets if t != removed}

    async def page_documents(org, addresses, **kw):
        asked["titles"] = list(addresses)
        return [
            {
                "namespace": ns,
                "source_uri": uri,
                "title": "" if uri == "page-00.md" else uri.upper(),
                "revision": 1,
                # a synced page, one written in Loom, and the rest written before
                # documents stored a class
                "source_class": classes.get(uri, ""),
            }
            for ns, uri in addresses
            if (ns, uri) != untitled
        ]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable_rows", readable)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)
    out = await rd.resting_documents("o", "n", [_D])
    assert asked["pages"] == ("o", "n", [_D], rd.RESTING_COUNTED)
    # 25 pages: 3 in a namespace the caller cannot read, 1 deleted. The heads of the
    # readable ones decide the live ones and the count; titles are read for those listed.
    live = [p for p in pages[:22] if p != removed]
    assert asked["heads"] == pages[:22] and asked["titles"] == live[:20]
    assert out.total == 21 and len(out.listed) == rd.RESTING_LISTED == 20
    assert [(d.namespace, d.source_uri) for d in out.listed] == live[:20]
    # A document with no title, or one the titles read no longer finds, is named by its
    # source_uri.
    assert out.listed[0] == RestingDocumentOut(
        namespace="docs", source_uri="page-00.md", title="page-00.md"
    )
    assert out.listed[1].title == "PAGE-01.MD" and out.listed[3].title == "page-03.md"
    # A title names its document's copied class, so the fence reaches a synced page's
    # title, and one of no stored class reads as copied; a source_uri names none.
    assert [d.source_class for d in out.listed[:5]] == ["", "external", "", "", "imported"]


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[dict[str, Any]]]]:
    yield from receipt_fakes.captured_inserts(monkeypatch)


async def test_a_listed_document_is_receipted_at_the_revision_its_title_was_read_from(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    """decision.record's receipts of the documents it lists: each at the revision of the
    row its title was read from, and one the titles read missed at 0, not recorded, so
    every listed document has one."""
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents
    from server.memory.app import after_write
    from server.memory.app.read_receipts import records_receipts, resting_items
    from server.memory.domain.read_receipts import DOCUMENT

    pages = [("docs", "a.md"), ("docs", "gone.md")]

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        return pages

    async def readable(org, targets):
        return set(targets)

    async def document_heads(org, targets, *, deleted=False):
        return {t: object() for t in targets}

    async def page_documents(org, addresses, **kw):
        return [{"namespace": "docs", "source_uri": "a.md", "title": "A", "revision": 4}]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable_rows", readable)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)

    @records_receipts(resting_items)
    async def record(_input: Any) -> Any:
        resting = await rd.resting_documents("o", "n", [_D])
        return SimpleNamespace(resting_documents=resting.listed)

    await record(receipt_fakes.INPUT)
    await after_write.drain()
    assert sorted(receipt_fakes.receipts_of(written)) == [
        receipt_fakes.receipt(DOCUMENT, "docs", "a.md", 4),
        receipt_fakes.receipt(DOCUMENT, "docs", "gone.md", 0),
    ]


async def test_no_resting_page_reads_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links

    async def resting_pages(*_a: Any, **_k: Any) -> list:
        return []

    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no page, no further read")

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable_rows", never)
    assert await rd.resting_documents("o", "n", [_D]) == rd.NONE_RESTING


async def test_a_namespace_whose_every_resting_page_is_withheld_counts_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check of the resting pages counts in the request: a page of `ops`
    that a read of `ops` leaves out rests on the decision, and the gate's check of `ops`
    and the read of its withheld copies would count in the request's `Server-Timing` and
    ledger row, which a world without that page leaves alone."""
    from server.auth import authz
    from server.core import request_work
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents
    from server.observability.event_args import request_work_columns
    from server.transport.http import server_timing_header

    pages = [("docs", "a.md")]
    withheld = ("ops", "withheld.md")

    def statement() -> None:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 4096, "elapsed_ns": 10**6})

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        return list(pages)

    async def claims(auth, role, org, namespace, **_):
        statement()  # the gate's reads
        return False

    async def served(org, namespace, uris, **_):
        statement()
        return [u for u in uris if (namespace, u) != withheld]

    async def document_heads(org, targets, *, deleted=False):
        return {t: object() for t in targets}

    async def page_documents(org, addresses, **kw):
        return [
            {"namespace": ns, "source_uri": uri, "title": uri, "revision": 1}
            for ns, uri in addresses
        ]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(authz, "_check_authorized_claims", claims)
    monkeypatch.setattr(link_targets.copy_freshness, "served", served)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)

    async def figures() -> tuple[Any, str, dict[str, str]]:
        with request_work.http_owner({}):
            bag = request_work.begin()
            out = await rd.resting_documents("o", "n", [_D])
            header = server_timing_header(9, 8, narrowed=False)
        return out, header, request_work_columns(bag)

    without = await figures()
    pages.append(withheld)
    got = await figures()

    assert [(d.namespace, d.source_uri) for d in got[0].listed] == [("docs", "a.md")]
    assert got == without


@pytest.mark.parametrize(
    "hidden",
    [("ops", "withheld.md"), ("docs~derived", "labelled.md")],
    ids=["unreached", "labelled"],
)
async def test_a_resting_page_the_caller_may_not_read_moves_no_figure(
    monkeypatch: pytest.MonkeyPatch, hidden: tuple[str, str]
) -> None:
    """Fails when the read of the resting pages counts in the request: a page of a
    namespace the caller does not reach, or a labelled page of the derived shadow, that
    rests on the decision adds a row to that read, and the request's `Server-Timing` and
    ledger row would hold it, which a world without that page leaves alone. The heads and
    titles of the pages the caller reads stay counted."""
    from server.core import request_work
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents
    from server.observability.event_args import request_work_columns
    from server.transport.http import server_timing_header

    pages = [("docs", "a.md")]

    def read(rows: int) -> None:
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 64 * rows, "elapsed_ns": 10**6}
        )

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        read(len(pages))
        return list(pages)

    async def readable(org, targets):
        return {t for t in targets if t[0] == "docs"}

    async def document_heads(org, targets, *, deleted=False):
        read(len(targets))
        return {t: object() for t in targets}

    async def page_documents(org, addresses, **kw):
        read(len(addresses))
        return [
            {"namespace": ns, "source_uri": uri, "title": uri, "revision": 1}
            for ns, uri in addresses
        ]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable_rows", readable)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)

    async def figures() -> tuple[Any, str, dict[str, str]]:
        with request_work.http_owner({}):
            bag = request_work.begin()
            out = await rd.resting_documents("o", "n", [_D])
            header = server_timing_header(9, 8, narrowed=False)
        return out, header, request_work_columns(bag)

    without = await figures()
    pages.append(hidden)
    got = await figures()

    assert [(d.namespace, d.source_uri) for d in got[0].listed] == [("docs", "a.md")]
    assert got == without
    assert got[2]["out_ch_statements"] == "2"  # the readable page's head and title


@pytest.mark.parametrize("hidden", ["hr", "hr~derived"], ids=["unreached", "labelled"])
async def test_documents_the_caller_may_not_read_take_no_place_among_those_counted(
    monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the documents the caller may not read take places among those counted:
    1,000 documents of `team` the caller reads rest on the decision, and 400 of a
    namespace it does not reach, or of a derived shadow, sort before them. Read 1,000 from
    the first, the hidden ones would take 400 of the places, and the total, the `next`
    sentence and the counted heads read would name 600 where a world without them names
    1,000."""
    from server.core import request_work
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents
    from server.observability.event_args import request_work_columns
    from server.transport.http import server_timing_header

    pages = [("team", f"doc-{i:04}.md") for i in range(1000)]
    asked: list[int] = []

    def read(rows: int) -> None:
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 64 * rows, "elapsed_ns": 10**6}
        )

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        asked.append(limit)
        return sorted(p for p in pages if after is None or p > after)[:limit]

    async def readable(org, targets):
        return {t for t in targets if t[0] == "team"}

    async def document_heads(org, targets, *, deleted=False):
        read(len(targets))
        return {t: object() for t in targets}

    async def page_documents(org, addresses, **kw):
        read(len(addresses))
        return [
            {"namespace": ns, "source_uri": uri, "title": uri, "revision": 1}
            for ns, uri in addresses
        ]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable_rows", readable)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)

    async def figures() -> tuple[Any, str, str, dict[str, str]]:
        with request_work.http_owner({}):
            bag = request_work.begin()
            out = await rd.resting_documents("o", "n", [_D])
            header = server_timing_header(9, 8, narrowed=False)
        return out, out.sentence([_D]), header, request_work_columns(bag)

    without = await figures()
    pages += [(hidden, f"doc-{i:04}.md") for i in range(400)]
    got = await figures()

    assert (got[0].total, got[3]) == (without[0].total, without[3])
    assert got == without
    assert without[0].total == 1000 and without[1].startswith("1000 documents rest on")
    assert asked == [1000, 1000, 2000]  # one read without them, a second twice as wide with
    assert without[3]["out_ch_read_rows"] == "1020"  # 1,000 heads and 20 titles


_TEAM = [("team", f"doc-{i:04}.md") for i in range(1000)]
_WITHHELD = ("hr", "withheld.md")


def _operator_reads(
    monkeypatch: pytest.MonkeyPatch, pages: list[tuple[str, str]], cut: set[str]
) -> Callable[[], Awaitable[tuple[Any, ...]]]:
    """An operator under a group audience reads the documents resting on the decision,
    `pages`: a platform grant admits it on every namespace but those of `cut`, which the
    audience cuts, and a read of `hr` leaves out _WITHHELD. Each call answers the reply,
    the `namespace.platform_access` pairs, the checks an idempotent call's stored answer
    records, the namespaces the audience cut and the namespaces checked."""
    from server.auth import authz, reach
    from server.auth.jwt import AuthInfo
    from server.core import request_work
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents
    from server.operations.base import Role
    from tests.unit.principals import acting_as

    operator = AuthInfo(
        subject="sa:operator",
        org="operators",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=True,
    )
    group = reach.Reach(org="o", audience=reach.Audience("group", name="eng", sent="group:eng"))
    checked: list[str] = []

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        return sorted(p for p in pages if after is None or p > after)[:limit]

    async def claims(auth, role, org, namespace, **_):
        checked.append(namespace)
        if namespace in cut:
            reach.note_withheld(namespace)
            raise reach.AudienceWithheld("cut")
        return True  # a platform grant admits the operator

    async def served(org, namespace, uris, **_):
        return [u for u in uris if (namespace, u) != _WITHHELD]

    async def document_heads(org, targets, *, deleted=False):
        return {t: object() for t in targets}

    async def page_documents(org, addresses, **kw):
        return [
            {"namespace": ns, "source_uri": uri, "title": uri, "revision": 1}
            for ns, uri in addresses
        ]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(authz, "_check_authorized_claims", claims)
    monkeypatch.setattr(link_targets.copy_freshness, "served", served)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)

    async def left() -> tuple[Any, ...]:
        checked.clear()
        with acting_as(operator), request_work.http_owner({}), reach.bound(group):
            request_work.begin()
            with request_work.handler_checks_noted():
                out = await rd.resting_documents("o", "n", [_D])
            return (
                out,
                request_work.take_platform_access(),
                request_work.handler_checks(),
                sorted(reach.withheld_namespaces()),
                sorted(set(checked)),
            )

    return left


def _viewer_checks(*namespaces: str) -> dict[tuple[str, str], tuple[str, int]]:
    from server.operations.base import Role

    return {("o", ns): ("VIEWER", int(Role.VIEWER)) for ns in namespaces}


@pytest.mark.parametrize("how", ["platform", "cut"])
async def test_a_document_past_the_last_one_counted_leaves_no_note(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the check of a document that only a document the caller may not read
    made the resting read reach leaves what it notes: 1,000 documents of `team` rest on
    the decision and, after them by address, one of `web`, which a platform grant admits
    an operator on or the request's audience cuts. The first read of 1,000 rows takes the
    1,000 of `team`. A withheld document of `hr`, first by address, takes a place in that
    read, so a second read reaches the document of `web`. Its check would leave the `web`
    pair for a `namespace.platform_access` audit row and the recorded check, or the
    audience's cut of `web` in the reply's coverage, which a world without the withheld
    document leaves alone."""
    pages = [*_TEAM, ("web", "doc.md")]
    left = _operator_reads(monkeypatch, pages, {"web"} if how == "cut" else set())

    without = await left()
    pages.append(_WITHHELD)
    got = await left()

    assert "web" not in without[4] and "web" in got[4]  # the second read checked `web`
    assert got[:4] == without[:4]
    assert without[0].total == 1000
    assert without[1:4] == ([("o", "team")], _viewer_checks("team"), [])


async def test_a_cut_document_before_the_last_one_counted_keeps_its_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The checks of the documents read up to the last one counted keep what they note,
    whether a withheld document pushed the last read on or not: a document of `ops`,
    which the request's audience cuts, sorts before the 1,000 of `team`, and one of `web`
    after them. The audience's cut of `ops` marks the reply's coverage, and `web`, past
    the last document counted, leaves nothing."""
    pages = [("ops", "doc.md"), *_TEAM, ("web", "doc.md")]
    left = _operator_reads(monkeypatch, pages, {"ops"})

    without = await left()
    pages.append(_WITHHELD)
    got = await left()

    assert "web" in without[4] and "web" in got[4]
    assert got[:4] == without[:4]
    assert without[0].total == 1000
    assert without[1:4] == ([("o", "team")], _viewer_checks("team"), ["ops"])


ORG, NS = "org-a", "a"
ONE, TWO = "doc://made-up/one", "doc://made-up/two"
STORED, SHOWN = "Call with ACME-7", "Call with masked"


def _classed() -> list[Any]:
    from server.core.field_classes import Declaration

    return [Declaration(NS, "customer", "customer_id", "facet:plans/customer")]


def _two_resting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two live documents of namespace `a` that the caller reads rest on the decision: ONE
    titled STORED, TWO with no title."""
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents

    pages = [(NS, ONE), (NS, TWO)]

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        return pages

    async def readable(org, targets):
        return set(targets)

    async def document_heads(org, targets, *, deleted=False):
        return {t: object() for t in targets}

    async def page_documents(org, addresses, **kw):
        return [
            {"namespace": NS, "source_uri": ONE, "title": STORED, "revision": 3},
            {"namespace": NS, "source_uri": TWO, "title": "", "revision": 1},
        ]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable_rows", readable)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)


async def test_a_resting_documents_title_masks_the_values_of_a_class_the_request_does_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each listed title is masked under the document it names, as a list of the documents
    serves it, counted under the surface `list`, and the sentence is built of the masked
    titles. A document named by its address keeps the address, and its values are not
    read. A request that reads the class is answered the stored title, with no values
    read."""
    from server.core.field_classes import EVERY
    from tests.unit._field_class_world import classed_world

    classed = classed_world(monkeypatch, _classed())
    classed.value(ONE, "ACME-7", ns=NS)
    _two_resting(monkeypatch)

    masked = await rd.resting_documents(ORG, NS, [_D])
    assert [d.title for d in masked.listed] == [SHOWN, TWO] and masked.total == 2
    assert masked.sentence([_D]).startswith(
        f"2 documents rest on {_D}, which this call changed: {SHOWN}; {TWO}. "
    )
    assert classed.counted == [("customer_id", "list", 1)]
    assert [items for items, _, _ in classed.reads] == [[(NS, ONE)]]
    classed.held[NS] = EVERY
    whole = await rd.resting_documents(ORG, NS, [_D])
    assert [d.title for d in whole.listed] == [STORED, TWO]
    rest = [d.model_dump(exclude={"title"}) for d in masked.listed]
    assert [d.model_dump(exclude={"title"}) for d in whole.listed] == rest
    assert whole.total == 2 and len(classed.reads) == len(classed.counted) == 1


async def test_resting_documents_whose_classes_cannot_be_read_raise_for_the_caller_to_leave_out(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    """Declarations that cannot be read raise `FieldClassesUnavailable` out of
    `resting_documents`, which its callers answer by listing no document, and no receipt
    of a document is noted for an op that lists it."""
    from server.knowledge.app import field_masking
    from server.memory.app import after_write
    from server.memory.app.read_receipts import records_receipts, resting_items

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    _two_resting(monkeypatch)

    @records_receipts(resting_items)
    async def record(_input: Any) -> Any:
        with pytest.raises(field_masking.FieldClassesUnavailable):
            await rd.resting_documents(ORG, NS, [_D])
        # The answer names both documents: a receipt is written for each one that was noted.
        named = [SimpleNamespace(namespace=NS, source_uri=uri) for uri in (ONE, TWO)]
        return SimpleNamespace(resting_documents=named)

    await record(receipt_fakes.INPUT)
    await after_write.drain()
    assert receipt_fakes.receipts_of(written) == []


async def test_resting_documents_read_through_another_party_mask_their_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The classes a request reads are those every party of it reads: the documents
    resting on a decision are listed with the title masked for an admin of the namespace
    whose call of `memory.backlinks` or `decision.record` is narrowed to an audience or
    runs through a bot or a trusted caller, and for an agent of a bot, where that party's
    grant lists no class. The same person alone reads the stored title, with no values
    read."""
    from server.auth import reach
    from server.knowledge.store import field_classes as store
    from tests.unit._field_class_world import parties_world, requests_with_another_party
    from tests.unit.principals import acting_as, principal

    parties_world(monkeypatch, _classed())
    reads: list[list[tuple[str, str]]] = []

    async def item_values(org: str, items: Any, pairs: Any, *, limit: int, **_: Any) -> list[Any]:
        reads.append(list(items))
        return [store.ItemValue(NS, ONE, "customer", "ACME-7", "keyword")]

    monkeypatch.setattr(store, "item_values", item_values)
    _two_resting(monkeypatch)

    async def served(auth: Any, bound: Any) -> list[str]:
        with acting_as(auth), reach.bound(bound, metered=False):
            return [d.title for d in (await rd.resting_documents(ORG, NS, [_D])).listed]

    for op in ("memory.backlinks", "decision.record"):
        requests = await requests_with_another_party(monkeypatch, op, org=ORG, namespace=NS)
        assert len(requests) == 5
        for auth, bound in requests:
            assert await served(auth, bound) == [SHOWN, TWO], (op, auth)
    assert reads == [[(NS, ONE)]] * 10
    alone = principal("admin", org=ORG, namespaces=(NS,), subject="u1", service_account=False)
    assert await served(alone, reach.for_token(alone, ORG)) == [STORED, TWO]
    assert len(reads) == 10


def _docs(n: int) -> list[RestingDocumentOut]:
    return [
        RestingDocumentOut(namespace="docs", source_uri=f"{i}.md", title=f"T{i}") for i in range(n)
    ]


def test_sentence_forms() -> None:
    tail = "Tell the user; update the ones you wrote with knowledge.upsert."
    one = rd.RestingDocuments(_docs(1), 1)
    assert one.sentence([_D]) == f"1 document rests on {_D}, which this call changed: T0. {tail}"
    three = rd.RestingDocuments(_docs(3), 3)
    assert three.sentence([_D]) == (
        f"3 documents rest on {_D}, which this call changed: T0; T1; T2. {tail}"
    )
    assert three.sentence([_D, _E]).startswith(f"3 documents rest on {_D} and {_E}, which")
    assert three.sentence([_D, _E, _D]).startswith(
        f"3 documents rest on {_D}, {_E} and {_D}, which"
    )
    many = rd.RestingDocuments(_docs(20), 25)
    assert many.sentence([_D]).endswith(f"T18; T19 and 5 more. {tail}")


async def test_resting_pages_reads_live_rests_on_edges_to_any_key(tmp_path: Path) -> None:
    from server.knowledge.domain.document_links import target_key
    from server.knowledge.store import document_links
    from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = KeptCH(
        tmp_path,
        ddl("document_links"),
        ddl("document_link_targets"),
        view("document_link_targets_mv"),
    )

    def edge(ns: str, uri: str, key: str, *, kind: str = "rests_on", dns: str = "n") -> Any:
        return document_links.link_row(
            org="o",
            namespace=ns,
            source_uri=uri,
            kind=kind,
            edge_id=str(uuid.uuid4()),
            declared_by="frontmatter",
            target_namespace=dns,
            target_uri=key,
            target_key=target_key("o", dns, key),
        )

    ended = edge("docs", "ended.md", _D)
    await document_links.insert(
        [
            edge("docs", "b.md", _D),
            edge("docs", "b.md", _E),  # one document resting on both keys is listed once
            edge("docs", "a.md", _E),
            edge("team", "c.md", _D),
            edge("docs", "other-ns.md", _D, dns="m"),
            edge("docs", "derived.md", _D, kind="derived_from"),
            ended,
        ],
        ch=ch,
    )
    await document_links.insert(
        [document_links.link_row(ended, tombstoned_at=datetime(2026, 3, 1))], ch=ch
    )
    pages = await document_links.resting_pages("o", "n", [_D, _E], limit=10, ch=ch)
    assert pages == [("docs", "a.md"), ("docs", "b.md"), ("team", "c.md")]
    assert await document_links.resting_pages("o", "n", [_D, _E], limit=2, ch=ch) == pages[:2]
    assert await document_links.resting_pages("o", "n", [], limit=10, ch=ch) == []


async def test_a_resting_read_on_reads_about_the_rows_it_takes(tmp_path: Path) -> None:
    """20,000 documents of `archive` and `attic` and 1,000 of `docs` rest on the decision,
    in a part each. A read of 1,000 rows from the start, and one of 2,000 from the 5,000th,
    each read at most their rows and three granules of each part. Fails when a read runs
    on through every row of the key past its cursor: a FINAL read in key order merges into
    blocks of about 65,000 rows by default."""
    from server.knowledge.domain.document_links import target_key
    from server.knowledge.store import document_links
    from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, rows_read, run, view

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = KeptCH(
        tmp_path,
        ddl("document_links"),
        ddl("document_link_targets"),
        view("document_link_targets_mv"),
    )
    for ns, n in (("archive", 10_000), ("attic", 10_000), ("docs", 1_000)):
        await ch.execute(
            "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
            " declared_by, target_namespace, target_uri, target_key, state, version)"
            f" SELECT 'o', '{ns}', concat('p', leftPad(toString(number), 5, '0'), '.md'),"
            " 'rests_on', generateUUIDv4(number), 'frontmatter', 'n', {key:String},"
            f" {{tk:UInt64}}, 'live', 1 FROM numbers({n})",
            {"key": _D, "tk": target_key("o", "n", _D)},
        )
    [parts] = run(
        [],
        "SELECT count() AS n FROM system.parts"
        " WHERE database = 'loom' AND table = 'document_link_targets' AND active",
        path=tmp_path,
    )
    slack = 3 * 1024 * int(parts["n"])
    reads: list[tuple[int, int]] = []

    class Measured:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            rows, read = rows_read(sql, params, path=tmp_path)
            reads.append((len(rows), read))
            return rows

    measured: Any = Measured()
    first = await document_links.resting_pages("o", "n", [_D], limit=1000, ch=measured)
    past = ("archive", "p04999.md")
    then = await document_links.resting_pages("o", "n", [_D], limit=2000, after=past, ch=measured)

    assert first == [("archive", f"p{i:05}.md") for i in range(1000)]
    assert then == [("archive", f"p{i:05}.md") for i in range(5000, 7000)]
    assert [(taken, read) for taken, read in reads if read > taken + slack] == [], (reads, slack)


async def test_focus_resting_adds_the_pages_mark_rows_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a purge's focus leaves out a page whose edge to the purged decision was
    purged while a closed episode still names it, or is not a `settle` item."""
    import json

    from server.knowledge.app import anchor_reconcile
    from server.knowledge.store import document_links, document_marks

    s, t = ("team-arch", "s.md"), ("team-arch", "t.md")
    asked: dict[str, Any] = {}

    async def resting_pages(org, namespace, keys, *, limit, after=None, ch=None):
        return [s]

    async def pages_naming(org, needles, *, limit, ch=None):
        asked["needles"] = list(needles)
        return [s, t]

    async def focus(org, **kw):
        asked["focus"] = kw

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(document_marks, "pages_naming", pages_naming)
    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    assert await rd.focus_resting("acme", "code-shop", [_D, _E]) == 2
    assert asked["needles"] == [json.dumps(f"code-shop/{k}") for k in (_D, _E)]
    assert asked["focus"] == {"documents": [s, t], "live_only": True, "settle": True}


def _residue_row(page: tuple[str, str], address: str) -> Any:
    from server.knowledge.domain import marks
    from server.knowledge.store.document_marks import MarkParts

    part = marks._new_part(
        marks.PartChange(
            key=address,
            kind="decision",
            channel="frontmatter",
            declared="",
            state="revised",
            change_kind="revised",
            commit="",
            author="",
            place=None,
            was=None,
        ),
        datetime(2026, 12, 1),
    )
    return MarkParts(page[0], page[1], marks.encode_parts([part]))


async def test_erased_residue_counts_rows_naming_an_address_with_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row naming a decision that holds a row again, or a lagging one, counts
    as residue, or when the states are read more than once per namespace."""
    from server.knowledge.store import document_marks
    from server.memory.app import decision_targets

    a, b, c = "decision:000000000000000a", "decision:000000000000000b", "decision:000000000000000c"
    pages = [("team-arch", "s.md"), ("team-arch", "t.md"), ("team-arch", "u.md")]
    rows = [_residue_row(p, f"code-shop/{k}") for p, k in zip(pages, (a, b, c), strict=True)]
    reads: list[tuple[str, list[str]]] = []

    async def rows_naming(org, needles, *, outside, ch=None):
        assert needles == ['"code-shop/decision:'] and list(outside) == ["code-shop"]
        return rows

    async def key_states(org, ns, keys, **kw):
        reads.append((ns, sorted(keys)))
        return {
            a: SimpleNamespace(exists=False),
            b: SimpleNamespace(exists=True),
            c: SimpleNamespace(exists=True),  # lagging: a head ClickHouse lacks yet
        }

    monkeypatch.setattr(document_marks, "decision_rows_naming", rows_naming)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    got = await rd.erased_residue("acme", ["code-shop"])
    assert got.rows == 1 and got.pages == (pages[0],)
    assert got.addresses == {f"code-shop/{a}"}
    assert reads == [("code-shop", [a, b, c])]


async def test_erased_residue_reads_nothing_more_when_no_row_names_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import document_marks
    from server.memory.app import decision_targets

    async def rows_naming(org, needles, *, outside, ch=None):
        return []

    async def key_states(*a, **kw):
        raise AssertionError("no state read")

    monkeypatch.setattr(document_marks, "decision_rows_naming", rows_naming)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    assert (await rd.erased_residue("acme", ["code-shop"])).rows == 0
