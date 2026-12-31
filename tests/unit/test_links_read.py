"""What a reader is told of the documents a page was built from (FR-37, FR-37a): a source
they cannot read is named by its state alone on `knowledge.get`, in the page's source
mark and its notes, and on a search hit; `derived_into` lists only the pages they can
read, a few of each document's at most.

A defect these fail on: an unreadable source's namespace, address, title or revision in
any answer; an unreadable dependant listed or counted; a document with many dependants
taking the share of another listed beside it; a source back to the text used read as
plain `live` on `knowledge.get` or `knowledge.inspect` while its part stays open."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from server.auth import authz, fail_closed, namespace_labels, reach
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.core import ch, label_scope, naming, per_item_scope, pg, request_work
from server.core.label_scope import ItemRef, LabelScope, Removal
from server.core.naming import RESERVED_REFUSED, is_reserved_name, is_shadow, shadow_of, target_of
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import (
    hit_marks,
    item_check,
    link_targets,
    links_read,
    marks_read,
    source_access,
)
from server.knowledge.app.links_read import PageLinks, ServedLinks
from server.knowledge.app.marks_read import DocumentMarks, PageMarks, ServedDocumentMarks
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import TargetHead
from server.knowledge.domain.mark_notes import ServedReplacer
from server.knowledge.domain.marks import Mark
from server.knowledge.domain.sections import DOCUMENT_KEY
from server.knowledge.domain.text_owner import TextOwner
from server.knowledge.store import document_links, document_marks, documents
from server.knowledge.store import mirrors as mirrors_repo
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.document_marks import DocIdentity, DocRow, EpisodeLabel, OpenRead
from server.knowledge.store.documents import PageDocument
from server.memory.app import run_reads
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as

ORG, NS, SECRET = "acme", "docs", "secret-hr"
PAGE = (NS, "kb/summary.md")
OPEN_SRC, HIDDEN_SRC = (NS, "kb/refunds.md"), (SECRET, "salaries/2026.md")
HIDDEN = (SECRET, "salaries/2026.md", "Salary bands 2026")  # what no answer may hold
AT = datetime(2026, 12, 1, 9, 0)
# The checks of which documents the caller may know of, before the reader fixture stands in.
_READABLE, _READABLE_ROWS = link_targets.readable, link_targets.readable_rows
# What `documents.label_judged` answers: the rows it keeps by address, and the hidden ones.
_LabelJudged = tuple[dict[str, dict[str, Any]], set[str]]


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

    async def open_reads(org: str, docs: Any) -> dict[Any, list[OpenRead]]:
        assert docs == [PAGE]
        return {PAGE: [OpenRead(returned, "returned", False, False)]}

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    monkeypatch.setattr(document_marks, "open_reads", open_reads)
    assert await links_read.derived_from(ORG, [PAGE]) == {PAGE: [src]}


@pytest.mark.parametrize("replacer", ["hidden", "unreadable", "read"])
async def test_a_replaced_close_names_its_writer_only_to_a_reader_of_the_replacer(
    monkeypatch: pytest.MonkeyPatch, replacer: str
) -> None:
    """Fails when a mark's `replaced` close names the replacer's writer to a reader who
    cannot read the replacer: a document stored in the shadow of `docs` under a set the
    reader lacks (`hidden`), or one of SECRET, which the reader holds no grant on
    (`unreadable`), replaces PAGE and closes its source mark. Written by a person over
    HTTP in one world and by an agent over MCP in the other, it would serve its writer's
    name, kind and channel in the close of the mark and of each part, so the two worlds
    would answer apart. A reader of the replacer is told who closed the mark."""
    hidden = (f"{NS}~derived", "kb/new.md")
    at = {"hidden": hidden, "unreadable": (SECRET, "kb/new.md"), "read": (NS, "kb/new.md")}

    async def label_hidden(org: str, namespace: str, uris: Any, **_: object) -> set[str]:
        return {u for u in uris if (namespace, u) == hidden}

    monkeypatch.setattr(documents, "label_hidden", label_hidden)
    replaces = _edge("new", PAGE, at[replacer], kind="replaces")
    links = await links_read.serve(ORG, PageLinks({PAGE: [_edge("e1", OPEN_SRC)]}, [replaces]))
    raised = _source_mark((_edge("e1", OPEN_SRC), TargetHead(4, "h4", "-", False)))

    def answer(by: str, channel: Any) -> list[dict[str, Any]]:
        close = marks.Close(
            how="replaced",
            by=by,
            by_kind=marks.actor_kind(by),
            channel=channel,
            at=AT,
            replaced_edge="new",
        )
        closed = marks.close_parts(raised, {p["key"] for p in raised.parts}, close)
        assert closed is not None
        outs = marks_read.mark_outs(
            _served(links, closed), owner=TextOwner(kind="loom"), mode="publish"
        )
        return [o.model_dump(mode="json") for o in outs]

    person, agent = answer("human:xavier", "http"), answer("agent:yara", "mcp")
    (mark,) = person
    closes = [mark["closed"], *(p["closed"] for p in mark["parts"])]
    if replacer == "read":
        assert person != agent
        assert {(c["by"], c["by_kind"], c["by_channel"]) for c in closes} == {
            ("human:xavier", "person", "http")
        }
        return
    assert person == agent
    assert {(c["how"], c["at"], c["by"], c["by_kind"], c["by_channel"]) for c in closes} == {
        ("replaced", "2026-12-01T09:00:00", "", "", "")
    }


SHADOW_PAGE = (naming.shadow_of(NS), PAGE[1])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "state"),
    [
        pytest.param(EpisodeLabel((7, ()), withheld=False), ("returned", 3, 5), id="read"),
        pytest.param(EpisodeLabel((7, ()), withheld=True), ("live", 3, 0), id="withheld"),
        pytest.param(EpisodeLabel((9, ()), withheld=False), ("live", 3, 0), id="other_set"),
    ],
)
async def test_a_shadow_pages_source_takes_the_state_of_an_open_part_only_its_reader_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: EpisodeLabel,
    state: tuple[str, int, int],
) -> None:
    """A page stored in a derived shadow, read under set 7, with a live edge to a source
    whose open source part says `returned`: the part's episode carries set 7, is withheld
    (a document of another label left the mark at the address, or it was carried while
    another text's parse was in force), or carries set 9. Inspect's sources
    (`derived_from`, over the real open marks' read) take the part's state and revisions
    in the first case alone, and the edge's plain state otherwise, as `knowledge.get`
    serves it. Fails when the open marks are read with no episode term, which serves
    another document's part state and revisions to the readers of the head."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW_PAGE[0]: (7,)})

    ch = KeptCH(tmp_path, ddl("document_open_marks"), ddl("document_marks"))
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(document_marks, "_default_client", lambda: ch)
    revised = _source_mark((_edge("e1", OPEN_SRC), TargetHead(4, "h4", "-", False)))
    was_revised = _edge("e1", OPEN_SRC, state="revised", target_revision_now=4)
    returned = _source_mark((was_revised, TargetHead(5, "h3", "-", False)), over=revised)
    held = replace(
        returned, namespace=SHADOW_PAGE[0], mark_id="00000000-0000-4000-8000-0000000000a1"
    )
    row = DocRow(ORG, DocIdentity("-", "-", "-"), "human:dana", {}, 1, label)
    await document_marks.insert(document_marks.EPISODES, [document_marks.mark_row(held, row)])
    await document_marks.insert(document_marks.OPEN, [document_marks.open_row(held, row)])
    back = _edge("e1", OPEN_SRC, SHADOW_PAGE, state="live", target_revision_now=5)

    async def of_documents(org: str, docs: Any, **_: Any) -> list[LinkRow]:
        return [back]

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    (src,) = (await links_read.derived_from(ORG, [SHADOW_PAGE]))[SHADOW_PAGE]
    assert (src.state, src.revision, src.revision_now) == state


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

    async def open_reads(org: str, docs: Any) -> dict[Any, list[OpenRead]]:
        _read(1)
        return {}

    async def readable(org: str, targets: Any) -> set[tuple[str, str]]:
        _read(1)  # one statement, standing for the gate's check and withheld-copies read
        return {t for t in targets if t[0] == NS}

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        _read(len(addresses))
        return [_title_row(a, f"Title of {a[1]}") for a in addresses]

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    monkeypatch.setattr(document_marks, "open_reads", open_reads)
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
        if is_reserved_name(namespace):  # before any read, as the gate refuses a shadow
            raise PermissionError(RESERVED_REFUSED)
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


@pytest.mark.parametrize("how", ["shadow", "removal"])
async def test_a_replacer_a_label_hides_leaves_the_answer_and_figures_of_none(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a replacer the caller's labels hide shows in what a read of PAGE leaves:
    a labelled document stored in the shadow of `docs` under a set the operator lacks, or
    a document of `ops` that carries a removal the operator does not hold, replaces PAGE.
    The answer would name it for a `replaced` close (`replacer_of_edge`: `readable: false`
    for the first, the second's address), its check would leave the `ops` pair for a
    `namespace.platform_access` audit row and the recorded check, and the titles read
    would count it in the request's `Server-Timing` and ledger row, none of which a world
    with no replacer has. The titles read is a keyed read whose cost follows the addresses
    it is sent, and the label condition leaves the hidden replacer out of it."""
    hidden = (f"{NS}~derived", "kb/new.md") if how == "shadow" else (OPS, "kb/new.md")
    left = _gate(monkeypatch, withheld=set(), cut=frozenset())
    judged: list[str] = []
    titled: list[tuple[str, str]] = []

    async def label_judged(org: str, namespace: str, uris: Any, **_: object) -> _LabelJudged:
        _statement()
        judged.append(namespace)
        return {}, {u for u in uris if (namespace, u) == hidden}

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        n = len(addresses)
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 4096 * n, "elapsed_ns": 10**6})
        titled.extend(addresses)
        return [_title_row(a, f"Title of {a[1]}") for a in addresses if a != hidden]

    monkeypatch.setattr(documents, "label_judged", label_judged)
    monkeypatch.setattr(documents, "page_documents", page_documents)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, hidden, kind="replaces")

    without = await left(_collected(PageLinks(declared)))
    got = await left(_collected(PageLinks(declared, [replaces])))

    assert (got.answer, *got.notes()) == (without.answer, *without.notes())
    assert got.answer[1] == request_work.Served()  # nothing on the run's record
    assert judged == [hidden[0]]
    assert titled == [OPEN_SRC, OPEN_SRC]  # each read titles the page's source alone


LEGAL, VAULT, COL = "legal", "vault", "col"
# What `ops` holds: removal entries of legal and vault, whose `everyone` rules lapsed, so
# a reader holds each only where the gate admits it now, and in its shadow a set naming
# legal (7) and one naming legal and vault (8). The shadow of SECRET holds a set naming
# legal (9). With mirrored items, 7 and 9 carry the item set 101, whose one item X is a
# copy in COL's mirror; capped, both shadows hold more sets than one read loads.
_REMOVALS = (Removal(OPS, LEGAL, 0, "everyone"), Removal(OPS, VAULT, 0, "everyone"))
M1 = "acl-" + "a" * 24
X = ItemRef(M1, "https://docs.example.com/x")


def _sets(items: bool, capped: bool) -> dict[str, ShadowSets]:
    carried = (101, 1) if items else ()
    return {
        f"{OPS}~derived": ShadowSets(
            (
                ShadowSet(7, (f"{LEGAL}#0",), *carried),
                ShadowSet(8, (f"{LEGAL}#0", f"{VAULT}#0")),
            ),
            capped=capped,
        ),
        f"{SECRET}~derived": ShadowSets((ShadowSet(9, (f"{LEGAL}#0",), *carried),), capped=capped),
    }


def _stored(namespace: str, uri: str) -> dict[str, Any]:
    """The newest row at `namespace`/`uri`: `ops/kb/new.md` carries vault's removal, and a
    shadow's row carries set 8."""
    shadow = is_reserved_name(namespace)
    return {
        "namespace": namespace,
        "source_uri": uri,
        "version": 1,
        "superseded_at": None,
        "label_set_id": 8 if shadow else 0,
        "reach_removed": [f"{VAULT}#0:everyone"] if uri == "kb/new.md" and not shadow else [],
        "input_namespaces": [],
    }


@dataclass(frozen=True)
class _Judged:
    """What one read by an operator leaves, its label scopes built for real: its answer,
    the request's `Server-Timing` and ledger row figures, the `namespace.platform_access`
    pairs, the checks the stored answer of an idempotent call records, the run's record of
    what it served, whether its answer is the server's, the marks of a read of a mirror on
    the call and on its HTTP request, its `degraded` entries, whether its per-item count
    was left incomplete with the answer's `include_per_item` entry, the marks on the count
    open around it and the namespaces its audience cut."""

    answer: Any
    timing: str
    ledger: dict[str, str]
    audit: list[Any]
    checks: dict[Any, Any]
    served: request_work.Served
    unverified: bool
    mirrored: tuple[bool, bool]
    degraded: list[str]
    per_item: tuple[bool, Any]
    open_count: list[Any]
    cut: list[str]

    def notes(self) -> tuple[Any, ...]:
        """Everything but the answer and whether it is the server's."""
        return (
            self.timing,
            self.ledger,
            self.audit,
            self.checks,
            self.served,
            self.mirrored,
            self.degraded,
            self.per_item,
            self.open_count,
            self.cut,
        )


class _Plan:
    """A read plan over sources that exist, which admits every item asked, or whose
    sources could not be read (`unread`)."""

    failed = False

    def __init__(self, unread: bool) -> None:
        self.unread = unread

    async def check(self, docs: Sequence[dict[str, Any]], *, chunks: bool) -> list[Any]:
        return [SimpleNamespace(document=d) for d in docs]

    check_left_out = check

    def past_age(self, found: Any) -> bool:
        return False


def _labels(
    monkeypatch: pytest.MonkeyPatch,
    *,
    legal: str,
    mirrored: str = "",
    counting: bool = False,
    capped: bool = False,
    fails: str = "",
) -> Callable[[Callable[[], Awaitable[Any]]], Awaitable[_Judged]]:
    """The gate and the label scope loader (`namespace_labels.request_scope`) over the
    label state above, only storage stubbed: a platform grant admits the operator on every
    namespace but vault and SECRET, which refuse it, and legal, which a platform grant
    admits too (`legal="platform"`), whose check cannot be verified (`"unverified"`), or
    which the request's group audience cuts (`"cut"`); each check notes one statement of
    the request, and the read runs inside a count open around it. The rows are those of
    `_stored`. The titles read takes the label scope of the names its addresses are stored
    under, as `documents.page_documents` does, and finds every address live that the scope
    admits. With `mirrored`, sets 7 and 9 carry X, whose item check (`item_check.check`)
    prepares a plan over COL's sources, which marks the request as one that read a mirror
    (`"read"`), or cannot read them and notes `knowledge: mirror_unread` too (`"unread"`),
    and the request serves per-item items. With `counting`, it serves no item instead and
    counts what its scope leaves out (`include_per_item: "own"`). `capped` caps
    the shadows of `ops` and SECRET. With `fails`, the read of the newest rows of `ops`
    (`"check"`), or a titles read sent an address of `ops` (`"read"`), fails."""

    def refused(namespace: str) -> PermissionError | None:
        if namespace in (VAULT, SECRET):
            return PermissionError(f"no grant on {namespace}")
        if namespace == LEGAL and legal == "unverified":
            unread = PermissionError("grants unread")
            unread.unverified = True  # type: ignore[attr-defined]  # as `marks_unverified` marks it
            return unread
        return None

    async def caller(auth: object, role: object, org: str, namespace: str, **_: object) -> bool:
        if is_reserved_name(namespace):  # before any read, as the gate refuses a shadow
            raise PermissionError(RESERVED_REFUSED)
        _statement()  # the gate's reads
        if namespace == LEGAL and legal == "cut":
            reach.note_withheld(namespace)
            raise reach.AudienceWithheld("cut")
        if (error := refused(namespace)) is not None:
            raise error
        return True

    async def served(org: str, namespace: str, uris: Any, **_: object) -> list[str]:
        _statement()
        return list(uris)

    async def removals(org: str) -> namespace_labels._Removals:
        return namespace_labels._Removals(_REMOVALS)

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        return label_scope.Primitives()

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        sets = _sets(bool(mirrored), capped)
        return {s: sets.get(s, ShadowSets(())) for s in shadows}

    async def read_item_sets(org: str, ids: Any) -> list[tuple[int, str, str]]:
        return [(i, X.mirror, X.source_uri) for i in ids if mirrored and i == 101]

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def requested(org: str) -> namespace_labels.Requested:
        return namespace_labels.NONE_REQUESTED

    async def newest(org: str, namespace: str, uris: Any, *_: object) -> dict[str, Any]:
        if fails == "check" and target_of(namespace) == OPS:
            raise OSError("documents unread")
        return {u: _stored(namespace, u) for u in uris}

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        stored = [ns for ns, _ in addresses]
        await label_scope.where_stored({}, org=org, stored=stored)
        scope = await label_scope.scope(org, {target_of(ns) for ns in stored})
        if fails == "read" and OPS in {target_of(ns) for ns in stored}:
            raise OSError("documents unread")
        _statement()
        return [
            _title_row(a, "Refunds" if a == OPEN_SRC else f"Title of {a[1]}")
            for a in addresses
            if label_scope.admits(_stored(*a), scope)
        ]

    async def owners_of(pairs: Any, *, live_only: bool) -> dict[tuple[str, str], str]:
        return {(o, m): COL for o, m in pairs if m == X.mirror}

    async def prepare(org: str, namespaces: Any, **_: Any) -> _Plan:
        """`source_access.prepare` over sources that exist: the mark of a read of a mirror,
        or on a failed read `degraded` and the mark."""
        if mirrored == "unread":
            degradations.partial("knowledge", "mirror_unread")
        request_work.mark_mirrored()
        return _Plan(mirrored == "unread")

    async def refused_collections(org: str, collections: Any) -> dict[str, str]:
        return {}

    class _Client:
        """The statement that finds which sets hold a row the writer wrote: none."""

        async def query_all(self, sql: str, params: Any, settings: Any = None) -> list[Any]:
            return []

    monkeypatch.setattr(link_targets, "readable", _READABLE)
    monkeypatch.setattr(link_targets, "readable_rows", _READABLE_ROWS)
    monkeypatch.setattr(authz, "_check_authorized_claims", caller)
    monkeypatch.setattr(authz, "_check_claims", caller)
    monkeypatch.setattr(link_targets.copy_freshness, "served", served)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "get_client", _Client)
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "requested", requested)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_item_check", item_check.check)
    monkeypatch.setattr(mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_access, "refused_collections", refused_collections)
    monkeypatch.setattr(documents, "_newest", newest)
    # The titles reads of the links read, which a search's own fake of the store's titles
    # leaves alone (`test_knowledge_search_evidence._search`).
    store = SimpleNamespace(
        page_documents=page_documents,
        label_judged=lambda *a, **k: documents.label_judged(*a, **k),
    )
    monkeypatch.setattr(links_read, "documents", store)
    items = (
        PerItemScope(Items.NONE, Rows.OWN, counts=True)
        if counting
        else PerItemScope(Items.ADMITTED, Rows.ADMITTED)
        if mirrored
        else None
    )

    async def world(call: Callable[[], Awaitable[Any]]) -> _Judged:
        http: dict[str, Any] = {}
        opened: list[Any] = []
        with (
            acting_as(_OPERATOR),
            request_work.http_owner(http),
            reach.bound(_GROUP) if legal == "cut" else nullcontext(),
            reach.counting_uncounted(lambda: opened.append("uncounted"), opened.append),
        ):
            bag = request_work.begin()
            degradations.begin()
            with (
                per_item_scope.bound(items) if items is not None else nullcontext(),
                request_work.handler_checks_noted(),
                request_work.collect_served() as kept,
            ):
                if counting:  # a read of the request counts, as a search's does
                    per_item_scope.note_left_out()
                answer = await call()
                per_item = (per_item_scope.uncounted(), per_item_scope.applied_entry())
            return _Judged(
                answer,
                server_timing_header(9, 8, narrowed=False),
                request_work_columns(bag),
                request_work.take_platform_access(),
                request_work.handler_checks(),
                kept,
                fail_closed.answered_unverified(),
                (request_work.mirror_marked(), request_work.http_mirror_marked(http)),
                degradations.current(),
                per_item,
                opened,
                sorted(reach.withheld_namespaces()),
            )

    async def left(call: Callable[[], Awaitable[Any]]) -> _Judged:
        # A task of its own: each read starts from the test's context, with no label scope,
        # gate check or caller's reach another read took.
        return await asyncio.create_task(world(call))

    return left


@pytest.mark.parametrize("legal", ["platform", "unverified"])
@pytest.mark.parametrize("how", ["shadow", "removal"])
async def test_a_hidden_replacers_label_check_leaves_no_note_of_its_namespace(
    monkeypatch: pytest.MonkeyPatch, how: str, legal: str
) -> None:
    """Fails when the label check of a page's replacers leaves on the request what the
    scope of a namespace only a hidden replacer brought in notes: an operator reads PAGE,
    and a document of `ops` that carries vault's removal, which the operator does not
    hold, or one stored in `ops~derived` under set 8, which names vault, replaces it. The
    check builds the scope of `ops`: the gate admits the operator on legal by a platform
    grant, which leaves the pair for a `namespace.platform_access` audit row, the lapsed
    removal of legal leaves the recorded check, and set 7 goes on the run's record as a
    set the read let in. A world with no replacer leaves none of these. When the check of
    legal cannot be verified, the answer is still marked the server's, as a check that
    fails closed marks it."""
    hidden = (f"{OPS}~derived", "kb/new.md") if how == "shadow" else (OPS, "kb/new.md")
    left = _labels(monkeypatch, legal=legal)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, hidden, kind="replaces")

    without = await left(lambda: links_read.serve(ORG, PageLinks(declared)))
    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    assert got.answer.replacer_of_edge == {} and got.answer.replaced_by == {}
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())
    assert (without.audit, without.checks, without.served) == (
        [(ORG, NS)],
        {(ORG, NS): ("VIEWER", int(Role.VIEWER))},
        request_work.Served(),
    )
    assert (got.unverified, without.unverified) == (legal == "unverified", False)


@pytest.mark.parametrize("legal", ["platform", "unverified"])
async def test_a_replacer_the_reader_cannot_read_leaves_no_note_of_its_namespace(
    monkeypatch: pytest.MonkeyPatch, legal: str
) -> None:
    """Fails when the read of whether a replacer the reader cannot read is live leaves on
    the request what its namespace's label scope notes: a live document of SECRET, which
    the gate refuses the operator, replaces PAGE and is served as `readable: false` alone.
    The titles read that finds it live builds the scope of SECRET, whose shadow's set 9
    names legal: a platform grant admits the operator on legal, which leaves the pair for
    a `namespace.platform_access` audit row, and set 9 goes on the run's record as a set
    the read let in, whose target, SECRET, the reply would name. A world with no replacer
    leaves neither. When the check of legal cannot be verified, the answer is still
    marked the server's."""
    left = _labels(monkeypatch, legal=legal)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, (SECRET, "kb/new.md"), kind="replaces")

    without = await left(lambda: links_read.serve(ORG, PageLinks(declared)))
    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    unread = ServedReplacer(False)
    assert got.answer.replacer_of_edge == {"new": unread}
    assert got.answer.replaced_by == {PAGE: unread}
    assert got.notes() == without.notes()
    assert (got.unverified, without.unverified) == (legal == "unverified", False)


async def test_a_replacer_the_reader_reads_notes_its_namespaces_label_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the request leaves out what the label scope of a replacer the reader
    reads lets in: a live document of `ops`, which carries no removal, replaces PAGE and
    is served by its address and title. Its titles read notes the scope of `ops`, as any
    read of a row it serves does: the platform grant that admitted the operator on legal,
    the lapsed removal of legal that the operator holds, and set 7 on the run's record.
    Its reach check notes `ops`."""
    left = _labels(monkeypatch, legal="platform")
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    kept = (OPS, "kb/kept.md")
    replaces = _edge("new", PAGE, kept, kind="replaces")

    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    assert got.answer.replaced_by[PAGE].title == "Title of kb/kept.md"
    viewer = ("VIEWER", int(Role.VIEWER))
    assert got.audit == [(ORG, NS), (ORG, LEGAL), (ORG, OPS)]
    assert got.checks == {(ORG, NS): viewer, (ORG, LEGAL): viewer, (ORG, OPS): viewer}
    assert got.served.admitted == {f"{OPS}~derived": {7}}


def _held_shadow_rows(
    *found: tuple[str, str], sets: dict[tuple[str, str], int] | None = None
) -> Callable[..., Awaitable[_LabelJudged]]:
    """`documents.label_judged` for an operator who holds every label set: a derived
    shadow's row among `found` is kept at version 1 with its label columns (set 7, or its
    set in `sets`), and no source is hidden."""

    async def label_judged(org: str, namespace: str, uris: Any, **_: object) -> _LabelJudged:
        if not is_shadow(namespace):
            return {}, set()  # the condition leaves no row of a target out: nothing is read
        return {
            u: {
                "source_uri": u,
                "version": 1,
                "label_set_id": (sets or {}).get((namespace, u), 7),
                "reach_removed": [],
            }
            for u in uris
            if (namespace, u) in found
        }, set()

    return label_judged


def _collected(links: PageLinks) -> Callable[[], Awaitable[Any]]:
    """`links_read.serve` of `links`, with what it notes on the run's record."""

    async def call() -> tuple[ServedLinks, request_work.Served]:
        with request_work.collect_served() as served:
            return await links_read.serve(ORG, links), served

    return call


def _replaced_by(replacer: tuple[str, str]) -> Callable[[], Awaitable[Any]]:
    """A read of PAGE, which `replacer` replaces, with what it notes on the run's record."""
    return _collected(
        PageLinks({PAGE: [_edge("src", OPEN_SRC)]}, [_edge("new", PAGE, replacer, kind="replaces")])
    )


async def test_a_shadow_replacer_whose_set_the_reader_holds_is_served_as_one_of_its_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replacer stored in the shadow of `ops`, under a set the operator holds,
    is judged by the address it is stored at, which the gate refuses every caller: a read
    of PAGE would serve it as `readable: false`, with no address or title, where a
    replacer stored in `ops` itself is served by both, and its check would note nothing.
    It is served as that one is, under `ops`, its check notes the `ops` pair for the
    `namespace.platform_access` audit row and the recorded check, as for that one, and the
    run's record takes the shadow row's label set beside the reply's own rows."""
    shadow, plain = (f"{OPS}~derived", "kb/new.md"), (OPS, "kb/new.md")
    left = _gate(monkeypatch, withheld=set(), cut=frozenset())
    monkeypatch.setattr(documents, "label_judged", _held_shadow_rows(shadow))

    want = await left(_replaced_by(plain))
    got = await left(_replaced_by(shadow))

    (served, record), (plain_served, _) = got.answer, want.answer
    assert served.replacer_of_edge["new"] == ServedReplacer(
        True, OPS, "kb/new.md", "ops/kb/new.md", "Title of kb/new.md"
    )
    assert served == plain_served and got.notes() == want.notes()
    assert (ORG, OPS) in got.audit and (ORG, OPS) in got.checks
    assert (record.aside, record.namespaces) == ({OPS}, set())
    assert (record.label_sets, record.fallback_shadows) == ({(shadow[0], 7)}, set())


async def test_a_shadow_replacer_in_the_replaced_documents_shadow_shows_no_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A history of a kept document stored in `docs~derived` reads the edges naming it
    under that name: a replacer stored in the same shadow is named by its address alone,
    as one in the replaced document's namespace is."""
    shadow = f"{NS}~derived"
    left = _gate(monkeypatch, withheld=set(), cut=frozenset())
    monkeypatch.setattr(documents, "label_judged", _held_shadow_rows((shadow, "kb/new.md")))
    edge = _edge("new", (shadow, PAGE[1]), (shadow, "kb/new.md"), kind="replaces")

    got = await left(_collected(PageLinks({}, [edge])))

    served, _ = got.answer
    assert served.replacer_of_edge["new"] == ServedReplacer(
        True, NS, "kb/new.md", "kb/new.md", "Title of kb/new.md"
    )


async def test_a_shadow_replacer_leaves_a_reply_that_noted_no_row_its_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shadow replacer is noted as one of the reply's own rows: the history
    of a document of `docs` (`knowledge.inspect`, whose handler notes no row), whose label
    scope let in set 9 of `docs~derived`, names a replacer stored in `ops~derived` under
    set 7. Noted as the reply's own, `ops` would stand for every row the reply served, and
    the record would take set 7 alone, losing set 9 of the document it served. Noted beside
    the reply's own rows, the record still takes its fallback, every set the request's
    label scopes let in, with `ops` and set 7."""
    shadow = (f"{OPS}~derived", "kb/new.md")
    left = _gate(monkeypatch, withheld=set(), cut=frozenset())
    monkeypatch.setattr(documents, "label_judged", _held_shadow_rows(shadow))
    recorded: list[tuple[set[str], request_work.Served]] = []

    async def record(rec: object, names: set[str], served: request_work.Served, **_: Any) -> None:
        recorded.append((names, served))

    monkeypatch.setattr(run_reads, "_record", record)
    links = PageLinks({}, [_edge("new", PAGE, shadow, kind="replaces")])

    async def inspect() -> None:
        with request_work.collect_served() as served:
            request_work.note_admitted({f"{NS}~derived": (9,)}, {})  # the document's scope
            await links_read.serve(ORG, links)
        rec = cast(run_reads.Recording, None)  # the patched `_record` reads none of it
        await run_reads.record_reply(rec, OPERATIONS_BY_NAME["knowledge.inspect"], NS, served)

    await left(inspect)

    ((names, served),) = recorded
    assert served.fallback_shadows == {f"{NS}~derived"}  # set 9 of the document served
    assert served.label_sets == {(shadow[0], 7)}
    assert names == {NS, OPS} and served.namespaces == set()


async def test_a_revision_between_the_label_check_and_the_titles_read_is_noted_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revision of the replacer stored between its label check and its titles read is
    served by its title, so the set the label check read is not the served row's: the
    replacer is noted without label columns, and the record takes every set the request
    reads in the shadow rather than one the reply did not serve. Under the label scope
    loader the titles read lets in set 7 of `ops~derived`, the set the operator holds of
    the two there, so the fallback records it."""
    shadow = (f"{OPS}~derived", "kb/new.md")
    left = _labels(monkeypatch, legal="platform")

    async def newest(org: str, namespace: str, uris: Any, *_: object) -> dict[str, Any]:
        row = {"version": 1, "superseded_at": None, "label_set_id": 7, "reach_removed": []}
        return {u: {**row, "source_uri": u, "input_namespaces": []} for u in uris}

    async def page_documents(org: str, addresses: Any) -> list[PageDocument]:
        await label_scope.where_stored({}, org=org, stored=[ns for ns, _ in addresses])
        return [{**_title_row(a, f"Title of {a[1]}"), "version": 2} for a in addresses]

    monkeypatch.setattr(documents, "_newest", newest)
    monkeypatch.setattr(links_read.documents, "page_documents", page_documents)

    got = await left(_replaced_by(shadow))

    served, record = got.answer
    assert served.replacer_of_edge["new"].title == "Title of kb/new.md"
    assert (record.label_sets, record.fallback_shadows) == (set(), {shadow[0]})
    assert record.admitted == {shadow[0]: {7}}


@pytest.mark.parametrize("how", ["withheld", "cut"])
async def test_a_kept_shadow_replacer_the_reader_does_not_reach_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A replacer stored in the shadow of `ops` under a set the operator holds, at an
    address of `ops` withheld from reads, or in `ops` when the request's audience cuts it,
    is one the reader does not reach through its target: it is served `readable: false`,
    with no address or title, and the run's record takes nothing of it."""
    shadow = (f"{OPS}~derived", "kb/new.md")
    withheld = {(OPS, "kb/new.md")} if how == "withheld" else set()
    cut = frozenset({OPS}) if how == "cut" else frozenset()
    left = _gate(monkeypatch, withheld=withheld, cut=cut)
    monkeypatch.setattr(documents, "label_judged", _held_shadow_rows(shadow))

    got = await left(_replaced_by(shadow))

    served, record = got.answer
    assert served.replacer_of_edge["new"] == ServedReplacer(False)
    assert served.replaced_by[PAGE] == ServedReplacer(False)
    assert record == request_work.Served()


async def test_a_shadow_replacer_with_no_row_to_judge_stays_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacer whose edge names an address in the shadow of `ops` where the label check
    finds no row is not one the label condition admitted, so the reach of `ops` is not
    asked for it: it is served `readable: false`, only PAGE's source has its namespace
    checked, and the run's record takes nothing of it."""
    shadow = (f"{OPS}~derived", "kb/gone.md")
    left = _gate(monkeypatch, withheld=set(), cut=frozenset())
    monkeypatch.setattr(documents, "label_judged", _held_shadow_rows())

    got = await left(_replaced_by(shadow))

    served, record = got.answer
    assert served.replacer_of_edge["new"] == ServedReplacer(False)
    assert (got.audit, got.withheld_reads) == ([(ORG, NS)], [NS])
    assert record == request_work.Served()


@pytest.mark.document_anchors  # the real `links_read.replacers`
async def test_a_list_rows_replacer_is_the_only_one_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list row serves one replacer of its document, the one it ranks first: two
    replacers the operator reads, in `ops~derived` under set 7 at a newer edge and under
    set 8 at an older one, replace PAGE, and the record takes the served one's set alone.
    A read that serves no `replaced` close builds no edge's replacer."""
    new, old = (f"{OPS}~derived", "kb/new.md"), (f"{OPS}~derived", "kb/old.md")
    left = _gate(monkeypatch, withheld=set(), cut=frozenset())
    monkeypatch.setattr(documents, "label_judged", _held_shadow_rows(new, old, sets={old: 8}))
    edges = [
        cast(LinkRow, {**_edge("new", PAGE, new, kind="replaces"), "version": 2}),
        cast(LinkRow, {**_edge("old", PAGE, old, kind="replaces"), "version": 1}),
    ]

    async def naming(org: str, docs: Any, **_: Any) -> list[LinkRow]:
        return edges

    monkeypatch.setattr(document_links, "naming", naming)

    async def listed() -> tuple[Any, request_work.Served]:
        with request_work.collect_served() as served:
            return await links_read.replacers(ORG, [PAGE]), served

    got = await left(listed)

    replacers, record = got.answer
    assert replacers[PAGE].source_uri == "kb/new.md"
    assert record.label_sets == {(new[0], 7)}


@pytest.mark.parametrize("mirrored", ["read", "unread"])
@pytest.mark.parametrize("replacer", ["hidden", "unreadable"])
async def test_a_replacers_item_checks_leave_no_mirror_mark_or_degraded_entry(
    monkeypatch: pytest.MonkeyPatch, replacer: str, mirrored: str
) -> None:
    """Fails when a label scope that only a replacer the reader may not know of brings in
    marks the request as one that read a mirror, or leaves its `degraded` entry: the
    request serves per-item items, and a document of `ops` that carries vault's removal
    (hidden), or a live one of SECRET, which the gate refuses (unreadable), replaces PAGE.
    The label check, or the read of whether the replacer is live, builds that namespace's
    scope, whose set 7 or 9 carries X: X's check prepares a plan over COL's sources, which
    marks the call and its HTTP request, and notes `knowledge: mirror_unread` when the
    sources cannot be read. The mark would take the answer's store parts off
    `Server-Timing` and end the client's automatic reads. A world with no replacer leaves
    neither. A check of X that could not be verified still marks the answer the server's."""
    at = (OPS, "kb/new.md") if replacer == "hidden" else (SECRET, "kb/new.md")
    left = _labels(monkeypatch, legal="platform", mirrored=mirrored)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, at, kind="replaces")

    without = await left(lambda: links_read.serve(ORG, PageLinks(declared)))
    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    assert got.notes() == without.notes()
    assert (without.mirrored, without.degraded) == ((False, False), [])
    assert (got.unverified, without.unverified) == (mirrored == "unread", False)


@pytest.mark.parametrize("replacer", ["hidden", "unreadable"])
async def test_a_capped_shadow_a_replacer_the_reader_may_not_know_of_brings_in_keeps_the_count(
    monkeypatch: pytest.MonkeyPatch, replacer: str
) -> None:
    """Fails when a label scope that only a replacer the reader may not know of brings in
    takes the count off the answer's `include_per_item` entry: the request serves no item
    and counts what its scope leaves out, the shadows of `ops` and SECRET hold more sets
    than one read loads, and a document of `ops` that carries vault's removal (hidden), or
    a live one of SECRET, which the gate refuses (unreadable), replaces PAGE. The label
    check, or the read of whether the replacer is live, builds that namespace's scope,
    whose capped shadow leaves its count incomplete, so the entry would name no count
    where a world with no replacer names one. The answer's count holds none of the rows
    of that scope."""
    at = (OPS, "kb/new.md") if replacer == "hidden" else (SECRET, "kb/new.md")
    left = _labels(monkeypatch, legal="platform", counting=True, capped=True)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, at, kind="replaces")

    without = await left(lambda: links_read.serve(ORG, PageLinks(declared)))
    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    uncounted, entry = without.per_item
    assert not uncounted and entry is not None and entry.left_out == 0
    assert got.notes() == without.notes()


async def test_a_label_check_held_apart_checks_no_item_for_a_count_it_drops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a label scope built inside `judged_apart` checks the items of its sets
    only to count what the request leaves out, though the block keeps that count from the
    answer: the request counts (`include_per_item: "own"`), and a document of `ops` that
    carries vault's removal replaces PAGE. The label check builds the scope of `ops`,
    whose set 7 carries X, and would load and check X for the count alone
    (`_readable_item_sets`'s `counting`), private statements that change nothing."""
    left = _labels(monkeypatch, legal="platform", mirrored="read", counting=True)
    counted: list[list[int]] = []
    read = namespace_labels._readable_item_sets

    async def readable_item_sets(org: str, sets: Any, **kw: Any) -> Any:
        if kw.get("counting") and sets:
            counted.append(sorted(s.label_set_id for s in sets))
        return await read(org, sets, **kw)

    monkeypatch.setattr(namespace_labels, "_readable_item_sets", readable_item_sets)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, (OPS, "kb/new.md"), kind="replaces")

    without = await left(lambda: links_read.serve(ORG, PageLinks(declared)))
    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    assert counted == []
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())


@pytest.mark.parametrize("capped", [False, True], ids=["sets", "capped"])
async def test_an_audience_cut_only_a_hidden_replacer_brings_in_leaves_the_open_count_alone(
    monkeypatch: pytest.MonkeyPatch, capped: bool
) -> None:
    """Fails when a label scope that only a hidden replacer brings in notes on the count
    open around the read: the request's group audience cuts legal, which the operator
    reads, and a document of `ops` that carries vault's removal replaces PAGE. The label
    check builds the scope of `ops`, whose set 7 names legal, so the audience withheld its
    rows for their label, which the scope would note on that count for it to settle
    (`reach.note_label_withheld`); with the shadow capped, a set no one read may be one,
    and the scope would mark that count open (`reach.note_uncounted`). A world with no
    replacer notes neither, and the audience cut no namespace of its own."""
    left = _labels(monkeypatch, legal="cut", capped=capped)
    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    replaces = _edge("new", PAGE, (OPS, "kb/new.md"), kind="replaces")

    without = await left(lambda: links_read.serve(ORG, PageLinks(declared)))
    got = await left(lambda: links_read.serve(ORG, PageLinks(declared, [replaces])))

    assert (without.open_count, without.cut) == ([], [])
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())


@pytest.mark.document_anchors  # the unit conftest answers `replaces_naming` with none otherwise
@pytest.mark.parametrize("read", ["label check", "search prior"])
async def test_a_hidden_replacers_failed_read_serves_the_page_and_marks_the_answer(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when a read of a replacer that a label hides fails the page, or notes it:
    the document of `ops` that carries vault's removal replaces PAGE, or a search's hit
    `team/docs/old.md`, and the label check of `ops`'s rows, or the search prior's read of
    the live replacers, fails. The page would be served with no links (`LINKS_UNREAD`) and
    `knowledge: links_unread`, or the search would note `knowledge: replacers_unread`,
    which a world with no replacer, where neither read runs, does not. A replacer no read
    judged is taken as hidden, and the answer is marked the server's, as a check that
    could not be verified marks it."""
    from server.knowledge.domain.lifecycle import LifecycleMap
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search

    left = _labels(
        monkeypatch, legal="platform", fails="check" if read == "label check" else "read"
    )
    hidden = (OPS, "kb/new.md")
    found: list[LinkRow] = []

    async def naming(org: str, docs: Any, **_: object) -> list[LinkRow]:
        return [e for e in found if (e["target_namespace"], e["target_uri"]) in docs]

    monkeypatch.setattr(document_links, "naming", naming)

    async def page() -> Any:
        return await links_read.serve_read(ORG, PageLinks(declared, list(found)))

    async def search() -> list[str]:
        rows = [_row("docs/old.md", {}), _row("docs/new.md", {})]
        chunks = [_chunk("docs/old.md", score=0.81), _chunk("docs/new.md", at=5, score=0.80)]
        out = await _search(
            monkeypatch, rows, chunks, lifecycles=LifecycleMap(), prefer=["current"]
        )
        return [h.source_uri for h in out.results]

    declared = {PAGE: [_edge("src", OPEN_SRC)]}
    target = PAGE if read == "label check" else ("team", "docs/old.md")
    call = page if read == "label check" else search
    without = await left(call)
    found.append(_edge("new", target, hidden, kind="replaces"))
    got = await left(call)

    assert got.answer is not links_read.LINKS_UNREAD
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())
    assert (got.unverified, without.unverified, without.degraded) == (True, False, [])


@pytest.mark.document_anchors  # the unit conftest answers `replacers` with none otherwise
async def test_the_reverse_read_that_finds_a_hidden_replacer_counts_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the reverse read of the replaces edges naming PAGE counts in the
    request: it is sent PAGE whoever replaces it, and the rows and bytes it reads grow
    with each edge it finds, the hidden replacer's among them, so a get or a history of
    PAGE (`read_links`, then `serve_read`) and a list row of it (`replacers`) would carry
    the hidden replacer in `Server-Timing` and the ledger row."""
    left = _labels(monkeypatch, legal="platform")
    found: list[LinkRow] = []

    async def of_documents(org: str, docs: Any, **_: object) -> list[LinkRow]:
        _statement()
        return [_edge("src", OPEN_SRC)]

    async def naming(org: str, docs: Any, **_: object) -> list[LinkRow]:
        n = 1 + len(found)
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 4096 * n, "elapsed_ns": 10**6})
        return [e for e in found if (e["target_namespace"], e["target_uri"]) in docs]

    monkeypatch.setattr(document_links, "of_documents", of_documents)
    monkeypatch.setattr(document_links, "naming", naming)

    async def read() -> tuple[ServedLinks, Any]:
        links = await links_read.read_links(ORG, [PAGE], replaced_by=True)
        return await links_read.serve_read(ORG, links), await links_read.replacers(ORG, [PAGE])

    without = await left(read)
    found.append(_edge("new", PAGE, (OPS, "kb/new.md"), kind="replaces"))
    got = await left(read)

    assert got.answer[0].replacer_of_edge == {} and got.answer[1] == {}
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())


@pytest.mark.document_anchors  # the unit conftest answers `replaces_naming` with none otherwise
async def test_a_searchs_current_prior_reads_a_hidden_replacer_as_no_replacer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `knowledge.search` with `prefer: ["current"]` leaves in the request
    what a replacer of a hit that a label hides decides: the document of `ops` that
    carries vault's removal replaces `team/docs/old.md`. The reverse read finds its edge,
    and the read of the live ones among the replacers (`links_read.superseded`) builds
    the scope of `ops`, which would leave the `legal` pair for a
    `namespace.platform_access` audit row, the recorded check and set 7 on the run's
    record, and both reads would count in `Server-Timing` and the ledger row. A world with
    no replacer leaves none of these, and both rank the hits alike; a live replacer the
    label condition keeps ranks the document it replaces below its peer."""
    from server.knowledge.domain.lifecycle import LifecycleMap
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search

    left = _labels(monkeypatch, legal="platform")
    rows = [_row("docs/old.md", {}), _row("docs/new.md", {})]
    chunks = [_chunk("docs/old.md", score=0.81), _chunk("docs/new.md", at=5, score=0.80)]
    found: list[LinkRow] = []

    async def naming(org: str, docs: Any, **_: object) -> list[LinkRow]:
        n = 1 + len(found)
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 4096 * n, "elapsed_ns": 10**6})
        return [e for e in found if (e["target_namespace"], e["target_uri"]) in docs]

    monkeypatch.setattr(document_links, "naming", naming)

    async def search() -> list[str]:
        out = await _search(
            monkeypatch, rows, chunks, lifecycles=LifecycleMap(), prefer=["current"]
        )
        return [h.source_uri for h in out.results]

    old = ("team", "docs/old.md")
    without = await left(search)
    found.append(_edge("new", old, (OPS, "kb/new.md"), kind="replaces"))
    got = await left(search)
    found[:] = [_edge("kept", old, (OPS, "kb/kept.md"), kind="replaces")]
    kept = await left(search)

    assert without.answer == ["docs/old.md", "docs/new.md"]
    assert (got.answer, *got.notes()) == (without.answer, *without.notes())
    assert kept.answer == ["docs/new.md", "docs/old.md"]


async def test_a_label_check_held_apart_keeps_the_fail_closed_mark_and_no_read_of_limits() -> None:
    """Fails when a read inside `judged_apart` that could not verify a check leaves the
    answer marked as whole once the block ends, though no outer block hears it, or when a
    read of a collection's limits it makes fills the request's memo, which a later read
    of the request would take instead of reading. The block still reads a read of limits
    the request made."""

    async def run() -> tuple[bool, set[tuple[str, str]], set[tuple[str, str]]]:
        request_work.begin()
        per_item_scope.bind(PerItemScope(Items.ADMITTED, Rows.ADMITTED))
        made: per_item_scope.LimitsRead = asyncio.get_running_loop().create_future()
        made.set_result({})
        per_item_scope.limits_read()[(ORG, "kept")] = made
        with namespace_labels.judged_apart():
            inside = per_item_scope.limits_read()
            seen = set(inside)
            inside[(ORG, COL)] = made
            fail_closed.note_answered_unverified()
        return fail_closed.answered_unverified(), seen, set(per_item_scope.limits_read())

    marked, seen, kept = await asyncio.create_task(run())
    assert marked
    assert seen == {(ORG, "kept")}
    assert kept == {(ORG, "kept")}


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
