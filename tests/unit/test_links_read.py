"""What a reader is told of the documents a page was built from (FR-37, FR-37a): a source
they cannot read is named by its state alone on `knowledge.get`, in the page's source
mark and its notes, and on a search hit; `derived_into` lists only the pages they can
read, a few of each document's at most.

A defect these fail on: an unreadable source's namespace, address, title or revision in
any answer; an unreadable dependant listed or counted; a document with many dependants
taking the share of another listed beside it; a source back to the text used read as
plain `live` on `knowledge.get` or `knowledge.inspect` while its part stays open."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest

from server.auth import authz, reach
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.naming import shadow_of
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import hit_marks, link_targets, links_read, marks_read
from server.knowledge.app.links_read import PageLinks, ServedLinks
from server.knowledge.app.marks_read import DocumentMarks, PageMarks, ServedDocumentMarks
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import TargetHead
from server.knowledge.domain.marks import Mark
from server.knowledge.domain.sections import DOCUMENT_KEY
from server.knowledge.domain.text_owner import TextOwner
from server.knowledge.store import document_links, document_marks, documents
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.document_marks import OpenRead
from server.knowledge.store.documents import PageDocument
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.transport.http import server_timing_header
from tests.unit.principals import acting_as

ORG, NS, SECRET = "acme", "docs", "secret-hr"
PAGE = (NS, "kb/summary.md")
OPEN_SRC, HIDDEN_SRC = (NS, "kb/refunds.md"), (SECRET, "salaries/2026.md")
HIDDEN = (SECRET, "salaries/2026.md", "Salary bands 2026")  # what no answer may hold
AT = datetime(2026, 12, 1, 9, 0)
# The checks of which documents the caller may know of, before the reader fixture stands in.
_READABLE, _READABLE_ROWS = link_targets.readable, link_targets.readable_rows


def _edge(
    edge_id: str, target: tuple[str, str], page: tuple[str, str] = PAGE, **over: Any
) -> LinkRow:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": page[0],
        "source_uri": page[1],
        "kind": "derived_from",
        "edge_id": edge_id,
        "target_namespace": target[0],
        "target_uri": target[1],
        "target_key": rules.target_key(ORG, *target),
        "target_revision": 3,
        "target_sha256": "h3",
        "target_revision_now": 3,
    }
    return document_links.link_row(**(fields | over))


def _title_row(address: tuple[str, str], title: str) -> PageDocument:
    return PageDocument(
        namespace=address[0],
        source_uri=address[1],
        title=title,
        source_link="",
        source_modified_at="",
        actor="human:dana",
        metadata="{}",
        version=1,
        content_sha256="sha",
        revision=1,
    )


@pytest.fixture(autouse=True)
def reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller reads `docs` only; each live document's title is known."""
    titles = {OPEN_SRC: "Refunds", HIDDEN_SRC: HIDDEN[2]}

    async def readable(org: str, targets: Any) -> set[tuple[str, str]]:
        return {t for t in targets if t[0] == NS}

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        return [_title_row(a, titles.get(a, f"Title of {a[1]}")) for a in addresses]

    monkeypatch.setattr(link_targets, "readable", readable)
    monkeypatch.setattr(link_targets, "readable_rows", readable)
    monkeypatch.setattr(documents, "page_documents", page_documents)
    monkeypatch.setattr(hit_marks, "repo_display_names", lambda _org: {})


def _source_mark(*parts: tuple[LinkRow, TargetHead | None], over: Mark | None = None) -> Mark:
    """The page's source mark after each edge is observed against its head, raised over
    the open mark `over`."""
    changes = []
    for edge, head in parts:
        o = rules.observe(document_links.facts(edge), head)
        assert o.part is not None
        changes.append(o.part)
    out = marks.raise_parts(
        over,
        changes,
        namespace=PAGE[0],
        source_uri=PAGE[1],
        cause="source",
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m1",
    )
    assert out is not None
    return out


def _served(links: ServedLinks, *mark: Mark) -> ServedDocumentMarks:
    reads = tuple(OpenRead(m, marks.worst_state(m), True, False) for m in mark)
    page = PageMarks(
        org=ORG,
        docs={PAGE: DocumentMarks(PAGE, None, reads, ())},
        code_reads={},
        checks={},
        names={},
        links=links,
    )
    return marks_read.served(page)[PAGE]


def _no_hidden_name(answer: Any) -> None:
    text = json.dumps(answer, default=str)
    for secret in HIDDEN:
        assert secret not in text, (secret, text)


def _hit() -> _SearchHit:
    return _SearchHit(
        source_uri=PAGE[1],
        chunk_idx=0,
        content="summary",
        tags=[],
        distance=0.2,
        similarity=0.8,
        namespace=NS,
        source_class="derived",
    )


@pytest.mark.asyncio
async def test_an_unreadable_source_is_named_by_its_state_alone_on_every_read() -> None:
    """Both sources revised: the readable one is named with its title and revisions on
    get, in the mark and on the hit; the other only by its state."""
    head = TargetHead(4, "h4", "-", False)
    revised = {"state": "revised", "target_revision_now": 4}
    seen, hidden = _edge("e1", OPEN_SRC, **revised), _edge("e2", HIDDEN_SRC, **revised)
    links = await links_read.serve(ORG, PageLinks({PAGE: [seen, hidden]}))
    raised = _source_mark((_edge("e1", OPEN_SRC), head), (_edge("e2", HIDDEN_SRC), head))
    doc = _served(links, raised)

    got = [s.model_dump() for s in links_read.derived_from_out(doc.sources)]
    assert got == [
        {
            "readable": True,
            "state": "revised",
            "namespace": NS,
            "source_uri": OPEN_SRC[1],
            "title": "Refunds",
            "revision": 3,
            "revision_now": 4,
        },
        {
            "readable": False,
            "state": "revised",
            "namespace": "",
            "source_uri": "",
            "title": "",
            "revision": 0,
            "revision_now": 0,
        },
    ]
    outs = marks_read.mark_outs(doc, owner=TextOwner(kind="loom"), mode="publish")
    (mark,) = [o.model_dump(mode="json") for o in outs]
    assert [p["source"]["readable"] for p in mark["parts"]] == [True, False]
    assert "one you cannot read changed;" in mark["note"]
    hit = _hit()
    page = hit_marks.ServedPage({PAGE: doc}, {})
    hit_marks.apply([hit], {PAGE: _title_row(PAGE, "Summary")}, page, order="recent", fenced=False)
    assert [c.model_dump() for c in hit.derived_from_changes] == got
    _no_hidden_name([got, mark, hit.model_dump(mode="json")])


@pytest.mark.asyncio
async def test_a_source_back_to_the_text_used_reads_returned_while_its_part_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edge reads live again once the source is back; its open part says `returned`
    and the revision a confirm must send, on a read of marks and on inspect's read."""
    revised = _source_mark((_edge("e1", OPEN_SRC), TargetHead(4, "h4", "-", False)))
    was_revised = _edge("e1", OPEN_SRC, state="revised", target_revision_now=4)
    returned = _source_mark((was_revised, TargetHead(5, "h3", "-", False)), over=revised)
    back = _edge("e1", OPEN_SRC, state="live", target_revision_now=5)
    links = await links_read.serve(ORG, PageLinks({PAGE: [back]}))
    doc = _served(links, returned)
    (src,) = links_read.derived_from_out(doc.sources)
    assert (src.state, src.revision, src.revision_now) == ("returned", 3, 5)
    (plain,) = links_read.derived_from_out(links.sources(PAGE))
    assert (plain.state, plain.revision_now) == ("live", 0)

    async def of_documents(org: str, docs: Any, **_: Any) -> list[LinkRow]:
        return [back]

    async def open_of_documents(org: str, docs: Any) -> dict[Any, list[Mark]]:
        assert docs == [PAGE]
        return {PAGE: [returned]}

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    monkeypatch.setattr(document_marks, "open_of_documents", open_of_documents)
    assert await links_read.derived_from(ORG, [PAGE]) == {PAGE: [src]}


def _dependants(target: tuple[str, str], n: int, namespace: str = NS) -> list[LinkRow]:
    return [
        _edge(f"{target[1]}-{namespace}-{i}", target, (namespace, f"kb/{target[1]}-p{i:03}.md"))
        for i in range(n)
    ]


def _declaring(e: LinkRow) -> tuple[str, str, str]:
    """An edge's key in the reverse table past its target and kind."""
    return (e["namespace"], e["source_uri"], e["edge_id"])


class _Reverse:
    """`document_links.reverse_keys` and `edges_at` over the live edges a test sets and the
    reverse keys whose edge the link table no longer holds (`gone`), each read's documents
    and keys a document kept, and the edges its reads returned since the pages they name
    were last decided (`links_read._dependants`), which may never pass NAMING_MAX."""

    def __init__(self) -> None:
        self.edges: list[LinkRow] = []
        self.gone: list[LinkRow] = []
        self.calls: list[tuple[int, int]] = []
        self.held = 0

    async def keys(
        self,
        org: str,
        targets: Any,
        *,
        kind: str,
        per_target: int,
        after: tuple[str, str, str] | None = None,
    ) -> dict[tuple[str, str], list[tuple[str, str, str]]]:
        assert per_target * len(targets) <= document_links.NAMING_MAX, "a read past NAMING_MAX"
        self.calls.append((len(targets), per_target))
        out: dict[tuple[str, str], list[tuple[str, str, str]]] = {t: [] for t in targets}
        for e in sorted(self.edges + self.gone, key=_declaring):
            t, key = (e["target_namespace"], e["target_uri"]), _declaring(e)
            if t in out and len(out[t]) < per_target and (after is None or key > after):
                out[t].append(key)
        return out

    async def at(self, org: str, keys: Any, *, kind: str) -> list[LinkRow]:
        wanted = {(t, k) for t, ks in keys.items() for k in ks}
        out = [
            e
            for e in self.edges
            if ((e["target_namespace"], e["target_uri"]), _declaring(e)) in wanted
        ]
        self.held += len(out)
        assert self.held <= document_links.NAMING_MAX, "edges held past NAMING_MAX"
        return out


@pytest.fixture
def reverse(monkeypatch: pytest.MonkeyPatch) -> _Reverse:
    fake = _Reverse()
    decide = links_read._dependants

    async def dependants(org: str, edges: Any) -> Any:
        fake.held = 0
        return await decide(org, edges)

    monkeypatch.setattr(document_links, "reverse_keys", fake.keys)
    monkeypatch.setattr(document_links, "edges_at", fake.at)
    monkeypatch.setattr(links_read, "_dependants", dependants)
    return fake


@pytest.mark.asyncio
async def test_derived_into_lists_readable_dependants_only(reverse: _Reverse) -> None:
    """The pages in a namespace the caller cannot read are neither listed nor counted:
    two readable and 20 unreadable dependants list two, with no `more`."""
    reverse.edges = _dependants(OPEN_SRC, 2) + _dependants(OPEN_SRC, 20, SECRET)
    listed, more = (await links_read.derived_into(ORG, [OPEN_SRC]))[OPEN_SRC]
    assert [d.namespace for d in listed] == [NS, NS] and more is False
    _no_hidden_name([d.model_dump() for d in listed])


@pytest.mark.asyncio
async def test_derived_into_reads_a_share_of_each_document(reverse: _Reverse) -> None:
    """A document with 150 dependants lists 100 and says more exist; one listed beside it
    still lists its own two."""
    quiet = (NS, "kb/quiet.md")
    reverse.edges = _dependants(OPEN_SRC, 150) + _dependants(quiet, 2)
    into = await links_read.derived_into(ORG, [OPEN_SRC, quiet])
    assert (len(into[OPEN_SRC][0]), into[OPEN_SRC][1]) == (100, True)
    assert (len(into[quiet][0]), into[quiet][1]) == (2, False)
    assert reverse.calls == [(2, 101)]


@pytest.mark.asyncio
async def test_derived_into_reads_past_the_dependants_it_does_not_list(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted page keeps its edges live: 150 dependants whose first 101 by address hold
    20 deleted pages still list 100 and say more exist, from a second read twice as wide;
    with 140 deleted, the ten live ones are listed and no more."""
    reverse.edges = _dependants(OPEN_SRC, 150)
    pages = sorted((e["namespace"], e["source_uri"]) for e in reverse.edges)
    deleted = set(pages[:20])

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        return [_title_row(a, "Title") for a in addresses if a not in deleted]

    monkeypatch.setattr(documents, "page_documents", page_documents)
    listed, more = (await links_read.derived_into(ORG, [OPEN_SRC]))[OPEN_SRC]
    assert [(d.namespace, d.source_uri) for d in listed] == pages[20:120] and more is True
    assert reverse.calls == [(1, 101), (1, 202)]
    deleted = set(pages[:140])
    listed, more = (await links_read.derived_into(ORG, [OPEN_SRC]))[OPEN_SRC]
    assert [(d.namespace, d.source_uri) for d in listed] == pages[140:] and more is False


OPS = "ops"
_GROUP = reach.Reach(org=ORG, audience=reach.Audience("group", name="eng", sent="group:eng"))
_OPERATOR = AuthInfo(
    subject="sa:operator",
    org="operators",
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=True,
)


@pytest.mark.parametrize(
    ("documents", "hidden", "naming_max"),
    [(50, 1, None), (1, 300, 250), (4, 150, 300)],
    ids=["fifty-documents", "one-document", "edges-held"],
)
async def test_more_dependants_than_a_read_takes_list_the_same_with_hidden_ones(
    reverse: _Reverse,
    monkeypatch: pytest.MonkeyPatch,
    documents: int,
    hidden: int,
    naming_max: int | None,
) -> None:
    """Fails when a bound of the reverse reads lets pages the reader may not read cut the
    answer, or when the read holds more than NAMING_MAX edges at once: each document has
    101 readable dependants, and pages of a namespace the caller does not reach, first by
    address, take places in its first read. Fifty documents with one such page each are
    all short of 101 after the first read, and a second read twice as wide for all of
    them would pass NAMING_MAX; one document with 300 under a NAMING_MAX of 250 reaches
    its readable pages only past that bound; four documents with 150 each under a
    NAMING_MAX of 300 take two reads in their first round, whose edges held together
    would pass it. Each lists 100 and says more exist, with the hidden pages or
    without."""
    if naming_max is not None:
        monkeypatch.setattr(document_links, "NAMING_MAX", naming_max)
    docs = [(NS, f"kb/source-{i:02}.md") for i in range(documents)]
    readable = [e for d in docs for e in _dependants(d, 101)]
    reverse.edges = readable
    without = await links_read.derived_into(ORG, docs)
    reverse.edges = readable + [
        _edge(f"{d[1]}-hidden-{j}", d, ("audit", f"kb/{d[1]}-h{j:03}.md"))
        for d in docs
        for j in range(hidden)
    ]
    got = await links_read.derived_into(ORG, docs)

    assert {(len(listed), more) for listed, more in without.values()} == {(100, True)}
    assert got == without


async def test_keys_whose_edge_is_gone_are_read_past(reverse: _Reverse) -> None:
    """Fails when a reverse key whose edge the link table no longer holds (an erasure
    between its two deletes, a scrubbed edge) ends a document's reads: 300 such keys, first
    by address, fill its first read and most of its second, and its 101 readable pages lie
    past them. It lists 100 and says more exist; with such keys alone, it lists none and
    its reads end."""
    reverse.edges = _dependants(OPEN_SRC, 101)
    reverse.gone = [_edge(f"gone-{j}", OPEN_SRC, ("archive", f"kb/g{j:03}.md")) for j in range(300)]
    listed, more = (await links_read.derived_into(ORG, [OPEN_SRC]))[OPEN_SRC]
    assert (len(listed), more) == (100, True)
    assert reverse.calls == [(1, 101), (1, 202), (1, 404)]
    reverse.edges, reverse.calls = [], []
    assert (await links_read.derived_into(ORG, [OPEN_SRC]))[OPEN_SRC] == ([], False)
    assert reverse.calls == [(1, 101), (1, 202)]


async def test_derived_from_counts_in_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the sources of a document a read lists stop counting in the request:
    the edges the caller's own document declares, the check of the sources they name and
    the titles of the readable ones are the caller's work, as `Server-Timing` and the
    ledger row show it."""

    async def of_documents(org: str, docs: Any, **_: Any) -> list[LinkRow]:
        _read(1)
        return [_edge("e1", OPEN_SRC), _edge("e2", HIDDEN_SRC)]

    async def open_of_documents(org: str, docs: Any) -> dict[Any, list[Mark]]:
        _read(1)
        return {}

    async def readable(org: str, targets: Any) -> set[tuple[str, str]]:
        _read(1)  # one statement, standing for the gate's check and withheld-copies read
        return {t for t in targets if t[0] == NS}

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        _read(len(addresses))
        return [_title_row(a, f"Title of {a[1]}") for a in addresses]

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    monkeypatch.setattr(document_marks, "open_of_documents", open_of_documents)
    monkeypatch.setattr(link_targets, "readable", readable)
    monkeypatch.setattr(documents, "page_documents", page_documents)

    with request_work.http_owner({}):
        bag = request_work.begin()
        sources = await links_read.derived_from(ORG, [PAGE])
        header = server_timing_header(9, 8, narrowed=False)

    assert [s.readable for s in sources[PAGE]] == [True, False]
    assert request_work_columns(bag)["out_ch_statements"] == "4"
    assert 'desc="4 statements' in header


def _statement() -> None:
    """One statement of the request (`request_work.note_ch_summary`)."""
    request_work.note_ch_summary({"read_rows": 1, "read_bytes": 4096, "elapsed_ns": 10**6})


@dataclass(frozen=True)
class _Left:
    """What one read by an operator under a group audience leaves: its answer, the
    request's `Server-Timing` and ledger row figures, the `namespace.platform_access`
    pairs, the checks the stored answer of an idempotent call records, the namespaces the
    audience cut and those whose withheld copies were read."""

    answer: Any
    timing: str
    ledger: dict[str, str]
    audit: list[Any]
    checks: dict[Any, Any]
    cut: list[str]
    withheld_reads: list[str]

    def notes(self) -> tuple[str, dict[str, str], list[Any], dict[Any, Any], list[str]]:
        return self.timing, self.ledger, self.audit, self.checks, self.cut


def _gate(
    monkeypatch: pytest.MonkeyPatch, *, withheld: set[tuple[str, str]], cut: frozenset[str]
) -> Callable[[Callable[[], Awaitable[Any]]], Awaitable[_Left]]:
    """The gate's own check (`check_authorized`) and withheld-copies read, each noting one
    statement of the request: a platform grant admits the operator on every namespace but
    those of `cut`, which the request's audience cuts as the gate's audience step does,
    and a read of a namespace leaves out its addresses in `withheld`."""
    reads: list[str] = []

    async def claims(auth: object, role: object, org: str, namespace: str, **_: object) -> bool:
        _statement()  # the gate's reads
        if namespace in cut:
            reach.note_withheld(namespace)
            raise reach.AudienceWithheld("cut")
        return True

    async def served(org: str, namespace: str, uris: Any, **_: object) -> list[str]:
        _statement()
        reads.append(namespace)
        return [u for u in uris if (namespace, u) not in withheld]

    monkeypatch.setattr(link_targets, "readable", _READABLE)
    monkeypatch.setattr(link_targets, "readable_rows", _READABLE_ROWS)
    monkeypatch.setattr(authz, "_check_authorized_claims", claims)
    monkeypatch.setattr(link_targets.copy_freshness, "served", served)

    async def left(call: Callable[[], Awaitable[Any]]) -> _Left:
        reads.clear()
        with acting_as(_OPERATOR), request_work.http_owner({}), reach.bound(_GROUP):
            bag = request_work.begin()
            with request_work.handler_checks_noted():
                answer = await call()
            return _Left(
                answer,
                server_timing_header(9, 8, narrowed=False),
                request_work_columns(bag),
                request_work.take_platform_access(),
                request_work.handler_checks(),
                sorted(reach.withheld_namespaces()),
                sorted(set(reads)),
            )

    return left


async def test_a_namespace_whose_every_dependant_is_withheld_counts_no_statement(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check of the pages built from a document counts in the request: a
    page of `ops` that a read of `ops` leaves out was built from OPEN_SRC, and the gate's
    check of `ops` and the read of its withheld copies would count in the request's
    `Server-Timing` and ledger row, which a world without that page leaves alone."""
    withheld = (OPS, "kb/withheld.md")
    left = _gate(monkeypatch, withheld={withheld}, cut=frozenset())

    def read() -> Awaitable[Any]:
        return links_read.derived_into(ORG, [OPEN_SRC])

    reverse.edges = _dependants(OPEN_SRC, 1)
    without = await left(read)
    reverse.edges.append(_edge("withheld", OPEN_SRC, withheld))
    got = await left(read)

    assert [d.namespace for d in got.answer[OPEN_SRC][0]] == [NS]
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())


async def test_the_withheld_copies_read_of_a_namespace_the_audience_cuts_counts_nowhere(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page of `ops`, which the operator reads and the request's audience cuts, was
    built from OPEN_SRC: the check reads `ops`'s withheld copies to learn whether the page
    stands behind the cut, which it notes, and neither that read nor the check counts in
    the request's `Server-Timing` or ledger row."""
    left = _gate(monkeypatch, withheld=set(), cut=frozenset({OPS}))

    def read() -> Awaitable[Any]:
        return links_read.derived_into(ORG, [OPEN_SRC])

    reverse.edges = _dependants(OPEN_SRC, 1)
    without = await left(read)
    reverse.edges.append(_edge("cut", OPEN_SRC, (OPS, "kb/cut.md")))
    got = await left(read)

    assert [d.namespace for d in got.answer[OPEN_SRC][0]] == [NS]
    assert OPS in got.withheld_reads and got.cut == [OPS] and without.cut == []
    assert (got.timing, got.ledger) == (without.timing, without.ledger)


@pytest.mark.parametrize("how", ["platform", "cut"])
@pytest.mark.parametrize("first", ["withheld", "gone"])
async def test_a_page_past_the_one_that_proves_more_leaves_no_note(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch, how: str, first: str
) -> None:
    """Fails when the check of a page that only a row the reader may not read made
    `derived_into` reach leaves what it notes: under a limit of 2, OPEN_SRC has three
    readable pages of `docs`, the third of which proves more, and after them by address
    one of `ops`, which a platform grant admits the operator on or the request's audience
    cuts. A withheld page of `audit`, or a reverse key of `audit` whose edge is gone,
    first by address, takes a place in the first read, so a second read reaches the page
    of `ops`. Its check would leave the `ops` pair for a `namespace.platform_access` audit
    row and the recorded check, or the audience's cut of `ops` in the reply's coverage,
    which a world without that row leaves alone. The gone key's page is checked nowhere,
    so it leaves no `audit` pair either."""
    withheld = ("audit", "kb/withheld.md")
    cut = frozenset({OPS}) if how == "cut" else frozenset()
    left = _gate(monkeypatch, withheld={withheld}, cut=cut)

    def read() -> Awaitable[Any]:
        return links_read.derived_into(ORG, [OPEN_SRC], limit=2)

    reverse.edges = _dependants(OPEN_SRC, 3) + [_edge("ops", OPEN_SRC, (OPS, "kb/ops.md"))]
    without = await left(read)
    if first == "withheld":
        reverse.edges.append(_edge("withheld", OPEN_SRC, withheld))
    else:
        reverse.gone.append(_edge("gone", OPEN_SRC, ("audit", "kb/gone.md")))
    got = await left(read)

    assert OPS in got.withheld_reads and OPS not in without.withheld_reads
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())
    assert (without.audit, without.cut) == ([(ORG, NS)], [])


async def test_the_page_that_proves_more_and_a_cut_or_deleted_page_before_it_keep_their_notes(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks of the pages read up to the one that proves more keep what they note,
    whether a withheld page pushed a read on or not: under a limit of 2, OPEN_SRC has a
    page of `billing`, which the request's audience cuts, a deleted page of `cms`, two
    readable pages of `docs`, then one of `web`, which proves more. The audience's cut of
    `billing` marks the reply's coverage, since the page it cut sorts first and would be
    listed if the audience read it; the deleted page's check keeps the `cms` pair and the
    recorded check, and so does `web`'s."""
    billing, cms, web = "billing", "cms", "web"
    deleted = (cms, "kb/deleted.md")
    withheld = ("audit", "kb/withheld.md")
    left = _gate(monkeypatch, withheld={withheld}, cut=frozenset({billing}))

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        return [_title_row(a, f"Title of {a[1]}") for a in addresses if a != deleted]

    monkeypatch.setattr(documents, "page_documents", page_documents)

    def read() -> Awaitable[Any]:
        return links_read.derived_into(ORG, [OPEN_SRC], limit=2)

    reverse.edges = [
        _edge("billing", OPEN_SRC, (billing, "kb/cut.md")),
        _edge("deleted", OPEN_SRC, deleted),
        *_dependants(OPEN_SRC, 2),
        _edge("web", OPEN_SRC, (web, "kb/web.md")),
    ]
    without = await left(read)
    reverse.edges.append(_edge("withheld", OPEN_SRC, withheld))
    got = await left(read)

    listed, more = without.answer[OPEN_SRC]
    assert [d.namespace for d in listed] == [NS, NS] and more is True
    assert (without.audit, without.cut) == ([(ORG, cms), (ORG, NS), (ORG, web)], [billing])
    viewer = ("VIEWER", int(Role.VIEWER))
    assert without.checks == {(ORG, ns): viewer for ns in (cms, NS, web)}
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())


@pytest.mark.parametrize("how", ["platform", "cut"])
async def test_a_read_that_fails_after_its_checks_leaves_none_of_their_notes(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a check of a read that fails before it is decided leaves what it noted:
    under a limit of 2, a withheld page of `audit` and two readable pages of `docs` fill
    OPEN_SRC's first read, so a second read checks a third page of `docs` and one of
    `ops`, which a platform grant admits the operator on or the request's audience cuts,
    and then its titles read fails. The `ops` pair, its recorded check or the audience's
    cut of `ops` would stand for a read no answer holds; the first read, decided, keeps
    the `docs` pair and check."""
    cut = frozenset({OPS}) if how == "cut" else frozenset()
    left = _gate(monkeypatch, withheld={("audit", "kb/withheld.md")}, cut=cut)
    titled: list[int] = []

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        titled.append(len(addresses))
        if len(titled) > 1:
            raise RuntimeError("the titles read failed")
        return [_title_row(a, f"Title of {a[1]}") for a in addresses]

    monkeypatch.setattr(documents, "page_documents", page_documents)
    reverse.edges = [
        _edge("withheld", OPEN_SRC, ("audit", "kb/withheld.md")),
        *_dependants(OPEN_SRC, 3),
        _edge("ops", OPEN_SRC, (OPS, "kb/ops.md")),
    ]

    async def read() -> None:
        with pytest.raises(RuntimeError, match="titles read failed"):
            await links_read.derived_into(ORG, [OPEN_SRC], limit=2)

    got = await left(read)

    assert len(titled) == 2 and OPS in got.withheld_reads  # the second read checked `ops`
    assert (got.audit, got.checks, got.cut) == (
        [(ORG, NS)],
        {(ORG, NS): ("VIEWER", int(Role.VIEWER))},
        [],
    )


@pytest.mark.parametrize("how", ["platform", "cut"])
async def test_a_page_past_one_documents_proof_keeps_its_notes_for_another_without_one(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A page two documents name keeps what its check noted while one of them stands on
    it: under a limit of 2, a withheld page of `audit` makes OPEN_SRC read on, and its
    second read finds a page of `ops` past the one that proves more. `quiet`, read beside
    OPEN_SRC in the first read, names only that page and proves no more, so the `ops`
    pair and recorded check, or the audience's cut of `ops`, are kept, and a read of
    OPEN_SRC alone leaves them out."""
    quiet, shared = (NS, "kb/quiet.md"), (OPS, "kb/shared.md")
    cut = frozenset({OPS}) if how == "cut" else frozenset()
    left = _gate(monkeypatch, withheld={("audit", "kb/withheld.md")}, cut=cut)
    reverse.edges = [
        _edge("withheld", OPEN_SRC, ("audit", "kb/withheld.md")),
        *_dependants(OPEN_SRC, 3),
        _edge("shared-open", OPEN_SRC, shared),
        _edge("shared-quiet", quiet, shared),
    ]

    both = await left(lambda: links_read.derived_into(ORG, [OPEN_SRC, quiet], limit=2))
    alone = await left(lambda: links_read.derived_into(ORG, [OPEN_SRC], limit=2))

    assert both.answer[OPEN_SRC] == alone.answer[OPEN_SRC]
    assert [d.source_uri for d in both.answer[OPEN_SRC][0]] == [
        e["source_uri"] for e in _dependants(OPEN_SRC, 2)
    ]
    assert both.answer[OPEN_SRC][1] is True
    if how == "cut":
        assert (both.audit, both.cut, alone.cut) == ([(ORG, NS)], [OPS], [])
    else:
        assert (both.audit, alone.audit) == ([(ORG, NS), (ORG, OPS)], [(ORG, NS)])
        listed, more = both.answer[quiet]
        assert [(d.namespace, d.source_uri) for d in listed] == [shared] and more is False
    assert alone.audit == [(ORG, NS)] and alone.cut == []


@pytest.mark.parametrize("how", ["platform", "cut"])
async def test_a_withheld_replacer_leaves_no_audit_pair_recorded_check_cut_or_statement(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the check of a page's replacers, rows the reverse read found, notes or
    counts what a withheld one decides: an operator whom a platform grant admits on `ops`,
    or whose request's audience cuts `ops`, reads PAGE, and a document of `ops` that a read
    of `ops` leaves out replaces it. Its check would leave the `ops` pair for a
    `namespace.platform_access` audit row and the recorded check, or the audience's cut of
    `ops`, and its gate and withheld-copies reads would count in the request's
    `Server-Timing` and ledger row, all of which a world with no replacer leaves alone. The
    page's sources are still checked as addresses: OPEN_SRC notes its namespace."""
    replacer = (OPS, "kb/new.md")
    cut = frozenset({OPS}) if how == "cut" else frozenset()
    left = _gate(monkeypatch, withheld={replacer}, cut=cut)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, replacer, kind="replaces")

    without = await left(lambda: links_read.serve(ORG, PageLinks(declared)))
    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    assert got.notes() == without.notes()
    assert (got.audit, got.checks, got.cut) == (
        [(ORG, NS)],
        {(ORG, NS): ("VIEWER", int(Role.VIEWER))},
        [],
    )
    assert OPS in got.withheld_reads


def _read(rows: int) -> None:
    """One statement of the request that read `rows` rows (`request_work.note_ch_summary`)."""
    request_work.note_ch_summary({"read_rows": rows, "read_bytes": 64 * rows, "elapsed_ns": 10**6})


@pytest.mark.parametrize(
    "hidden",
    [("audit", "kb/hidden.md"), (shadow_of(NS), "kb/labelled.md")],
    ids=["unreached", "labelled"],
)
async def test_a_dependant_the_reader_may_not_read_moves_no_figure(
    reverse: _Reverse, monkeypatch: pytest.MonkeyPatch, hidden: tuple[str, str]
) -> None:
    """Fails when the reverse reads, or a read their rounds decide, count in the request: a
    page of a namespace the caller does not reach, or a labelled page of the derived
    shadow, built from OPEN_SRC adds its key to the rows the keys read reads and its edge
    to those of the edges read, and the unreached one, first by address, takes a place in
    the first read, so a second read twice as wide and the titles read of the page it
    finds run. The request's `Server-Timing` and ledger row would hold them, which a world
    without that page leaves alone; the answer is the same in both."""
    keys, at = reverse.keys, reverse.at

    async def counted_keys(org: str, targets: Any, **kw: Any) -> Any:
        wanted = set(targets)
        _read(sum((e["target_namespace"], e["target_uri"]) in wanted for e in reverse.edges))
        return await keys(org, targets, **kw)

    async def counted_at(org: str, taken: Any, **kw: Any) -> list[LinkRow]:
        _read(sum(map(len, taken.values())))
        return await at(org, taken, **kw)

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        _read(len(addresses))
        return [_title_row(a, f"Title of {a[1]}") for a in addresses]

    monkeypatch.setattr(document_links, "reverse_keys", counted_keys)
    monkeypatch.setattr(document_links, "edges_at", counted_at)
    monkeypatch.setattr(documents, "page_documents", page_documents)

    async def figures() -> tuple[Any, str, dict[str, str]]:
        with request_work.http_owner({}):
            bag = request_work.begin()
            into = await links_read.derived_into(ORG, [OPEN_SRC], limit=2)
            header = server_timing_header(9, 8, narrowed=False)
        return into, header, request_work_columns(bag)

    reverse.edges = _dependants(OPEN_SRC, 3)
    without = await figures()
    reverse.edges.append(_edge("hidden", OPEN_SRC, hidden))
    got = await figures()

    listed, more = got[0][OPEN_SRC]
    assert [d.source_uri for d in listed] == [e["source_uri"] for e in reverse.edges[:2]]
    assert more is True
    assert got == without


async def test_a_drafts_review_refuses_a_source_its_publish_could_not_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft's review serves each source it names as its publish judges it: a deleted
    source, or one named past its head, is recorded only where a live edge of the page
    already holds it at that revision, and is otherwise served unreadable, as one the
    publish refuses, so no review lists a source whose publish answers 422. A replaces
    edge naming a source at that revision does not hold it."""
    from server.knowledge.api.models_anchors import DerivedFromIn

    kept, deleted, ahead, live = ((NS, f"kb/{n}.md") for n in ("kept", "deleted", "ahead", "live"))
    held = {
        kept: TargetHead(4, "h4", "-", True),
        deleted: TargetHead(5, "h5", "-", True),
        ahead: TargetHead(2, "h2", "-", False),
        live: TargetHead(3, "h3", "-", False),
    }

    async def readable(_org: str, targets: Any) -> set[tuple[str, str]]:
        return set(targets)

    async def heads(_org: str, targets: Any) -> dict[tuple[str, str], TargetHead]:
        return {t: held[t] for t in targets}

    async def titles(_org: str, targets: Any) -> dict[tuple[str, str], str]:
        return {}

    monkeypatch.setattr(link_targets, "readable", readable)
    monkeypatch.setattr(link_targets, "heads", heads)
    monkeypatch.setattr(links_read, "titles", titles)
    sent = [
        DerivedFromIn(source_uri=uri, revision=r)
        for (_, uri), r in ((kept, 2), (deleted, 5), (ahead, 3), (live, 3))
    ]
    edges = [
        _edge("e1", kept, target_revision=2),
        _edge("r1", deleted, kind="replaces", declared_by="field", target_revision=5),
    ]
    served = await links_read.named_sources(ORG, PAGE, sent, edges)
    assert [(s.readable, s.state, s.source_uri) for s in served] == [
        (True, "deleted", kept[1]),
        (True, "live", live[1]),
        (False, "deleted", ""),
        (False, "revised", ""),
    ]


async def test_a_drafts_review_names_the_links_its_publish_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draft's review hides the links its publish ends: a `replaces` subset
    stops replacing the field's other documents, which readers find again, and a
    `derived_from` subset stops recording the sources it leaves out; each is served as
    the reviewer may know of it, a document they cannot read without its address. Fails
    too when a review whose publish ends nothing reads anything: the caller read the
    page's edges."""
    from server.knowledge.api.models_anchors import DerivedFromIn

    kept, dropped = (NS, "kb/kept.md"), (NS, "kb/dropped.md")
    edges = [
        _edge("r1", kept, kind="replaces", declared_by="field"),
        _edge("r2", dropped, kind="replaces", declared_by="field"),
        _edge("r3", HIDDEN_SRC, kind="replaces", declared_by="field"),
        _edge("s1", OPEN_SRC),
        _edge("s2", dropped),
    ]
    reads: list[str] = []

    async def readable(_org: str, targets: Any) -> set[tuple[str, str]]:
        reads.append("readable")
        return {t for t in targets if t != HIDDEN_SRC}

    async def page_documents(_org: str, addresses: Any) -> list[PageDocument]:
        reads.append("documents")
        return [_title_row(a, "Dropped") for a in addresses if a == dropped]

    monkeypatch.setattr(link_targets, "readable", readable)
    monkeypatch.setattr(documents, "page_documents", page_documents)
    sources = [DerivedFromIn(source_uri=OPEN_SRC[1], revision=3)]
    unreplaced, unrecorded = await links_read.ended(
        ORG, PAGE, edges, sources=sources, field={kept}, frontmatter=set()
    )
    assert [(r.readable, r.source_uri, r.title, r.live) for r in unreplaced] == [
        (True, dropped[1], "Dropped", True),
        (False, "", "", False),
    ]
    assert [(s.readable, s.source_uri, s.title) for s in unrecorded] == [
        (True, dropped[1], "Dropped")
    ]
    reads.clear()
    nothing = await links_read.ended(ORG, PAGE, edges, sources=None, field=None, frontmatter=set())
    assert (nothing, reads) == (([], []), [])
