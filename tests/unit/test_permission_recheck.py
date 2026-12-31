"""`recheck_permissions` on `knowledge.search` and `search.query`: the first `n` per-item
hits of a served page are rechecked live, all at once, before their section is cut; a hit
the caller can no longer read leaves the page without a count, one whose recheck gets no
answer is served and named by ref, and each outcome is kept for the request by reader and
stored address. `fresh.item_of` and `fresh.verify` are recorders here."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from annotated_types import Le

from server.core import cut_deadline, request_work
from server.core.diagnostics import private_work
from server.core.errors import PastTimeUnsupportedError
from server.core.fresh import Fresh, FreshItem, FreshUnavailable
from server.core.read_envelope import CoverageNotes, SourceNote
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import knowledge_search, permission_recheck
from server.knowledge.app import past_time as knowledge_past
from server.knowledge.app.source_corpus import LostCorpus
from server.knowledge.store.documents import PageDocument
from server.live.app.reach import LiveReach
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search import fanout, plan, sections
from server.memory.app.loom_search.sections import (
    SectionResult,
    finish_section,
    register_section,
    run_sections,
)
from server.observability import budgets, event_args, genai
from server.operations.applied_fields import APPLIED_FIELDS
from server.settings import settings
from server.settings.catalog import RECHECK_CEILING, KnowledgeSettings
from tests.unit._search_plan import NO_DEADLINE, section_plan
from tests.unit.fusion_fake import DEFAULT_FUSION

ORG, NS = "acme", "team"
MIRROR = "acl-" + "a" * 24
OTHER_MIRROR = "acl-" + "b" * 24


def _hit(uri: str, *, mirror: str | None = MIRROR, chunk: int = 0) -> _SearchHit:
    """A hit of `uri`'s section `chunk` in the collection; one served from `mirror`'s row
    when given, else a namespace-wide copy."""
    hit = _SearchHit(
        source_uri=uri,
        chunk_idx=chunk,
        content=f"text of {uri}",
        tags=[],
        distance=0.2,
        similarity=0.8,
        namespace=NS,
        ref=f"doc:{uri}",
    )
    if mirror is not None:
        hit._stored_at = (mirror, f"{uri}#src")
    return hit


def _row(hit: _SearchHit) -> PageDocument:
    return _row_at(*(hit._stored_at or (hit.namespace, hit.source_uri)))


def _row_at(namespace: str, uri: str) -> PageDocument:
    return PageDocument(
        namespace=namespace,
        source_uri=uri,
        title="",
        source_link="",
        source_modified_at="",
        actor="system:source-sync",
        metadata="{}",
        version=1,
        content_sha256="",
        tags=[],
        format="",
        source_class="",
        protected_by="",
        revision=0,
        hidden_json="",
        hidden_visible=(),
    )


def _rows(hits: list[_SearchHit]) -> dict[tuple[str, str], PageDocument]:
    return {(r["namespace"], r["source_uri"]): r for r in map(_row, hits)}


def _fresh(state: str = "present") -> Fresh:
    return Fresh(read_at=datetime.now(UTC), changed=False, state=state)  # type: ignore[arg-type]


@dataclass
class Upstream:
    """The recorders standing in for `fresh.item_of` and `fresh.verify`: each verify's
    item address, deadline and audit namespace, and the answer for an address."""

    answers: dict[str, Fresh | FreshUnavailable] = field(default_factory=dict)
    verified: list[str] = field(default_factory=list)
    deadlines: list[float] = field(default_factory=list)
    audit_namespaces: list[str] = field(default_factory=list)
    item_of_none: set[str] = field(default_factory=set)
    not_mirrored: set[str] = field(default_factory=set)
    reader: str = "subject:alice@example.com"
    bot: str = ""
    audience: str = ""
    gate: asyncio.Event | None = None
    in_flight: int = 0
    most_in_flight: int = 0

    def item_of(self, org: str, namespace: str, row: Any) -> Any:
        assert (org, namespace) == (ORG, NS)
        uri = row["source_uri"]
        if uri in self.item_of_none:
            return None
        return SimpleNamespace(
            source_uri=uri,
            mirrored=uri not in self.not_mirrored,
            copy_namespace=row["namespace"],
        )

    async def verify(
        self, item: Any, reach: Any, *, deadline: float, audit_namespace: str
    ) -> Fresh | FreshUnavailable:
        self.verified.append(item.source_uri)
        self.deadlines.append(deadline)
        self.audit_namespaces.append(audit_namespace)
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                await self.gate.wait()
            return self.answers.get(item.source_uri, _fresh())
        finally:
            self.in_flight -= 1


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    fake = Upstream()
    monkeypatch.setattr(permission_recheck.fresh, "item_of", fake.item_of)
    monkeypatch.setattr(permission_recheck.fresh, "verify", fake.verify)
    monkeypatch.setattr(
        permission_recheck.broker,
        "request_reach",
        lambda auth: LiveReach(
            org=ORG,
            subject="",
            principal="",
            reader=fake.reader,
            bot=fake.bot,
            audience=fake.audience,
        ),
    )
    return fake


async def _recheck(hits: list[_SearchHit], n: int, **kw: Any) -> list[_SearchHit]:
    return await permission_recheck.recheck_page(
        ORG,
        hits,
        kw.pop("rows", None) or _rows(hits),
        n=n,
        auth=None,
        deadline=time.monotonic() + 5,
    )


async def test_the_first_n_per_item_hits_are_rechecked_in_served_order(
    upstream: Upstream,
) -> None:
    """Fails when a namespace-wide copy is rechecked, a per-item hit past the first `n`
    is asked of its source, or the order is not the served one."""
    hits = [
        _hit("doc://1"),
        _hit("doc://shared-1", mirror=None),
        _hit("doc://2"),
        _hit("doc://3"),
        _hit("doc://shared-2", mirror=None),
        _hit("doc://4"),
        _hit("doc://5"),
    ]
    served = await _recheck(hits, 3)
    assert upstream.verified == ["doc://1#src", "doc://2#src", "doc://3#src"]
    assert served == hits
    assert [h._recheck_admitted for h in hits] == [True, False, True, True, False, False, False]
    assert permission_recheck.page_notes(3, served, None).recheck_unavailable == []


async def test_a_hit_the_caller_can_no_longer_read_leaves_the_page_uncounted(
    upstream: Upstream,
) -> None:
    """Fails when a revoked hit is served, the page is refilled, the hit that takes its
    place is not rechecked, the hit is named in the notes, or `rechecked` is the number of
    rechecks rather than the served `n`."""
    hits = [_hit("doc://1"), _hit("doc://2"), _hit("doc://3"), _hit("doc://4")]
    upstream.answers["doc://2#src"] = _fresh("no_access")
    served = await _recheck(hits, 3)
    assert [h.source_uri for h in served] == ["doc://1", "doc://3", "doc://4"]
    assert upstream.verified == ["doc://1#src", "doc://2#src", "doc://3#src", "doc://4#src"]
    notes = permission_recheck.page_notes(3, served, None)
    assert (notes.rechecked, notes.recheck_unavailable) == (3, [])
    assert permission_recheck.page_notes(5, served, None).rechecked == 5


async def test_a_revoked_items_place_is_rechecked_in_one_more_round(
    upstream: Upstream,
) -> None:
    """A revoked item's place among the first `n` per-item hits goes to the next per-item
    hit of the page, rechecked in a second round; a place that round frees again goes to
    the next per-item hit unrechecked and named: fails when a third round asks, when a
    cut of the page can serve a per-item hit among its first `n` unrechecked and unnamed,
    when a namespace-wide copy is asked, or when the page is refilled past its hits."""

    def page() -> list[_SearchHit]:
        return [
            _hit("doc://1"),
            _hit("doc://2"),
            _hit("doc://shared", mirror=None),
            _hit("doc://3"),
            _hit("doc://4"),
        ]

    upstream.answers["doc://2#src"] = _fresh("no_access")
    served = await _recheck(page(), 2)
    assert [h.source_uri for h in served] == ["doc://1", "doc://shared", "doc://3", "doc://4"]
    assert upstream.verified == ["doc://1#src", "doc://2#src", "doc://3#src"]
    assert permission_recheck.page_notes(2, served, None).recheck_unavailable == []
    upstream.verified.clear()
    upstream.answers["doc://3#src"] = _fresh("no_access")
    served = await _recheck(page(), 2)
    assert [h.source_uri for h in served] == ["doc://1", "doc://shared", "doc://4"]
    assert upstream.verified == ["doc://1#src", "doc://2#src", "doc://3#src"]
    assert [h._recheck_admitted for h in served] == [True, False, False]
    assert permission_recheck.page_notes(2, served, None).recheck_unavailable == ["doc:doc://4"]
    upstream.verified.clear()
    short = [_hit("doc://6"), _hit("doc://7")]
    upstream.answers["doc://7#src"] = _fresh("no_access")
    assert await _recheck(short, 2) == short[:1]
    assert upstream.verified == ["doc://6#src", "doc://7#src"]


@pytest.mark.parametrize("n", [1, 3, 10])
async def test_a_page_whose_every_item_is_revoked_asks_at_most_2n_items(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch, n: int
) -> None:
    """A caller who lost every item of a page upstream: fails when the recheck asks about
    more than `2n` items or in more than two rounds, as a loop until `n` survive would ask
    about every per-item hit of the page one round after another, or when a place left
    after the second round is served unnamed."""
    hits = [_hit(f"doc://{i}") for i in range(30)]
    upstream.answers.update({f"doc://{i}#src": _fresh("no_access") for i in range(30)})
    rounds: list[int] = []
    recheck = permission_recheck.recheck

    async def counted(org: str, targets: Any, **kw: Any) -> Any:
        rounds.append(len(targets))
        return await recheck(org, targets, **kw)

    monkeypatch.setattr(permission_recheck, "recheck", counted)
    served = await _recheck(hits, n)
    assert len(upstream.verified) == 2 * n and rounds == [n, n]
    assert served == hits[2 * n :]
    notes = permission_recheck.page_notes(n, served, None)
    assert notes.recheck_unavailable == [h.ref for h in hits[2 * n : 3 * n]]


def _page_of(letters: str) -> list[_SearchHit]:
    return [_hit(f"doc://{letter}") for letter in letters]


async def _render_twice() -> list[_SearchHit]:
    """Two renders with `n: 2` of a page whose items but `b` are revoked upstream: the
    first of `a` to `c` asks about `a` and `b`, then `c`; a wider one of `a` to `e` skips
    `a` and `c`, so its places move onto `d`, then `e`. What the wider one serves."""
    await _recheck(_page_of("abc"), 2)
    return await _recheck(_page_of("abcde"), 2)


async def test_every_render_of_a_page_asks_at_most_2n_items_in_all(upstream: Upstream) -> None:
    """A later render of a page skips the items an earlier one found revoked, so its
    places move onto hits no render asked about: fails when the page's renders ask about
    more than `2n` items together, when a hit past them is served unnamed, or when its
    outcome is kept, so another page of the request could not ask about it."""
    upstream.answers.update({f"doc://{letter}#src": _fresh("no_access") for letter in "acde"})
    with request_work.bind(request_work.RequestWork()):
        with permission_recheck.one_page():
            served = await _render_twice()
        assert [h.source_uri for h in served] == ["doc://b", "doc://e"]
        assert upstream.verified == [f"doc://{letter}#src" for letter in "abcd"]
        assert permission_recheck.page_notes(2, served, None).recheck_unavailable == [served[1].ref]
        with permission_recheck.one_page():
            assert await _recheck(_page_of("e"), 1) == []
    assert upstream.verified[4:] == ["doc://e#src"]


@pytest.mark.parametrize("op", ["knowledge.search", "search.query"])
async def test_each_search_op_bounds_the_asks_of_its_page_over_every_render(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """`knowledge.search` and `search.query`'s sections each serve one page: fails when
    either lets the renders of its page ask about more than `2n` items together."""
    upstream.answers.update({f"doc://{letter}#src": _fresh("no_access") for letter in "acde"})

    async def ordinary(input: KnowledgeSearchInput, **kw: Any) -> KnowledgeSearchOutput:
        await _render_twice()
        return KnowledgeSearchOutput(results=[], embedding_model="m")

    async def run(plan: Any, deadline: Any) -> list[SectionResult]:
        await _render_twice()
        return []

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ordinary)
    monkeypatch.setattr(fanout, "run_sections", run)
    with request_work.bind(request_work.RequestWork()):
        if op == "knowledge.search":
            await knowledge_search.handle_knowledge_search(
                KnowledgeSearchInput(org=ORG, namespace=NS, query="q", recheck_permissions=2)
            )
        else:
            await fanout.search_sections(section_plan(), NO_DEADLINE)
    assert upstream.verified == [f"doc://{letter}#src" for letter in "abcd"]


async def test_every_hit_of_a_revoked_item_leaves_the_page(upstream: Upstream) -> None:
    """A document keeps a hit per section: fails when a hit of a revoked item past the
    first `n` per-item hits is served, or is asked of its source again."""
    first, later = _hit("doc://d"), _hit("doc://d", chunk=4)
    others = [_hit("doc://e"), _hit("doc://f")]
    upstream.answers["doc://d#src"] = _fresh("no_access")
    served = await _recheck([first, *others, later], 3)
    assert served == others
    assert upstream.verified == ["doc://d#src", "doc://e#src", "doc://f#src"]


@pytest.mark.parametrize(
    "reason", ["no_binding", "rate_limited", "deadline", "unavailable", "not_permitted", "excluded"]
)
async def test_a_recheck_without_an_answer_serves_the_hit_and_names_it(
    upstream: Upstream, reason: str
) -> None:
    """Fails when a hit whose recheck got no answer is dropped or served unnamed."""
    hits = [_hit("doc://1"), _hit("doc://2")]
    upstream.answers["doc://1#src"] = FreshUnavailable(reason=reason)  # type: ignore[arg-type]
    served = await _recheck(hits, 2)
    assert served == hits
    notes = permission_recheck.page_notes(2, served, None)
    assert notes.recheck_unavailable == ["doc:doc://1"]


@pytest.mark.parametrize("state", ["gone", "moved"])
async def test_an_item_gone_or_moved_upstream_is_served_and_named(
    upstream: Upstream, state: str
) -> None:
    """No access list is read for an item its source reports gone or moved: fails when
    its hit is taken as admitted and served among the first `n` unnamed, or dropped."""
    hits = [_hit("doc://1"), _hit("doc://2")]
    upstream.answers["doc://1#src"] = _fresh(state)
    served = await _recheck(hits, 2)
    assert served == hits
    assert [h._recheck_admitted for h in hits] == [False, True]
    assert permission_recheck.page_notes(2, served, None).recheck_unavailable == ["doc:doc://1"]


async def test_a_revoked_items_copies_leave_the_hits_they_folded_into(
    upstream: Upstream,
) -> None:
    """With `dedupe`, a copy of a revoked item folded into a kept hit names the item's
    address and title: fails when a kept hit still lists it, whether the item was found
    revoked on the same page or earlier in the request, or when another copy leaves."""
    from server.knowledge.app import hit_copies

    revoked, kept, other = _hit("doc://x"), _hit("doc://y"), _hit("doc://z")
    namespace_wide = hit_copies.alternate(_hit("doc://s", mirror=None), "same_text")
    kept.alternates = [hit_copies.alternate(_hit("doc://x", chunk=1), "same_text"), namespace_wide]
    upstream.answers["doc://x#src"] = _fresh("no_access")
    with request_work.bind(request_work.RequestWork()):
        assert await _recheck([revoked, kept, other], 2) == [kept, other]
        assert kept.alternates == [namespace_wide]
        later = _hit("doc://w")
        later.alternates = [hit_copies.alternate(_hit("doc://x", chunk=2), "same_link")]
        assert await _recheck([later], 1) == [later]
    assert later.alternates == []
    assert upstream.verified == ["doc://x#src", "doc://y#src", "doc://z#src", "doc://w#src"]


@pytest.mark.parametrize(
    ("access", "evidence", "served"),
    [
        (None, None, True),  # the source withheld the list
        (("group", "eng@example.com"), ConnectionError("store detail"), True),
        (("user", "bob@example.com"), None, False),  # the list leaves the caller out
    ],
)
async def test_only_a_list_that_leaves_the_caller_out_revokes_a_hit(
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    access: tuple[str, str] | None,
    evidence: BaseException | None,
    served: bool,
) -> None:
    """The fresh read's access step, behind a recheck: a list the source withheld, or
    group evidence that cannot be read, shows neither that the caller may read the item
    nor that the caller lost it, so the hit is served and named. Fails when such a hit
    is dropped as revoked, or a list that leaves the caller out does not drop it."""
    from server.auth.reader_identity import ReaderIdentity
    from server.knowledge.app import source_access
    from server.knowledge.app.read_item import ItemRead
    from server.knowledge.domain.access_list import AccessList
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
    from server.knowledge.store import source_access as access_store
    from server.live.domain.model import LegFailure

    src = KnowledgeSource(ORG, NS, "drive", "gdrive", "s1", access=MIRRORED_ACCESS)
    admits = AccessList(emails=("alice@example.com",))
    listed = None
    if access is not None:
        kind, who = access
        listed = AccessList(groups=(who,)) if kind == "group" else AccessList(emails=(who,))

    async def resolve_reader(org: str, reader: str) -> ReaderIdentity:
        return ReaderIdentity(reader, frozenset({"alice@example.com"}), frozenset())

    async def group_members(org: str, groups: Any, emails: Any) -> list[dict[str, Any]]:
        assert evidence is not None
        raise evidence

    async def verify(item: Any, reach: Any, *, deadline: float, audit_namespace: str) -> Any:
        upstream.verified.append(item.source_uri)
        copy = FreshItem(
            org=ORG,
            namespace=NS,
            source_name="drive",
            kind="gdrive",
            upstream_id="f1",
            stored_revision="",
            stored_sha256="",
            mirrored=True,
            source_uri=item.source_uri,
            copy_namespace=item.copy_namespace,
            source_id="s1",
        )
        # The first item's list is the case's; the next one's admits the caller.
        current = listed if item.source_uri == "doc://1#src" else admits
        try:
            read = await permission_recheck.fresh._admitted(
                copy, src, ItemRead("present", access=current), reach
            )
        except LegFailure:  # the leg ends unavailable, as the broker answers it
            return FreshUnavailable(reason="unavailable")
        return await permission_recheck.fresh._fresh(copy, src, read)

    monkeypatch.setattr(source_access, "resolve_reader", resolve_reader)
    monkeypatch.setattr(access_store, "group_members", group_members)
    monkeypatch.setattr(permission_recheck.fresh, "verify", verify)
    hits = [_hit("doc://1"), _hit("doc://2")]
    page = await _recheck(hits, 1)
    if served:
        assert page == hits and upstream.verified == ["doc://1#src"]
        assert permission_recheck.page_notes(1, page, None).recheck_unavailable == [hits[0].ref]
    else:
        assert page == hits[1:] and upstream.verified == ["doc://1#src", "doc://2#src"]
        assert permission_recheck.page_notes(1, page, None).recheck_unavailable == []


async def test_a_page_leaves_out_every_item_the_request_found_revoked(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revoked item leaves every later page of the request, wherever it ranks, and the
    rows read for a page skip its address and stop at the `2n` its rounds can ask about:
    fails when a hit of the item past the places a page's rounds reach is served, or when
    a row no round can recheck is read."""
    read: list[list[tuple[str, str]]] = []

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        read.append(list(keys))
        return [_row_at(*key) for key in keys]

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    upstream.answers["doc://d#src"] = _fresh("no_access")
    with request_work.bind(request_work.RequestWork()):
        assert await _recheck([_hit("doc://d")], 1) == []
        later = [_hit("doc://a"), _hit("doc://b"), _hit("doc://c"), _hit("doc://d", chunk=3)]
        served = await _recheck(later, 1)
        page = [_hit("doc://d", chunk=1), _hit("doc://a"), _hit("doc://a", chunk=2)]
        page += [_hit("doc://b"), _hit("doc://c")]
        rows = await permission_recheck.rows_to_recheck(ORG, page, n=1, auth=None)
    assert served == later[:3]
    assert upstream.verified == ["doc://d#src", "doc://a#src"]
    assert read == [[(MIRROR, "doc://a#src"), (MIRROR, "doc://b#src")]]
    assert list(rows) == read[0]


_NAME = "annual recurring revenue"


def _named_hit(uri: str, chunk: int = 0) -> _SearchHit:
    """A hit of `uri` whose passage holds the glossary's name whole."""
    hit = _hit(uri, chunk=chunk)
    hit.content = f"{_NAME} in {uri}"
    return hit


async def _glossary_answer(
    monkeypatch: pytest.MonkeyPatch,
    page: list[_SearchHit],
    found: list[_SearchHit],
    **asked: Any,
) -> tuple[KnowledgeSearchOutput, list[int]]:
    """The answer of a `glossary` search with `recheck_permissions: 3` whose ordinary
    search rechecks `page` and whose glossary pass finds `found`, and the
    `recheck_permissions` each pass ran with."""
    from server.knowledge.app import glossary_search
    from server.memory.app.search.term_leg import NamedDefinitions
    from server.memory.domain.definition_check import SharedDefinition

    async def ordinary(input: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        served = await permission_recheck.recheck_page(
            ORG,
            page,
            _rows(page),
            n=input.recheck_permissions,
            auth=None,
            deadline=time.monotonic() + 5,
        )
        output = KnowledgeSearchOutput(results=served, embedding_model="fake")
        output._query_vec = [0.1]
        output._coverage_notes.add(
            permission_recheck.page_notes(input.recheck_permissions, served, None)
        )
        return output

    passes: list[int] = []
    pass_page = KnowledgeSearchOutput(results=found, embedding_model="fake")

    async def resolve(input: KnowledgeSearchInput) -> Any:
        passes.append(input.recheck_permissions)
        return knowledge_search.SearchRequest(input=input, namespaces=(NS,), skipped=())

    async def run(request: Any, plan: Any) -> Any:
        return SimpleNamespace(output=pass_page, proofs=None, discard=lambda: None)

    async def compared(input: KnowledgeSearchInput) -> list[str]:
        return [NS]

    definition = SharedDefinition(
        "definition/arr",
        {"term": _NAME, "aliases": ["ARR"]},
        (ORG, NS),
        datetime.now(UTC),
        "event-1",
        1,
        "a" * 64,
    )

    async def named(org: str, namespace: str, query: str) -> NamedDefinitions:
        return NamedDefinitions("complete", [definition], {definition.memory_key: [_NAME, "ARR"]})

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(glossary_search, "compared_namespaces", compared)
    monkeypatch.setattr(glossary_search, "named_definitions", named)
    monkeypatch.setattr(glossary_search, "resolve_search", resolve)
    monkeypatch.setattr(glossary_search, "prepare", nothing)
    monkeypatch.setattr(glossary_search, "run_checked_search", run)
    monkeypatch.setattr(glossary_search.source_publication, "retain", lambda proofs: None)
    input = KnowledgeSearchInput(
        org=ORG,
        namespace=NS,
        query="what is our ARR",
        glossary=True,
        top_k=4,
        recheck_permissions=3,
        **asked,
    )
    with request_work.bind(request_work.RequestWork()):
        return await glossary_search.search(input, ordinary), passes


async def test_a_glossary_pass_rechecks_nothing_and_adds_no_revoked_item(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The glossary's pass runs with no recheck of its own and adds no passage of an item
    the ordinary search's recheck found revoked, wherever its page ranks it, and a passage
    it adds among the first rechecked places is named: fails when the pass asks a source,
    serves the revoked item's text, or serves an added hit unrechecked and unnamed."""
    page = [_hit("doc://a"), _hit("doc://d"), _hit("doc://s", mirror=None)]
    upstream.answers["doc://d#src"] = _fresh("no_access")
    found = [_named_hit("doc://d", 5), _named_hit("doc://x")]
    answer, passes = await _glossary_answer(monkeypatch, page, found)
    assert [hit.source_uri for hit in answer.results] == ["doc://a", "doc://s", "doc://x"]
    assert passes == [0]
    assert upstream.verified == ["doc://a#src", "doc://d#src"]
    refs = [hit.ref for hit in answer.results]
    notes = permission_recheck.served_notes(answer._coverage_notes, refs)
    assert (notes.rechecked, notes.recheck_unavailable) == (3, ["doc:doc://x"])


async def test_a_glossary_hit_lists_no_copy_of_a_revoked_item(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `dedupe`, the glossary's pass folds its own copies, so a hit it adds may list
    a copy of an item the ordinary search's recheck dropped, which names that item's
    address and title: fails when the added hit still lists it, `dedupe_collapsed` counts
    it, or another copy leaves."""
    from server.knowledge.app import hit_copies

    upstream.answers["doc://d#src"] = _fresh("no_access")
    added = _named_hit("doc://x")
    namespace_wide = hit_copies.alternate(_hit("doc://s", mirror=None), "same_link")
    added.alternates = [hit_copies.alternate(_named_hit("doc://d"), "same_text"), namespace_wide]
    page = [_hit("doc://a"), _hit("doc://d")]
    answer, _ = await _glossary_answer(monkeypatch, page, [added], dedupe=True)
    assert [hit.source_uri for hit in answer.results] == ["doc://a", "doc://x"]
    assert added.alternates == [namespace_wide]
    assert answer.dedupe_collapsed == {"same_link": 1}
    assert "doc://d" not in answer.model_dump_json()


async def test_a_glossary_passage_of_an_item_the_request_admitted_is_not_named(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A passage the glossary's pass adds among the first rechecked places, of an item the
    ordinary search's recheck admitted, was checked live: fails when it is named in
    `recheck_unavailable` as served as last synced."""
    page = [_hit("doc://a"), _hit("doc://s", mirror=None)]
    other_passage = _named_hit("doc://a", 5)
    other_passage.ref = "doc:doc://a#5"
    answer, _ = await _glossary_answer(monkeypatch, page, [other_passage])
    refs = [hit.ref for hit in answer.results]
    assert refs == ["doc:doc://a", "doc:doc://s", "doc:doc://a#5"]
    assert upstream.verified == ["doc://a#src"]
    notes = permission_recheck.served_notes(answer._coverage_notes, refs)
    assert (notes.rechecked, notes.recheck_unavailable) == (3, [])


async def test_a_target_no_reader_rechecks_is_served_named_and_never_asked(
    upstream: Upstream,
) -> None:
    """A kind with no reader, a copy outside a mirror and a row the page did not read are
    served as last synced and named, and their source is not asked: fails when one is
    verified, which would file its audit row under the collection, or dropped."""
    unread, no_reader, outside = _hit("doc://1"), _hit("doc://2"), _hit("doc://3")
    upstream.item_of_none.add("doc://2#src")
    upstream.not_mirrored.add("doc://3#src")
    rows = _rows([no_reader, outside])
    served = await _recheck([unread, no_reader, outside], 3, rows=rows)
    assert upstream.verified == [] and served == [unread, no_reader, outside]
    notes = permission_recheck.page_notes(3, served, None)
    assert notes.recheck_unavailable == [h.ref for h in served]


class _RecordingMeter:
    """A meter whose every instrument records the measurements made on it, by name."""

    def __init__(self) -> None:
        self.measured: list[str] = []

    def __getattr__(self, kind: str) -> Any:
        if not kind.startswith("create_"):
            raise AttributeError(kind)

        def create(name: str = "", *_: Any, **__: Any) -> Any:
            def measure(*_: Any, **__: Any) -> None:
                self.measured.append(name)

            return SimpleNamespace(add=measure, record=measure, set=measure)

        return create


@pytest.fixture
def meter() -> Iterator[_RecordingMeter]:
    """Every request and domain instrument made on a recording meter; the module globals
    that hold them are restored after."""
    from server.observability import metrics, otel, pg_pipeline

    saved = [(module, dict(vars(module))) for module in (metrics, otel, pg_pipeline)]
    recording = _RecordingMeter()
    try:
        metrics._initialized = False
        otel.init_request_instruments(recording)
        metrics.init_domain_metrics(recording)
        assert metrics._initialized
        recording.measured.clear()  # the series an init seeds at zero
        yield recording
    finally:
        for module, before in saved:
            vars(module).update(before)


async def test_every_recheck_is_filed_under_the_copys_mirror(
    upstream: Upstream, meter: _RecordingMeter
) -> None:
    """Fails when a recheck's audit row would go under the collection the caller named,
    which its reader lists, rather than under the mirror that stores the copy, or when a
    recheck in a request marked private makes a metric call."""
    from server.observability import metrics

    hits = [_hit("doc://1", mirror=MIRROR), _hit("doc://2", mirror=OTHER_MIRROR)]
    with request_work.bind(request_work.RequestWork()), private_work():
        assert request_work.mark_mirrored()
        await _recheck(hits, 2)
    assert upstream.audit_namespaces == [MIRROR, OTHER_MIRROR]
    assert meter.measured == []
    # The control: the meter records a call made outside private work.
    metrics.record_enumeration_shaped()
    assert meter.measured


async def test_the_rechecks_run_at_once_under_one_deadline(upstream: Upstream) -> None:
    """Ten rechecks are all in flight before any answers, each with the same deadline:
    fails when they run one after another."""
    upstream.gate = asyncio.Event()
    hits = [_hit(f"doc://{n}") for n in range(10)]
    task = asyncio.create_task(_recheck(hits, 10))
    for _ in range(100):
        if upstream.in_flight == 10:
            break
        await asyncio.sleep(0.01)
    assert upstream.in_flight == 10
    upstream.gate.set()
    await asyncio.wait_for(task, 5)
    assert upstream.most_in_flight == 10 and len(set(upstream.deadlines)) == 1


async def test_no_more_than_the_ceiling_are_in_flight(upstream: Upstream) -> None:
    """A read that asks about more copies than a page's rechecks can name holds at most
    `RECHECK_CEILING` upstream calls open, and every copy is still answered: fails when
    every target is asked at once."""
    upstream.gate = asyncio.Event()
    rows = [_row(_hit(f"doc://{n}")) for n in range(RECHECK_CEILING + 5)]
    task = asyncio.create_task(
        permission_recheck.recheck(
            ORG, [(NS, row) for row in rows], auth=None, deadline=time.monotonic() + 5
        )
    )
    for _ in range(100):
        if upstream.in_flight == RECHECK_CEILING:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert upstream.in_flight == RECHECK_CEILING
    upstream.gate.set()
    assert await asyncio.wait_for(task, 5) == ["admits"] * len(rows)
    assert upstream.most_in_flight == RECHECK_CEILING


def _ends_in(deadline: float) -> float:
    return deadline - time.monotonic()


def test_the_deadline_is_the_lowest_bound_in_force() -> None:
    """Fails when a recheck may outlast the live timeout or, inside a section, its cut less
    `RECHECK_TAIL_S`."""
    timeout = settings.knowledge_live_search_timeout_s
    assert _ends_in(permission_recheck.deadline()) == pytest.approx(timeout, abs=0.05)
    with cut_deadline.cut_by(lambda: 2.0):
        assert _ends_in(permission_recheck.deadline()) == pytest.approx(
            2.0 - permission_recheck.RECHECK_TAIL_S, abs=0.05
        )
    with cut_deadline.cut_by(lambda: timeout + 10):
        assert _ends_in(permission_recheck.deadline()) == pytest.approx(timeout, abs=0.05)
    with cut_deadline.cut_by(lambda: 0.05):
        assert _ends_in(permission_recheck.deadline()) == pytest.approx(0.0, abs=0.05)


def test_a_reads_earlier_rechecks_shorten_the_live_timeout_alone() -> None:
    """What a read's earlier rechecks waited is taken off the live timeout, and a
    section's cut, which already counts that time, stays as it is. Fails when a read
    that rechecks twice waits up to twice the timeout, or a later recheck in a section
    ends before its cut needs it to."""
    timeout = settings.knowledge_live_search_timeout_s
    after = permission_recheck.deadline(waited=1.0)
    assert _ends_in(after) == pytest.approx(timeout - 1.0, abs=0.05)
    assert _ends_in(permission_recheck.deadline(waited=timeout + 1)) <= 0.0
    with cut_deadline.cut_by(lambda: 1.0):
        assert _ends_in(permission_recheck.deadline(waited=1.0)) == pytest.approx(
            1.0 - permission_recheck.RECHECK_TAIL_S, abs=0.05
        )


def test_a_knowledge_search_rechecks_past_its_spent_budget() -> None:
    """`knowledge.search` runs no section, and its latency budget, which leaves out the
    upstream's wait, can be spent before its recheck starts: fails when the recheck's
    deadline is read from that budget, so that every recheck is cut before it asks."""
    bag = request_work.RequestWork()
    with request_work.bind(bag), genai.cleared_identity():
        genai.set_identity(org=ORG, namespace=NS, operation="knowledge.search")
        bag.began -= budgets.request_time_left_s("knowledge.search") + 0.1
        assert budgets.request_time_left_s("knowledge.search") == 0.0
        assert _ends_in(permission_recheck.deadline()) == pytest.approx(
            settings.knowledge_live_search_timeout_s, abs=0.05
        )


async def test_an_audience_rechecks_nothing_and_keeps_nothing(upstream: Upstream) -> None:
    """Under a bound audience every rechecked hit is served and named, no source is asked
    and the request keeps no outcome: fails when a one-reader recheck stands in for the
    audience's admission."""
    upstream.audience = "subject:alice@example.com,subject:bob@example.com"
    hits = [_hit("doc://1"), _hit("doc://2")]
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        served = await _recheck(hits, 2)
    assert upstream.verified == [] and bag.rechecks == {} and served == hits
    assert permission_recheck.page_notes(2, served, None).recheck_unavailable == [
        h.ref for h in hits
    ]


async def test_a_recheck_too_late_to_reach_its_source_asks_nothing_and_keeps_nothing(
    upstream: Upstream,
) -> None:
    """A section cut too soon for a leg to reach its upstream serves every hit not yet
    rechecked as last synced and named, asks no source and keeps no outcome, while an
    outcome the request already holds still drops its hit: fails when such a recheck
    files a failed leg under the mirror, which the alert counts against the source, or
    keeps an outcome the render that finishes the section could still ask for."""
    denied = _hit("doc://1")
    upstream.answers["doc://1#src"] = _fresh("no_access")
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        assert await _recheck([denied], 1) == []
        late = [_hit("doc://1"), _hit("doc://2"), _hit("doc://3")]
        with cut_deadline.cut_by(lambda: 0.05):
            served = await permission_recheck.recheck_page(
                ORG, late, _rows(late), n=3, auth=None, deadline=permission_recheck.deadline()
            )
    assert upstream.verified == ["doc://1#src"] and len(bag.rechecks) == 1
    assert [h.source_uri for h in served] == ["doc://2", "doc://3"]
    assert permission_recheck.page_notes(3, served, None).recheck_unavailable == [
        h.ref for h in served
    ]


async def test_a_deferred_recheck_asks_nothing_and_is_due_only_for_a_copy_it_would_ask(
    upstream: Upstream,
) -> None:
    """Inside `deferring` a recheck asks no source and keeps no outcome, while an outcome
    the request holds still answers; its record is due only for a copy it would ask about,
    not for a kind with no reader or a copy outside a mirror; and the block ends on an
    exception, so the next recheck asks. Fails when a deferred recheck files a leg or keeps
    `unavailable`, which a later read of the request would take, or is due for a copy no
    source is asked about, which reads a served page twice."""
    kept, no_reader, outside, unasked = (_row(_hit(f"doc://{n}")) for n in "1234")
    upstream.answers[kept["source_uri"]] = _fresh("no_access")
    upstream.item_of_none.add(no_reader["source_uri"])
    upstream.not_mirrored.add(outside["source_uri"])
    by = time.monotonic() + 5
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        assert await permission_recheck.recheck(ORG, [(NS, kept)], auth=None, deadline=by) == [
            "denies"
        ]
        targets = [(NS, kept), (NS, no_reader), (NS, outside)]
        with permission_recheck.deferring() as nothing_due:
            got = await permission_recheck.recheck(ORG, targets, auth=None, deadline=by)
        assert got == ["denies", "unavailable", "unavailable"] and not nothing_due.due
        with pytest.raises(LookupError), permission_recheck.deferring() as due:
            got = await permission_recheck.recheck(ORG, [(NS, unasked)], auth=None, deadline=by)
            assert got == ["unavailable"]
            raise LookupError
        assert due.due
        got = await permission_recheck.recheck(ORG, [(NS, unasked)], auth=None, deadline=by)
    assert got == ["admits"]
    assert upstream.verified == [kept["source_uri"], unasked["source_uri"]]
    assert sorted(key[-1] for key in bag.rechecks) == [kept["source_uri"], unasked["source_uri"]]


async def test_a_request_asks_each_item_once_per_reader(upstream: Upstream) -> None:
    """Two hits of one document make one recheck, a later render of the same request
    reuses the outcomes, another reader in the same bag is asked again and served its
    own, as are a bot on its own token and a caller who is neither a person nor a bot,
    though neither names a reader, and no address reaches the bag's repr or ledger
    columns: fails on a second upstream call or one reader's outcome served to
    another."""
    first, sibling = _hit("doc://1"), _hit("doc://1")
    denied = _hit("doc://2")
    upstream.answers["doc://2#src"] = _fresh("no_access")
    bag = request_work.RequestWork()
    with request_work.bind(bag), private_work():
        served = await _recheck([first, sibling, denied], 3)
        assert [h.source_uri for h in served] == ["doc://1", "doc://1"]
        again = await _recheck([_hit("doc://1"), _hit("doc://2")], 2)
        assert [h.source_uri for h in again] == ["doc://1"]
        assert upstream.verified == ["doc://1#src", "doc://2#src"]
        upstream.reader = "subject:bob@example.com"
        upstream.answers["doc://1#src"] = _fresh("no_access")
        upstream.answers["doc://2#src"] = _fresh()
        theirs = await _recheck([_hit("doc://1"), _hit("doc://2")], 2)
        upstream.reader, upstream.bot = "", "support-bot"
        bots = await _recheck([_hit("doc://1"), _hit("doc://2")], 2)
        upstream.bot = ""
        upstream.answers["doc://1#src"] = _fresh()
        upstream.answers["doc://2#src"] = _fresh("no_access")
        nobodys = await _recheck([_hit("doc://1"), _hit("doc://2")], 2)
    assert [h.source_uri for h in theirs] == [h.source_uri for h in bots] == ["doc://2"]
    assert [h.source_uri for h in nobodys] == ["doc://1"]
    assert upstream.verified == ["doc://1#src", "doc://2#src"] * 4
    assert len(bag.rechecks) == 8
    assert "doc://" not in repr(bag)
    assert "doc://" not in str(event_args.request_work_columns(bag))


async def test_a_render_rechecks_only_when_asked_and_after_its_proofs(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`dressed_hits` rechecks the hits only when its caller passes `recheck` (a parked
    page passes none, whatever the stored input asked), reads the rows of the per-item
    hits for a page served without hit fields, each document's once, and asks no source
    when the publication proof read after the rows fails."""
    hits = [
        _hit("doc://1"),
        _hit("doc://2", mirror=None),
        _hit("doc://3"),
        _hit("doc://1", chunk=4),
    ]
    read: list[list[tuple[str, str]]] = []

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        read.append(list(keys))
        return [_rows(hits)[key] for key in keys]

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    asked = KnowledgeSearchInput(org=ORG, namespace=NS, query="q", recheck_permissions=3)

    async def dressed(page: list[_SearchHit], **kw: Any) -> list[_SearchHit]:
        return await knowledge_search.dressed_hits(
            asked,
            page,
            documents=False,
            lmap=None,
            read_lifecycles=False,
            keep_order=True,
            **kw,
        )

    assert await dressed(list(hits), proofs=None) == hits
    assert upstream.verified == [] and read == []
    upstream.answers["doc://3#src"] = _fresh("no_access")
    served = await dressed(list(hits), proofs=None, recheck=3)
    assert [h.source_uri for h in served] == ["doc://1", "doc://2", "doc://1"]
    assert read == [[(MIRROR, "doc://1#src"), (MIRROR, "doc://3#src")]]
    upstream.verified.clear()
    failing = SimpleNamespace(check=lambda: _raise(LostCorpus()))
    with pytest.raises(LostCorpus):
        await dressed(list(hits), proofs=failing, recheck=3)
    assert upstream.verified == []


async def test_the_hits_rechecked_are_the_first_a_relevance_page_serves_after_its_marks(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hit an open mark ranks lower moves below its fresh peers (`hit_marks.apply`)
    before the recheck picks the first `n` per-item hits: fails when the recheck runs on
    the order ranked before the marks, so that the lowered hit is rechecked and the hit
    served in its place is not, or when a lowered hit of a revoked item is noted."""
    from server.knowledge.app import hit_evidence, hit_marks

    first, lowered, fresh_peer = _hit("doc://a"), _hit("doc://b"), _hit("doc://c")
    noted: list[list[str]] = []

    async def documented(input: Any, top: list[_SearchHit]) -> dict[Any, PageDocument]:
        return _rows(top)

    async def page(org: str, top: list[_SearchHit], *, op: str) -> Any:
        return SimpleNamespace(marks={})

    async def no_rules(org: str, top: list[_SearchHit], *, op: str) -> None:
        return None

    def apply(
        top: list[_SearchHit], *_: Any, order: str, rules: Any, fenced: bool
    ) -> list[_SearchHit]:
        assert order == "relevance"
        return [hit for hit in top if hit is not lowered] + [lowered]

    monkeypatch.setattr(knowledge_search, "_documented", documented)
    monkeypatch.setattr(hit_marks, "read", page)
    monkeypatch.setattr(hit_marks, "reader_rules", no_rules)
    monkeypatch.setattr(hit_marks, "apply", apply)
    monkeypatch.setattr(hit_marks, "note_lowered", lambda hits: noted.append([h.ref for h in hits]))
    for name in ("place_snippets", "fill", "snip"):
        monkeypatch.setattr(hit_evidence, name, lambda *_, **__: None)
    asked = KnowledgeSearchInput(org=ORG, namespace=NS, query="q", recheck_permissions=2)
    upstream.answers["doc://a#src"] = _fresh("no_access")
    served = await knowledge_search.dressed_hits(
        asked,
        [first, lowered, fresh_peer],
        documents=True,
        lmap=None,
        read_lifecycles=False,
        proofs=None,
        keep_order=False,
        recheck=2,
    )
    assert upstream.verified == ["doc://a#src", "doc://c#src", "doc://b#src"]
    assert served == [fresh_peer, lowered]
    assert noted == [[fresh_peer.ref, lowered.ref]]
    assert permission_recheck.page_notes(2, served, None).recheck_unavailable == []


async def test_a_render_rechecks_the_page_it_serves_and_notes_it(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The renderer rechecks the page with its input's `recheck_permissions` and adds the
    page's notes to the output: fails when a revoked hit reaches `results`, or the notes
    miss `rechecked` or the ref of the hit served unrechecked."""
    from server.knowledge.app.search import ChunkHit

    def chunk(uri: str, distance: float) -> ChunkHit:
        return ChunkHit(
            namespace=NS,
            source_uri=uri,
            chunk_idx=0,
            content=f"text of {uri}",
            tags=[],
            distance=distance,
            stored_at=(MIRROR, f"{uri}#src"),
        )

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row_at(*key) for key in keys]

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    upstream.answers["doc://2#src"] = _fresh("no_access")
    upstream.answers["doc://3#src"] = FreshUnavailable(reason="rate_limited")
    renderer = knowledge_search._SearchRenderer(
        input=KnowledgeSearchInput(
            org=ORG, namespace=NS, query="q", recheck_permissions=3, lifecycle="include"
        ),
        embedder=SimpleNamespace(model_name="m"),  # type: ignore[arg-type]
        query_vec=[],
        endpoint="",
        pool=0,
        skipped=[],
        marked=False,
        document_fields=False,
        gaps=False,
        fusion=DEFAULT_FUSION,
    )
    rows = [chunk("doc://1", 0.1), chunk("doc://2", 0.2), chunk("doc://3", 0.3)]
    output = await renderer.render([(NS, rows)], 0)
    assert upstream.verified == ["doc://1#src", "doc://2#src", "doc://3#src"]
    assert [hit.source_uri for hit in output.results] == ["doc://1", "doc://3"]
    notes = output._coverage_notes
    assert (notes.rechecked, notes.recheck_unavailable) == (3, [output.results[1].ref])


def _renderer(asked: KnowledgeSearchInput) -> knowledge_search._SearchRenderer:
    return knowledge_search._SearchRenderer(
        input=asked,
        embedder=SimpleNamespace(model_name="m"),  # type: ignore[arg-type]
        query_vec=[],
        endpoint="",
        pool=0,
        skipped=[],
        marked=False,
        document_fields=False,
        gaps=False,
        fusion=DEFAULT_FUSION,
    )


def _copy_chunk(uri: str, *, idx: int = 0, distance: float = 0.0, **kw: Any) -> Any:
    from server.knowledge.app.search import ChunkHit

    fields = {"content": f"text of {uri}", "stored_at": (MIRROR, f"{uri}#src"), **kw}
    return ChunkHit(
        namespace=NS, source_uri=uri, chunk_idx=idx, tags=[], distance=distance, **fields
    )


async def test_a_dedupe_render_counts_no_copy_the_recheck_took_off(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revoked item's passage folded into a kept hit (`dedupe`): fails when the answer
    lists the item's copy in `alternates` or counts its fold in `dedupe_collapsed`, which
    a render without the recheck does."""

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row_at(*key) for key in keys]

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    upstream.answers["doc://x#src"] = _fresh("no_access")
    rows = [
        _copy_chunk("doc://x", distance=0.05),
        _copy_chunk("doc://y", distance=0.1, content="the shared passage"),
        _copy_chunk("doc://x", idx=1, distance=0.2, content="the shared passage"),
        _copy_chunk("doc://z", distance=0.3),
    ]

    def asked(n: int) -> KnowledgeSearchInput:
        return KnowledgeSearchInput(
            org=ORG,
            namespace=NS,
            query="q",
            dedupe=True,
            recheck_permissions=n,
            lifecycle="include",
        )

    unrechecked = await _renderer(asked(0)).render([(NS, list(rows))], 0)
    assert [h.source_uri for h in unrechecked.results] == ["doc://x", "doc://y", "doc://z"]
    assert unrechecked.dedupe_collapsed == {"same_text": 1}
    output = await _renderer(asked(2)).render([(NS, list(rows))], 0)
    assert [h.source_uri for h in output.results] == ["doc://y", "doc://z"]
    assert output.results[0].alternates == [] and output.dedupe_collapsed == {}
    assert "doc://x" not in output.model_dump_json()


async def test_a_date_ordered_page_names_no_revoked_hit_in_its_cursor(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`next_cursor` is a plain position: fails when the cursor of a page ordered by date
    decodes to the namespace or address of a hit the recheck left out, when a page that
    keeps a hit does not continue from the last hit it serves, or when a page left with
    no hit ends the paging."""
    from server.knowledge.domain import search_cursor
    from server.knowledge.domain.search_cursor import PageEdge

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row_at(*key) for key in keys]

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    asked = KnowledgeSearchInput(
        org=ORG,
        namespace=NS,
        query="q",
        order="recent",
        top_k=2,
        recheck_permissions=2,
        lifecycle="include",
    )
    digest = knowledge_search._cursor_digest(asked)

    def day(hour: int) -> datetime:
        return datetime(2026, 3, 1, hour)

    rows = [
        _copy_chunk("doc://new", dated_at=day(11)),
        _copy_chunk("doc://old", dated_at=day(10)),
        _copy_chunk("doc://older", dated_at=day(9)),
    ]

    async def page() -> KnowledgeSearchOutput:
        return await _renderer(asked).render([(NS, list(rows))], 0, edge=PageEdge(more=True))

    upstream.answers["doc://old#src"] = _fresh("no_access")
    output = await page()
    assert [h.source_uri for h in output.results] == ["doc://new"]
    assert output.next_cursor is not None
    assert search_cursor.decode(output.next_cursor, digest)[1:3] == (NS, "doc://new")
    upstream.answers["doc://new#src"] = _fresh("no_access")
    output = await page()
    assert output.results == [] and output.next_cursor is not None
    boundary = (day(10).replace(second=1), "", "", 0)
    assert search_cursor.decode(output.next_cursor, digest) == boundary
    assert "doc://" not in output.model_dump_json()


async def test_a_date_ordered_page_continues_past_its_folded_copies_and_no_revoked_one(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page ordered by date folds its copies after the cut (`dedupe`), so its last row
    can be a copy listed in a kept hit's `alternates`. Fails when the cursor names a
    revoked item's copy the recheck took off a kept hit, or, once the recheck left a hit
    out, does not continue past a copy a kept hit still lists, which the next page would
    serve again as its own hit."""
    from server.knowledge.domain import search_cursor
    from server.knowledge.domain.search_cursor import PageEdge

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row_at(*key) for key in keys]

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    asked = KnowledgeSearchInput(
        org=ORG,
        namespace=NS,
        query="q",
        order="recent",
        top_k=3,
        dedupe=True,
        recheck_permissions=3,
        lifecycle="include",
    )
    digest = knowledge_search._cursor_digest(asked)

    def day(hour: int) -> datetime:
        return datetime(2026, 3, 1, hour)

    async def page(*rows: Any) -> KnowledgeSearchOutput:
        edge = PageEdge(more=True)
        return await _renderer(asked).render([(NS, list(rows))], 0, edge=edge)

    def cursor_at(output: KnowledgeSearchOutput) -> tuple[str, str]:
        assert output.next_cursor is not None
        at = search_cursor.decode(output.next_cursor, digest)
        return at[1], at[2]

    shared = "the shared passage"
    with request_work.bind(request_work.RequestWork()):
        # Found revoked earlier in the request: its copy folded into `new` is taken off.
        outcomes = request_work.recheck_outcomes()
        assert outcomes is not None
        outcomes[(upstream.reader, "", MIRROR, "doc://x#src")] = "denies"
        output = await page(
            _copy_chunk("doc://new", dated_at=day(11), content=shared),
            _copy_chunk("doc://mid", dated_at=day(10)),
            _copy_chunk("doc://x", dated_at=day(9), content=shared),
        )
    assert [h.source_uri for h in output.results] == ["doc://new", "doc://mid"]
    assert output.results[0].alternates == [] and cursor_at(output) == (NS, "doc://mid")
    assert "doc://x" not in output.model_dump_json()
    upstream.answers["doc://new#src"] = _fresh("no_access")
    output = await page(
        _copy_chunk("doc://new", dated_at=day(11)),
        _copy_chunk("doc://mid", dated_at=day(10), content=shared),
        _copy_chunk("doc://y", dated_at=day(9), content=shared),
    )
    assert [h.source_uri for h in output.results] == ["doc://mid"]
    assert [alt.source_uri for alt in output.results[0].alternates] == ["doc://y"]
    assert cursor_at(output) == (NS, "doc://y")


@pytest.mark.parametrize("narrow", [False, True], ids=["whole", "narrow_spans"])
async def test_a_date_ordered_page_serves_the_readable_copies_of_a_hit_it_left_out(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch, narrow: bool
) -> None:
    """A page ordered by date folds its copies within its own rows (`dedupe`), so a hit
    the recheck leaves out can hold rows the caller still reads: a namespace-wide copy and
    a copy of another item. They are served in its stead, folded among themselves, the
    newer in its own place, narrowed as the page is, rechecked by none and named when they
    take a rechecked place unless a recheck of the request admitted their item. Fails when
    they leave with the revoked hit: the cursor continues from the page's last row, after
    them, so no page would list them again; or when `narrow_spans` leaves them without a
    span."""
    from server.knowledge.domain import search_cursor
    from server.knowledge.domain.search_cursor import PageEdge

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row_at(*key) for key in keys]

    async def narrow_spans(
        embedder: Any, query_vec: Any, top: list[_SearchHit], *, proofs: Any = None
    ) -> None:
        for hit in top:
            hit.span = hit.content

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    monkeypatch.setattr(knowledge_search, "_narrow_spans", narrow_spans)
    asked = KnowledgeSearchInput(
        org=ORG,
        namespace=NS,
        query="q",
        order="recent",
        top_k=5,
        dedupe=True,
        recheck_permissions=2,
        lifecycle="include",
        narrow_spans=narrow,
    )
    upstream.answers["doc://a#src"] = _fresh("no_access")
    shared = "the shared passage"

    def at(hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 3, 1, hour, minute)

    async def page(*copies: Any) -> KnowledgeSearchOutput:
        rows = [
            _copy_chunk("doc://k1", dated_at=at(13)),
            _copy_chunk("doc://a", dated_at=at(12), content=shared),
            *copies,
            _copy_chunk("doc://k2", dated_at=at(10)),
        ]
        output = await _renderer(asked).render([(NS, rows)], 0, edge=PageEdge(more=True))
        assert upstream.verified[-3:] == ["doc://k1#src", "doc://a#src", "doc://k2#src"]
        assert output.next_cursor is not None
        position = search_cursor.decode(output.next_cursor, knowledge_search._cursor_digest(asked))
        assert position[1:3] == (NS, "doc://k2")
        assert "doc://a" not in output.model_dump_json()
        assert [bool(hit.span) for hit in output.results] == [narrow] * len(output.results)
        return output

    other_item = _copy_chunk("doc://e", dated_at=at(10, 30), content=shared)
    output = await page(
        _copy_chunk("doc://c", dated_at=at(11), content=shared, stored_at=None), other_item
    )
    assert [h.source_uri for h in output.results] == ["doc://k1", "doc://c", "doc://k2"]
    assert [alt.source_uri for alt in output.results[1].alternates] == ["doc://e"]
    assert output.dedupe_collapsed == {"same_text": 1}
    assert output._coverage_notes.recheck_unavailable == []
    output = await page(other_item)
    assert [h.source_uri for h in output.results] == ["doc://k1", "doc://e", "doc://k2"]
    assert output.results[1].alternates == [] and output.dedupe_collapsed == {}
    assert output._coverage_notes.recheck_unavailable == [output.results[1].ref]
    with request_work.bind(request_work.RequestWork()):
        # An earlier render of the request admitted the copy's item.
        outcomes = request_work.recheck_outcomes()
        assert outcomes is not None
        outcomes[(upstream.reader, "", MIRROR, "doc://e#src")] = "admits"
        output = await page(other_item)
    assert [h.source_uri for h in output.results] == ["doc://k1", "doc://e", "doc://k2"]
    assert output._coverage_notes.recheck_unavailable == []


async def test_a_copy_served_again_that_folds_a_kept_hit_moves_the_cursor_past_both(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cursor reads the hits a page left out from its recheck alone. A page's cut
    holds one hit per document (`_newest_first`); widened here to hold two passages of
    one, a copy served again in a revoked hit's stead folds the kept passage of its
    document under `collapse_documents`, which is still served. Fails when the cursor
    reads that passage as left out and stops before the page's last served row, so the
    next page serves both passages again."""
    import heapq

    from server.knowledge.domain import search_cursor
    from server.knowledge.domain.search_cursor import PageEdge
    from server.knowledge.domain.search_order import copy_position

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row_at(*key) for key in keys]

    def every_passage(pages: list[list[_SearchHit]]) -> list[_SearchHit]:
        return list(heapq.merge(*pages, key=knowledge_search._position, reverse=True))

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    monkeypatch.setattr(knowledge_search, "_newest_first", every_passage)
    asked = KnowledgeSearchInput(
        org=ORG,
        namespace=NS,
        query="q",
        order="recent",
        top_k=4,
        dedupe=True,
        collapse_documents=True,
        recheck_permissions=2,
        lifecycle="include",
    )
    upstream.answers["doc://g#src"] = _fresh("no_access")
    shared = "the shared passage"

    def at(hour: int) -> datetime:
        return datetime(2026, 3, 1, hour)

    rows = [
        _copy_chunk("doc://g", dated_at=at(13), content=shared),
        _copy_chunk("doc://k", dated_at=at(12)),
        _copy_chunk("doc://d", dated_at=at(11), content=shared),
        _copy_chunk("doc://d", idx=1, dated_at=at(10)),
    ]
    output = await _renderer(asked).render([(NS, rows)], 0, edge=PageEdge(more=True))
    assert upstream.verified == ["doc://g#src", "doc://k#src", "doc://d#src"]
    assert [(h.source_uri, h.chunk_idx) for h in output.results] == [("doc://k", 0), ("doc://d", 0)]
    assert output.results[1].siblings_folded == 1
    assert output.next_cursor is not None
    position = search_cursor.decode(output.next_cursor, knowledge_search._cursor_digest(asked))
    assert position == copy_position(at(10), NS, "doc://d")


def test_a_hit_of_an_item_the_request_admitted_is_named_only_under_an_audience(
    upstream: Upstream,
) -> None:
    """A hit no round of its page reached holds a rechecked place: fails when it is named
    though a recheck of the request admitted its item, or when that admit, which checked
    the caller alone, keeps it unnamed under a bound audience."""
    hit = _hit("doc://1")
    with request_work.bind(request_work.RequestWork()):
        outcomes = request_work.recheck_outcomes()
        assert outcomes is not None
        assert permission_recheck.page_notes(1, [hit], None).recheck_unavailable == [hit.ref]
        outcomes[(upstream.reader, "", MIRROR, "doc://1#src")] = "admits"
        assert permission_recheck.page_notes(1, [hit], None).recheck_unavailable == []
        upstream.audience = "role:writer"
        assert permission_recheck.page_notes(1, [hit], None).recheck_unavailable == [hit.ref]


async def test_a_widened_render_asks_no_item_twice_and_drops_the_revoked_item(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of mirrored items whose first page serves another bot's rule widens past it
    (`served_hits`) in private work, and the widened render rechecks the served `n` its
    request carries through `RepoSearchRequest.wider`, from the request's outcomes: fails
    when an item is asked of its source twice in the request, the widened page serves a
    hit of the revoked item, the hit that takes its place among the first `n` is served
    unrechecked, or coverage names other than the unanswered served hit."""
    from server.auth import fanout as auth_fanout
    from server.knowledge.app import coverage_sources, repo_docs
    from server.knowledge.app.knowledge_search import CheckedSearch, SearchRequest
    from server.knowledge.app.search import ChunkHit
    from server.knowledge.app.source_access import ReadPlan
    from tests.unit._search_plan import search_plan

    def chunk(uri: str, idx: int, distance: float, *tags: str) -> ChunkHit:
        return ChunkHit(
            namespace=NS,
            source_uri=uri,
            chunk_idx=idx,
            content=f"section {idx} of {uri}",
            tags=list(tags),
            distance=distance,
            stored_at=None if tags else (MIRROR, f"{uri}#src"),
        )

    def ranking() -> list[ChunkHit]:
        """Another bot's rule, namespace-wide, then d, e, f, a second section of d and g."""
        rule = chunk("doc://rule", 0, 0.05, "source-kind:assistant_turn", "agent:another-bot")
        return [
            rule,
            chunk("doc://d", 0, 0.1),
            chunk("doc://e", 0, 0.12),
            chunk("doc://f", 0, 0.14),
            chunk("doc://d", 4, 0.16),
            chunk("doc://g", 0, 0.18),
        ]

    rendered: list[tuple[int, int]] = []

    async def run_repo_search(request: Any, read: Any) -> Any:
        asked = request.base.input
        rendered.append((asked.top_k, asked.recheck_permissions))
        renderer = knowledge_search._SearchRenderer(
            input=asked,
            embedder=SimpleNamespace(model_name="m"),  # type: ignore[arg-type]
            query_vec=[],
            endpoint="",
            pool=0,
            skipped=[],
            marked=True,
            document_fields=False,
            gaps=False,
            fusion=DEFAULT_FUSION,
        )
        output = await renderer.render([(NS, ranking()[: asked.top_k])], 0)
        return repo_docs.RepoSearch(request, CheckedSearch(output, None, renderer, [], 0), None)

    async def prepare(input: KnowledgeSearchInput, repo_namespace: str, scope: Any) -> Any:
        searched = SearchRequest(input, (NS,), (), document_fields=False)
        deadline = asyncio.get_running_loop().time() + 100
        return repo_docs.RepoSearchRequest(searched, None, "", deadline), ReadPlan(ORG, marked=True)

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row_at(*key) for key in keys]

    async def no_sources(*_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def namespaces(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        return [namespace], []

    monkeypatch.setattr(permission_recheck.hit_documents, "page_rows", page_rows)
    monkeypatch.setattr(repo_docs, "run_repo_search", run_repo_search)
    monkeypatch.setattr(coverage_sources, "coverage_sources", no_sources)
    monkeypatch.setattr(auth_fanout, "namespaces_to_search", namespaces)
    monkeypatch.setattr(plan, "_prepare_knowledge", prepare)
    upstream.answers["doc://d#src"] = _fresh("no_access")
    upstream.answers["doc://e#src"] = FreshUnavailable(reason="rate_limited")
    asked = await search_plan(
        org=ORG,
        namespace=NS,
        query="deploy day",
        agent="support-bot",
        namespace_scope="this",
        sections=["knowledge"],
        lifecycle="include",
        top_k=3,
        recheck_permissions=3,
    )
    with request_work.bind(request_work.RequestWork()):
        payload, cov = await fanout.search_sections(asked, NO_DEADLINE)
    served = payload["knowledge"]["results"]
    assert [hit["source_uri"] for hit in served] == ["doc://e", "doc://f", "doc://g"]
    assert rendered == [(3, 3), (12, 3)]
    assert upstream.verified == ["doc://d#src", "doc://e#src", "doc://f#src", "doc://g#src"]
    assert (cov.rechecked, cov.recheck_unavailable) == (3, [served[0]["ref"]])


async def _raise(error: BaseException) -> None:
    raise error


async def test_a_parked_page_is_served_without_a_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a page parked by a reply budget rechecks its hits: they were ranked below
    the top, or rechecked before the cut parked them."""
    from server.knowledge.app import parked_reads
    from server.knowledge.app.search import ChunkHit

    passed: list[dict[str, Any]] = []

    async def readable(org: str, namespace: str, namespaces: list[str]) -> set[str]:
        return set(namespaces)

    async def own(input: Any, model: str, refs: Any) -> dict[int, ChunkHit]:
        return {
            i: ChunkHit(
                namespace=NS,
                source_uri=ref["uri"],
                chunk_idx=0,
                doc_version=1,
                content="text",
                context="",
                tags=[],
                distance=0.0,
            )
            for i, ref in refs
        }

    async def dressed(input: Any, hits: list[Any], **kw: Any) -> list[Any]:
        passed.append(kw)
        return hits

    monkeypatch.setattr(parked_reads, "readable_subset", readable)
    monkeypatch.setattr(parked_reads, "_own_chunks", own)
    monkeypatch.setattr(parked_reads, "dressed_hits", dressed)
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    asked = KnowledgeSearchInput(org=ORG, namespace=NS, query="q", recheck_permissions=3)
    await parked_reads.serve_parked_chunks(asked, [(1, {"ns": NS, "uri": "doc://a"})])
    assert passed and all(kw.get("recheck", 0) == 0 for kw in passed)


def test_the_clamp_serves_the_setting_and_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_search_recheck_max_items", 10)
    assert permission_recheck.clamp(3) == (3, None)
    assert permission_recheck.clamp(10) == (10, None)
    served, applied = permission_recheck.clamp(40)
    assert served == 10 and applied is not None
    assert applied.model_dump(exclude_none=True) == {
        "field": "recheck_permissions",
        "requested": 40,
        "served": 10,
        "setting": "knowledge_search_recheck_max_items",
    }
    monkeypatch.setattr(settings, "knowledge_search_recheck_max_items", 0)
    served, applied = permission_recheck.clamp(5)
    assert served == 0 and applied is not None and applied.served == 0


async def test_knowledge_search_serves_the_clamped_value_and_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The renderer is built from the input the clamp wrote back, and the answer names
    the clamp in `applied` and nowhere in coverage: fails when the search rechecks what
    was asked past the setting, or the caller is not told."""
    monkeypatch.setattr(settings, "knowledge_search_recheck_max_items", 10)
    searched: list[KnowledgeSearchInput] = []

    async def ordinary(input: KnowledgeSearchInput, **kw: Any) -> KnowledgeSearchOutput:
        searched.append(input)
        return KnowledgeSearchOutput(results=[], embedding_model="m")

    monkeypatch.setattr(knowledge_search, "_ordinary_search", ordinary)
    out = await knowledge_search.handle_knowledge_search(
        KnowledgeSearchInput(org=ORG, namespace=NS, query="q", recheck_permissions=40)
    )
    assert [i.recheck_permissions for i in searched] == [10]
    assert [(a.field, a.requested, a.served) for a in out.applied] == [
        ("recheck_permissions", 40, 10)
    ]
    assert "recheck" not in (out.coverage.summary if out.coverage else "")


async def test_a_search_whose_knowledge_section_does_not_render_names_no_clamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `search.query` names the clamp in `applied` while its knowledge section,
    the one section that rechecks, is not asked for or is skipped under `reviewed_only`,
    or when the section that renders is not handed the served value."""
    from server.auth import fanout as auth_fanout
    from tests.unit._search_plan import search_plan

    prepared: list[int] = []

    async def prepare(input: KnowledgeSearchInput, repo_namespace: str, scope: Any) -> None:
        prepared.append(input.recheck_permissions)

    async def namespaces(org: str, namespace: str, scope: str) -> tuple[list[str], list[str]]:
        return [namespace], []

    monkeypatch.setattr(settings, "knowledge_search_recheck_max_items", 10)
    monkeypatch.setattr(auth_fanout, "namespaces_to_search", namespaces)
    monkeypatch.setattr(plan, "_prepare_knowledge", prepare)
    asked: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "query": "deploy day",
        "namespace_scope": "this",
        "recheck_permissions": 40,
    }
    memory_only = await search_plan(**asked, sections=["memory"])
    reviewed = await search_plan(**asked, sections=["memory", "knowledge"], reviewed_only=True)
    assert memory_only.recheck_applied is None and reviewed.recheck_applied is None
    rendered = await search_plan(**asked, sections=["knowledge"])
    assert rendered.recheck_applied is not None and rendered.recheck_applied.served == 10
    assert prepared == [10]


def test_a_recheck_with_a_past_time_is_refused() -> None:
    """Fails when a search at a record time accepts a recheck, which asks the source now."""
    past = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(PastTimeUnsupportedError, match="recheck_permissions"):
        knowledge_past.check_search(
            KnowledgeSearchInput(
                org=ORG, namespace=NS, query="q", known_as_of=past, recheck_permissions=1
            )
        )
    asked = SearchInput(org=ORG, namespace=NS, query="q", known_as_of=past, recheck_permissions=1)
    with pytest.raises(PastTimeUnsupportedError, match="recheck_permissions"):
        plan.instants_asked(asked, "relevance")
    plain = SearchInput(org=ORG, namespace=NS, query="q", known_as_of=past)
    assert plan.instants_asked(plain, "relevance") is not None


def test_the_field_is_an_applied_field_bounded_by_the_settings_ceiling() -> None:
    assert APPLIED_FIELDS["knowledge.search"]["recheck_permissions"] == ""
    assert APPLIED_FIELDS["search.query"]["recheck_permissions"] == ""
    setting = KnowledgeSettings.model_fields["knowledge_search_recheck_max_items"]
    ceiling = next(m.le for m in setting.metadata if isinstance(m, Le))
    for model in (KnowledgeSearchInput, SearchInput):
        schema = model.model_json_schema()["properties"]["recheck_permissions"]
        assert (schema["maximum"], schema["default"]) == (ceiling, 0)


def test_the_notes_name_only_served_hits_and_keep_every_producers() -> None:
    """Fails when a ref the answer no longer serves stays in `recheck_unavailable`, or
    the recheck's notes replace another producer's."""
    other = CoverageNotes(sources=[("connect_to_read", SourceNote(name="Team wiki", namespace=NS))])
    other.add(CoverageNotes(rechecked=3, recheck_unavailable=["doc:a", "doc:b"]))
    served = permission_recheck.served_notes(other, ["doc:b", "doc:c"])
    assert (served.rechecked, served.recheck_unavailable) == (3, ["doc:b"])
    assert served.sources == other.sources
    assert other.recheck_unavailable == ["doc:a", "doc:b"]
    quiet = CoverageNotes()
    assert permission_recheck.served_notes(quiet, ["doc:a"]) is quiet


def test_a_hit_a_later_step_moves_into_the_rechecked_places_is_named() -> None:
    """A step of the answer that leaves hits out after the render (the similarity floor, a
    leading home fact) moves later hits up: fails when a per-item hit that takes one of
    the first `rechecked` places without a recheck admitting its item is served unnamed,
    or when an admitted hit, a namespace-wide copy or a hit past those places is named."""
    hits = [_hit(f"doc://{n}") for n in range(1, 5)]
    shared = _hit("doc://shared", mirror=None)
    hits[0]._recheck_admitted = hits[1]._recheck_admitted = True
    page = [hits[0], hits[1], shared, hits[2], hits[3]]
    notes = permission_recheck.page_notes(2, page, None)
    assert notes.recheck_unavailable == []
    refs = [h.ref for h in page]
    # The floor leaves out the first hit: the third per-item hit, never asked, moves up.
    moved = permission_recheck.served_notes(notes, [refs[1], refs[2], refs[3], refs[4]])
    assert moved.recheck_unavailable == [refs[3]]
    assert permission_recheck.served_notes(notes, refs).recheck_unavailable == []
    # A slot joined from another read's notes keeps a hit that either admitted.
    joined = CoverageNotes.joined(notes, CoverageNotes(admitted_refs={refs[3]}))
    assert {refs[0], refs[3]} <= joined.admitted_refs
    assert refs[3] in notes.per_item_refs and refs[3] not in notes.admitted_refs


def test_the_ledger_keeps_the_ask_and_no_outcome() -> None:
    """Fails when a ledger row records what a recheck found, which only a request marked
    private holds, or leaves out the `recheck_permissions` the caller sent."""
    answer = {"results": [], "coverage": {"rechecked": 3, "recheck_unavailable": ["doc:a"]}}
    for op in ("knowledge.search", "search.query"):
        columns = event_args.project_result(answer, op_name=op)
        assert not [key for key in columns if "recheck" in key], columns
    assert "recheck_permissions" in event_args.IDENTIFIER_KEYS


class _Left:
    """A section deadline `seconds` from when it was made."""

    def __init__(self, seconds: float) -> None:
        self.at = time.monotonic() + seconds

    def left(self) -> float:
        return self.at - time.monotonic()


@dataclass
class _Rechecking:
    """A section that renders one per-item hit with a recheck, as the knowledge section's
    renderer does."""

    hit: _SearchHit
    deadlines: list[float]
    name: str = "knowledge"

    def applies(self, plan: Any) -> None:
        return None

    async def run(self, plan: Any) -> SectionResult:
        return await self.render()

    async def render(self) -> SectionResult:
        from server.core.read_envelope import LegCoverage

        deadline = permission_recheck.deadline()
        self.deadlines.append(deadline)
        served = await permission_recheck.recheck_page(
            ORG, [self.hit], _rows([self.hit]), n=1, auth=None, deadline=deadline
        )
        return SectionResult(self.name, served, LegCoverage(leg=self.name, state="searched"))


async def test_a_hanging_source_costs_the_hit_its_recheck_never_the_section(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under `run_sections` and under `finish_section`, a recheck whose source hangs ends
    `RECHECK_TAIL_S` before the section's cut: the section is searched and the hit served
    and named. Fails when a recheck runs to the cut and takes the section with it."""

    async def hang(item: Any, reach: Any, *, deadline: float, audit_namespace: str) -> Any:
        upstream.deadlines.append(deadline)
        # The broker answers its reserve before the deadline it was given.
        await asyncio.sleep(max(0.0, deadline - 0.05 - time.monotonic()))
        return FreshUnavailable(reason="deadline")

    monkeypatch.setattr(permission_recheck.fresh, "verify", hang)
    monkeypatch.setattr(sections, "_SECTIONS", {})
    deadlines: list[float] = []
    hit = _hit("doc://1")
    section = _Rechecking(hit, deadlines)
    register_section(section)
    cut = _Left(0.6)
    [result] = await run_sections(section_plan("knowledge"), cut)
    assert (result.leg.state, result.value) == ("searched", [hit])
    assert len(upstream.deadlines) == 1 and not hit._recheck_admitted
    assert deadlines[0] <= cut.at - permission_recheck.RECHECK_TAIL_S + 0.01
    again = _Rechecking(_hit("doc://2"), deadlines)
    cut = _Left(0.6)
    finished = await finish_section(result, again.render, cut)
    assert finished.leg.state == "searched" and finished.value == [again.hit]
    assert len(upstream.deadlines) == 2 and not again.hit._recheck_admitted
    assert deadlines[1] <= cut.at - permission_recheck.RECHECK_TAIL_S + 0.01
    assert cut_deadline.left_s() == float("inf")
