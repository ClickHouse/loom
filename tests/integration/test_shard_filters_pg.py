"""knowledge.list's and knowledge.search's filters on content shards, on a Postgres
database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#filters-and-orders): each test writes one fixture
through main's Postgres-mode tables, copies it to its shard with `cutover_org`, and finds
the shard's answer equal to main's for the same call. A list keeps and orders the documents
main's list does, alone and combined, with main's chunk counts, page by page through its
cursors, and lists the deleted ones main's list of them does; a lexical-only search keeps
the documents main's filter terms keep, each filter alone and combined, whether the shard
scores the passing documents exactly, keeps them in its plan's scans or widens its plans; a
selective filter's hybrid search finds every passage main's does; a deleted document and an
erased one are in no answer."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pytest

from server.core import ch, content_directory
from server.core.tag_sql import exact_tag_filter, list_tag_filter
from server.core.vectors.prefix import parse_prefix_label, project
from server.embedding import content as content_embedding
from server.knowledge.app import (
    content_cutover,
    content_erasure,
    content_search,
    pg_serving,
    search,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.app import shard_reads as shard_list
from server.knowledge.app.restore import RESTORE_WINDOW
from server.knowledge.domain.access_groups import principals
from server.knowledge.domain.date_range import DateRange, date_range
from server.knowledge.store import chunks, documents
from server.knowledge.store import content_search as search_store
from server.knowledge.store.content_search import SearchFilter
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration import test_content_cutover_pg as cut
from tests.integration._content_shards import Shards, refresh_term_stats, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_writers_pg import _write

pytestmark = pytest.mark.asyncio

NS = cut.NS
JAN = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search budget no local statement reaches, and no answer times yet: the cut-offs a
    process sets on its earlier searches would otherwise cut a slower one short."""
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()


@dataclass(frozen=True)
class _Doc:
    tags: list[str]
    written: int  # days after JAN
    format: str = "markdown"
    session: str = "-"
    source_class: str = "asserted"
    metadata: dict[str, str] = field(default_factory=dict)
    properties: dict[str, str] = field(default_factory=dict)
    lines: int = 1
    deleted: bool = False


_DOCS: Mapping[str, _Doc] = {
    "docs/a": _Doc(
        ["Alpha", "kb"],
        1,
        session="s1",
        metadata={
            "source_modified_at": "2026-01-10T00:00:00+00:00",
            "source_kind": "meeting",
            "source_created_at": "2026-01-02T08:00:00+00:00",
        },
        properties={"team": "a"},
        lines=3,
    ),
    "docs/b": _Doc(
        ["alpha"],
        2,
        format="html",
        session="s2",
        source_class="external",
        metadata={"source_modified_at": "2026-02-10T00:00:00+00:00"},
        properties={"team": "b"},
    ),
    "notes/c": _Doc(["beta"], 3, session="s1", properties={"team": "a", "tier": "1"}),
    "notes/d": _Doc(
        ["kb"],
        4,
        format="text",
        source_class="derived",
        metadata={"source_kind": "meeting", "source_created_at": "2026-03-01T00:00:00+00:00"},
    ),
    "docs/e": _Doc(["kb"], 5, metadata={"source_link": "https://example.com/e"}, deleted=True),
}


async def _populate(org: str) -> int:
    """`_DOCS` as main keeps them: each document's `loom.documents` row, its chunks and its
    head holding the same fields, a deleted one by a tombstone one version on and its
    chunks superseded, as main's delete leaves them, and the parse record current for each
    live one that names properties."""
    v = time.time_ns()
    parses = []
    for i, (uri, d) in enumerate(_DOCS.items()):
        version = v + 10 * i
        text = "".join(f"the plan for {uri}, line {n}\n" for n in range(d.lines))
        meta = json.dumps(d.metadata)
        at = (JAN + timedelta(days=d.written)).replace(tzinfo=None)
        row = {
            "tags": d.tags,
            "metadata": meta,
            "format": d.format,
            "session_id": d.session,
            "source_class": d.source_class,
            "ingested_at": at,
            "agent": "importer",
            "user_id": "ana",
            "title": f"title of {uri}",
        }
        doc_id = uuid.uuid4()
        await cut._document(org, NS, uri, version, text, revision=1, doc_id=doc_id, **row)
        chunk = {"char_start": 0, "revision": 1, "format": d.format}
        who = {
            "tags": d.tags,
            "session_id": d.session,
            "source_class": d.source_class,
            "doc_metadata": meta,
            "ingested_at": at,
            "chunk_metadata": json.dumps(chunk),
        }
        await cut._main_chunks(org, uri, version, text, revision=1, who=who)
        head = version
        if d.deleted:
            head = version + 1
            gone = {"superseded_at": cut._now(), "doc_id": doc_id}
            await cut._document(org, NS, uri, head, text, revision=1, **gone, **row)
            await chunks.mark_doc_superseded(org, NS, uri)
        await cut._main_head(
            org,
            uri,
            head,
            text,
            revision=1,
            chunks=version,
            deleted=d.deleted,
            doc_id=str(doc_id),
            **row,
        )
        if d.properties:
            parses.append(_record(org, uri, head, d.properties))
    await ch.get_client().insert("document_parses", parses)
    return v


def _record(org: str, uri: str, doc_version: int, properties: dict[str, str]) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "source_uri": uri,
        "doc_version": doc_version,
        "version": 1,
        "revision": 1,
        "content_sha256": "",
        "properties": properties,
    }


@dataclass(frozen=True)
class _List:
    """One list's arguments, as knowledge.list takes them."""

    tags: tuple[str, ...] = ()
    tags_every: bool = False
    tags_none: tuple[str, ...] = ()
    since: datetime | None = None
    until: datetime | None = None
    prefixes: tuple[str, ...] = ()
    order: str = "ingested"
    properties: Mapping[str, str] | None = None
    protected: tuple[str, ...] | None = None
    include_superseded: bool = False


async def _main_list(org: str, a: _List) -> list[tuple[str, int]]:
    def protected(params: dict[str, Any]) -> str:
        pairs = [(NS, p) for p in a.protected or ()]
        return documents.protected_term(params, pairs)

    rows = await documents.list_with_chunk_counts(
        org,
        [NS],
        include_superseded=a.include_superseded,
        tag_filter=list_tag_filter(a.tags, every=a.tags_every),
        tags_none=a.tags_none,
        dated=date_range(a.since, a.until),
        uri_prefixes=list(a.prefixes) or None,
        order=a.order,
        limit=50,
        property_equals=a.properties,
        exclude=protected if a.protected is not None else None,
    )
    return [(str(r["source_uri"]), int(r["chunk_count"])) for r in rows]


async def _shard_page(
    org: str, a: _List, *, limit: int = 50, after: shard_list.ListPlace | None = None
) -> shard_list.ContentListing:
    return await shard_list.list_page(
        org,
        NS,
        principals(),
        limit=limit,
        after=after,
        prefixes=a.prefixes,
        tags=a.tags,
        tags_every=a.tags_every,
        tags_none=a.tags_none,
        since=a.since,
        until=a.until,
        order=a.order,
        property_equals=a.properties,
        protected=a.protected,
        include_superseded=a.include_superseded,
    )


async def _shard_list(org: str, a: _List) -> list[tuple[str, int]]:
    page = await _shard_page(org, a)
    return [(d.source_uri, d.chunk_count) for d in page.documents]


async def _shard_pages(org: str, a: _List) -> list[tuple[str, int]]:
    """Every page of `a` of one document, each read past the last one's cursor."""
    found: list[tuple[str, int]] = []
    after = None
    for _ in range(4 * len(_DOCS)):
        page = await _shard_page(org, a, limit=1, after=after)
        found += [(d.source_uri, d.chunk_count) for d in page.documents]
        if page.after is None:
            return found
        assert isinstance(page.after, shard_list.ListPlace)
        after = page.after
    raise AssertionError(f"{a} did not end")


_LISTS = (
    _List(),
    _List(order="recent"),
    _List(include_superseded=True),
    _List(tags=("ALPHA",)),
    _List(tags=("alpha", "KB"), tags_every=True),
    _List(tags_none=("kb",)),
    _List(tags_none=("KB",)),
    _List(since=JAN + timedelta(days=5)),
    _List(until=JAN + timedelta(days=3)),
    _List(since=JAN + timedelta(days=2), until=JAN + timedelta(days=9), order="recent"),
    _List(prefixes=("notes/",)),
    _List(properties={"team": "a"}),
    _List(properties={"team": "a", "tier": "1"}),
    _List(protected=("notes/c",)),
    _List(protected=()),
    _List(
        tags=("kb", "beta"),
        tags_none=("Alpha",),
        prefixes=("notes/",),
        since=JAN,
        order="recent",
    ),
)


async def test_a_list_answers_each_filter_and_order_as_mains(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list filter, alone or combined, or a time order, keeps or orders a
    document otherwise than main's list, counts its chunks otherwise, or pages through its
    cursors otherwise when each shard reads a window of two heads."""
    org = unique_org("twin-lists")
    await _populate(org)
    main = [await _main_list(org, a) for a in _LISTS]
    assert main[0] == [("notes/d", 1), ("notes/c", 1), ("docs/b", 1), ("docs/a", 3)]
    assert [[uri.split("/")[1] for uri, _ in answer] for answer in main] == [
        ["d", "c", "b", "a"],
        ["b", "a", "d", "c"],
        ["e", "d", "c", "b", "a"],
        ["b", "a"],
        ["a"],
        ["c", "b"],
        ["d", "c", "b", "a"],
        ["b", "a"],
        ["c"],
        ["a", "d", "c"],
        ["d", "c"],
        ["c", "a"],
        ["c"],
        ["c"],
        [],
        ["d", "c"],
    ]
    # A deleted document counts no chunk.
    assert main[2][0] == ("docs/e", 0)
    assert await content_cutover.cutover_org(org) == [NS]
    for a, answer in zip(_LISTS, main, strict=True):
        assert (a, await _shard_list(org, a)) == (a, answer)
    monkeypatch.setattr(settings, "knowledge_content_list_scan_heads", 2)
    for a, answer in zip(_LISTS, main, strict=True):
        assert (a, await _shard_pages(org, a)) == (a, answer)


async def test_a_list_of_deleted_documents_answers_as_mains(shards: Shards) -> None:
    """Fails when the deleted documents inside the restore window are listed otherwise
    than main's list of them, or without the fields it reads."""
    org = unique_org("twin-deleted")
    await _populate(org)
    window = datetime.now(UTC) - RESTORE_WINDOW
    main = await documents.list_deleted(org, NS, window_start=window, before=None)
    assert [r["source_uri"] for r in main] == ["docs/e"]
    assert await content_cutover.cutover_org(org) == [NS]
    page = await shard_list.list_page(org, NS, principals(), deleted_only=True)
    [doc] = page.documents
    [row] = main
    assert (doc.source_uri, doc.title, doc.tags) == (row["source_uri"], row["title"], ("kb",))
    assert doc.source_link == row["source_link"] == "https://example.com/e"
    assert doc.deleted_at is not None
    assert doc.deleted_at.replace(tzinfo=None) == row["deleted_at"].replace(tzinfo=None)
    assert {k: doc.fields[k] for k in shard_list.DELETED_METADATA} == {
        k: row[k] for k in shard_list.DELETED_METADATA
    }
    assert (doc.fields["doc_id"], doc.fields["has_blob"]) == (row["doc_id"], bool(row["has_blob"]))


async def _main_found(org: str, q: search.HybridSearchQuery) -> set[str]:
    """The live documents whose chunks main's filter terms keep (`search._filters`); under
    `date: created` one that records no creation is left out, as main's page leaves it."""
    where, params = search._filters(q)
    if q.created is not None:
        where = [*where, f"{search._CREATED} IS NOT NULL"]
    rows = await ch.get_client().query_all(
        "SELECT DISTINCT source_uri FROM loom.chunks WHERE org = {org:String} "
        f"AND namespace = {{ns:String}}{''.join(f' AND {w}' for w in where)}",
        params={**params, "org": org, "ns": NS},
    )
    live = {uri for uri, d in _DOCS.items() if not d.deleted}
    return {str(r["source_uri"]) for r in rows} & live


async def _shard_search(org: str, f: SearchFilter) -> content_search.ContentAnswer:
    return await content_search.search(
        org, [NS], "plan", principals(), limit=50, lexical_weight=1.0, lexical_only=True, filters=f
    )


async def _shard_found(org: str, f: SearchFilter) -> set[str]:
    return {h.source_uri for h in (await _shard_search(org, f)).hits}


def _searches() -> list[tuple[dict[str, Any], SearchFilter]]:
    """Each search filter as main's query and the shard's filter take it."""
    written = datetime.now(UTC) - (JAN + timedelta(days=2, hours=12))
    dated = DateRange((JAN + timedelta(days=5)).replace(tzinfo=None), datetime(2026, 3, 2))
    created = DateRange(JAN.replace(tzinfo=None), datetime(2026, 1, 10))
    shard_written = JAN + timedelta(days=2, hours=12)

    def tags(t: list[str], every: bool = False, exclude: list[str] | None = None) -> Any:
        return exact_tag_filter(t, every=every, exclude=exclude)

    return [
        ({}, SearchFilter()),
        ({"tags": ["Alpha"]}, SearchFilter(tags=tags(["Alpha"]))),
        ({"tags": ["alpha"]}, SearchFilter(tags=tags(["alpha"]))),
        (
            {"tags": ["kb", "Alpha"], "tags_every": True},
            SearchFilter(tags=tags(["kb", "Alpha"], every=True)),
        ),
        ({"exclude_tags": ["kb"]}, SearchFilter(tags=tags([], exclude=["kb"]))),
        ({"uri_prefixes": ["notes/"]}, SearchFilter(prefixes=("notes/",))),
        ({"session_ids": ["s1"]}, SearchFilter(sessions=("s1",))),
        ({"source_classes": ["external"]}, SearchFilter(classes=("external",))),
        ({"formats": ["markdown"]}, SearchFilter(formats=("markdown",))),
        (
            {"since_seconds": int(written.total_seconds())},
            SearchFilter(written_since=shard_written),
        ),
        ({"dated": dated}, SearchFilter(dated=dated)),
        (
            {"dated": dated, "created_kinds": ("meeting",)},
            SearchFilter(dated=dated, created_kinds=("meeting",)),
        ),
        ({"created": created}, SearchFilter(created=created)),
        (
            {"tags": ["kb"], "formats": ["markdown"], "session_ids": ["s1"]},
            SearchFilter(tags=tags(["kb"]), formats=("markdown",), sessions=("s1",)),
        ),
    ]


async def test_a_lexical_only_search_keeps_the_documents_mains_filters_keep(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search filter, alone or combined, keeps a document on the shard that
    main's filter terms do not, or leaves out one they keep, whether the shard scores the
    passing documents exactly, at the default share a word may hold, or widens its plans,
    or when an erased or deleted document is found."""
    org = unique_org("twin-search")
    await _populate(org)
    cases = _searches()
    main = []
    for args, _ in cases:
        q = search.HybridSearchQuery(
            org=org, namespaces=(NS,), embedding_model="", query_vec=[], top_k=50, **args
        )
        main.append(await _main_found(org, q))
    assert main[0] == {"docs/a", "docs/b", "notes/c", "notes/d"}
    assert all(0 < len(answer) < 4 for answer in main[1:]), main
    assert await content_cutover.cutover_org(org) == [NS]
    # A document written on the shard, then erased with its writer.
    entry = (await content_directory.resolve(org, [NS])).placed[NS]
    erased = replace(_write(entry, "the plan erased\n", uri="docs/erased"), head={"user_id": "ann"})
    assert await cw.write(org, NS, 0, [erased]) == [None]
    assert await content_erasure.erase_user(org, "ann", ["ann"]) == 1
    await refresh_term_stats(shards.pooled)
    # "plan" is in every chunk, past the default share a word may hold: the exact path
    # scores the passing documents on it all the same.
    for (args, f), answer in zip(cases[1:], main[1:], strict=True):
        assert (args, await _shard_found(org, f)) == (args, answer)
    # The unfiltered search and the widened plans read it only under a cap it fits.
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    assert await _shard_found(org, cases[0][1]) == main[0]
    # Past one passing document the shard widens each leg's plan by the share that passes,
    # each scan keeping the passing documents it found alone, and names none.
    monkeypatch.setattr(search_store, "FILTER_EXACT_KEYS", 1)
    for (args, f), answer in zip(cases, main, strict=True):
        assert (args, await _shard_found(org, f)) == (args, answer)
    passing = await _shard_search(org, SearchFilter(prefixes=("docs/",)))
    assert passing.coverage == []
    # Past the documents its scan returns, each leg keeps the rows that pass of its widened
    # plan, and the answer names the namespace.
    monkeypatch.setattr(search_store, "FILTER_SCAN_KEYS", 1)
    for (args, f), answer in zip(cases, main, strict=True):
        assert (args, await _shard_found(org, f)) == (args, answer)
    widened = await _shard_search(org, SearchFilter(prefixes=("docs/",)))
    assert [c.reason for c in widened.coverage] == [content_search.FILTER_WIDENED]
    # A scan its row bound refuses widens the same way and is named as refused.
    monkeypatch.setattr(search_store, "FILTER_SCAN_ROWS", 1)
    for (args, f), answer in zip(cases, main, strict=True):
        assert (args, await _shard_found(org, f)) == (args, answer)
    unscanned = await _shard_search(org, SearchFilter(prefixes=("docs/",)))
    assert [c.reason for c in unscanned.coverage] == [content_search.FILTER_UNSCANNED]
    everything = await shard_list.list_page(org, NS, principals(), include_superseded=True)
    assert "docs/erased" not in {d.source_uri for d in everything.documents}


# A selective filter's fixture: every document's one line holds the query's word, past the
# share of the chunks a word may hold to draw candidates, and one session keeps a few.
_SELECTIVE_DOCS, _FEW = 120, 30


async def _populate_sessions(org: str) -> int:
    """`_SELECTIVE_DOCS` documents as main keeps them, the first `_FEW` in session `few`,
    each at its own version, so its chunk's vector is its own."""
    v = time.time_ns()
    for i in range(_SELECTIVE_DOCS):
        uri, version = f"sel/{i}", v + i
        text = f"the plan for sel/{i}\n"
        session = "few" if i < _FEW else "many"
        row = {"session_id": session, "agent": "importer", "user_id": "ana"}
        await cut._document(org, NS, uri, version, text, revision=1, title=f"title of {uri}")
        await cut._main_chunks(org, uri, version, text, revision=1, who={"session_id": session})
        await cut._main_head(org, uri, version, text, revision=1, chunks=version, **row)
    return v


async def test_a_selective_filters_hybrid_search_finds_every_passage_mains_finds(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a session that keeps 30 of 120 documents, searched by a word every chunk
    holds and a vector, finds other passages on the shard than main's hybrid search finds,
    or ranks the three the vector leans on otherwise, or when the shard does not score the
    passing documents exactly. The vector leg keeps 8 rows a shard, so a plan made for an
    unfiltered search would sample the session's passages, and the word is past the share
    a word may hold, so the plan reads none of its postings."""
    org = unique_org("twin-selective")
    v = await _populate_sessions(org)
    leaning = [(3, 1.0), (7, 0.7), (11, 0.45)]
    query = np.sum([w * np.array(cut._vector((v + i) % 1000)) for i, w in leaning], axis=0)
    vector = [float(x) for x in query / np.linalg.norm(query)]

    async def documents_vector(text: str, model: str, *, reads: Any) -> list[float]:
        parsed = parse_prefix_label(model)
        assert parsed is not None
        return project(vector, parsed[0])

    monkeypatch.setattr(content_embedding, "documents_vector", documents_vector)
    parsed = parse_prefix_label(settings.content_provider_model())
    assert parsed is not None

    async def ranked(size: int) -> list[search.ChunkHit]:
        q = search.HybridSearchQuery(org, (NS,), parsed[1], vector, size, session_ids=["few"])
        return await search.hybrid_search(q)

    with cut._person(org):
        main, _ = await pg_serving.served_search(org, ranked, 50)
    found = [(h.source_uri, h.chunk_idx) for h in main]
    assert len(found) == _FEW and found[:3] == [("sel/3", 0), ("sel/7", 0), ("sel/11", 0)]
    assert await content_cutover.cutover_org(org) == [NS]
    monkeypatch.setattr(settings, "content_rescore_limit", 8)
    monkeypatch.setattr(settings, "content_rescore_round", 8)
    narrowed: list[search_store.Narrowed] = []
    narrow = search_store.narrowed

    async def recorded(*args: Any, **kw: Any) -> search_store.Narrowed:
        narrowed.append(await narrow(*args, **kw))
        return narrowed[-1]

    monkeypatch.setattr(search_store, "narrowed", recorded)
    answer = await content_search.search(
        org,
        [NS],
        "plan",
        principals(),
        limit=50,
        lexical_weight=1.0,
        filters=SearchFilter(sessions=("few",)),
    )
    [n] = narrowed
    assert n.exact is not None and len(n.exact) == _FEW
    assert answer.coverage == []
    assert {(h.source_uri, h.chunk) for h in answer.hits} == set(found)
    vector_only = await content_search.search(
        org,
        [NS],
        "plan",
        principals(),
        limit=50,
        lexical_weight=1.0,
        vector_only=True,
        filters=SearchFilter(sessions=("few",)),
    )
    assert [(h.source_uri, h.chunk) for h in vector_only.hits][:3] == found[:3]
