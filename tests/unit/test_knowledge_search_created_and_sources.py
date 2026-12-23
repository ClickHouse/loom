"""`knowledge.search` under `date: "created"` and under a source filter, without a
ClickHouse server: a document that records no creation time is left out of the page and
counted once in `coverage.trimmed.no_created_at`, on the page past which no later page
reads it again, and the read is twice as deep so the page still fills; a `sources` or
`kinds` that selects no readable source answers an empty page without reading a chunk;
the coverage judges the selected sources alone; and a search at a past time refuses
both filters."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.fanout import AudienceCut, Split
from server.core.errors import PastTimeUnsupportedError, ValidationError
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import coverage_sources, source_filter
from server.knowledge.app import knowledge_search as ks
from server.knowledge.app import search as search_app
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import source_rules as rules_store
from tests.unit.ch_fake import RecordingCH

# The order statement's one-row-per-version cut, which the chunk reads share with no
# other statement.
CUT = "LIMIT 1 BY namespace, source_uri, doc_version\n"
KEYED = "IN {keys:Array(Tuple(String, String, UInt32, UInt64, UInt64))}"
CREATED = datetime(2024, 2, 1, tzinfo=UTC)


def _input(**fields: Any) -> KnowledgeSearchInput:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "query": "harbour pilot",
        "order": "recent",
        "namespaces": ["team"],
        "coverage": "full",
    }
    return KnowledgeSearchInput(**{**base, **fields})


def _created(**fields: Any) -> KnowledgeSearchInput:
    return _input(date="created", since=datetime(2024, 1, 1, tzinfo=UTC), **fields)


def _row(uri: str, day: int) -> dict[str, Any]:
    """One row of the order statement's answer, in the namespace searched."""
    return {
        "namespace": "team",
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "revision": 1,
        "dated_at": f"2024-03-{day:02d} 09:00:00",
    }


def _keyed(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "namespace": ns,
            "source_uri": uri,
            "chunk_idx": idx,
            "doc_version": version,
            "revision": revision,
            "content": f"harbour text of {uri}",
            "context": uri,
            "tags": [],
            "chunk_metadata": json.dumps({"revision": revision}),
            "ingested_at": None,
            "agent": "-",
            "session_id": "-",
            "source_class": "asserted",
        }
        for ns, uri, idx, version, revision in params["keys"]
    ]


class _Embedder:
    model_name = "embed-a"

    async def embed(self, text: str) -> list[float]:
        raise AssertionError("a search ordered by date embedded its query")


def _world(
    monkeypatch: pytest.MonkeyPatch, page: list[dict[str, Any]], *, dated: set[str] = frozenset()
) -> RecordingCH:
    """The handler over a recording ClickHouse whose order statement answers `page`, cut
    to its `page_k`, where the documents of `dated` record a creation time and the others
    none."""

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return list(dict.fromkeys([namespace, *names]))

    async def fill(org: str, hits: list[Any]) -> dict[Any, Any]:
        for hit in hits:
            hit.created_at = CREATED if hit.source_uri in dated else None
        return {}

    async def no_stats(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a search ordered by date read BM25 statistics")

    ch = RecordingCH(strict=False)
    ch.on(CUT, lambda _sql, params: page[: params["page_k"]])
    ch.on(KEYED, _keyed)
    ch.install(monkeypatch)
    monkeypatch.setattr(search_app, "_default_client", lambda: ch)
    monkeypatch.setattr(ks, "get_embedder", _Embedder)
    monkeypatch.setattr(ks, "readable_namespaces", named)
    monkeypatch.setattr(ks.hit_documents, "fill", fill)
    monkeypatch.setattr(knowledge_bm25, "lexical_stats", no_stats)
    monkeypatch.setattr(ks.gaps_app, "record_miss", lambda **_k: None)
    return ch


async def test_an_undated_document_is_left_out_and_counted_once_past_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two documents record no creation time: one between the served hits, one past the
    last of them, which the next page reads again. Fails when an undated document is
    served, the one the next page reads is counted on this page too, the one no page
    reads again is not counted, or the read is not twice as deep, so the page of two
    comes back short."""
    page = [_row("new", 9), _row("mid", 7), _row("old", 5), _row("older", 3), _row("oldest", 1)]
    ch = _world(monkeypatch, page, dated={"new", "old", "older"})
    out = await ks.handle_knowledge_search(_created(top_k=2))
    assert [h.source_uri for h in out.results] == ["new", "old"]
    [order] = ch.statements(CUT)
    assert order.params["page_k"] == 2 * 3 * 2
    assert out.next_cursor is not None
    assert out.coverage is not None and out.coverage.trimmed == {"no_created_at": 1}
    # The same search by each document's date reads half as deep and leaves none out.
    ch.calls.clear()
    out = await ks.handle_knowledge_search(_input(top_k=2, since=datetime(2024, 1, 1, tzinfo=UTC)))
    assert [h.source_uri for h in out.results] == ["new", "mid"]
    assert ch.statements(CUT)[0].params["page_k"] == 2 * 3
    assert out.coverage is not None and "no_created_at" not in out.coverage.trimmed


async def test_a_last_page_counts_every_undated_document_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the page that ends the listing leaves out an undated document past its
    last hit without counting it."""
    page = [_row("new", 9), _row("mid", 7), _row("old", 5), _row("oldest", 1)]
    _world(monkeypatch, page, dated={"new", "old"})
    out = await ks.handle_knowledge_search(_created(top_k=5))
    assert [h.source_uri for h in out.results] == ["new", "old"]
    assert out.next_cursor is None
    assert out.coverage is not None and out.coverage.trimmed == {"no_created_at": 2}


async def test_a_page_of_undated_documents_alone_counts_them_and_moves_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every row the read returned records no creation time, and the read stopped at its
    limit. Fails when the page counts none of them, though the next page continues past
    every one, or names no next page."""
    page = [_row(f"undated-{day}", day) for day in range(20, 10, -1)]
    _world(monkeypatch, page)
    out = await ks.handle_knowledge_search(_created(top_k=1))
    assert out.results == []
    assert out.next_cursor is not None
    assert out.coverage is not None and out.coverage.trimmed == {"no_created_at": 6}


def _source(name: str, **fields: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace=fields.pop("namespace", "team"),
        name=name,
        kind=fields.pop("kind", "wiki"),
        source_id=f"id-{name}",
        access=fields.pop("access", "namespace"),
        **fields,
    )


def _registered(monkeypatch: pytest.MonkeyPatch, registry: list[KnowledgeSource]) -> None:
    """`registry` as the store's active sources, read as the source filter reads them:
    those of the namespaces asked for, by the names and kinds sent; no profile of theirs
    declares a key kind."""

    async def no_key_kinds(org: str, keys: Sequence[tuple[str, str]]) -> list[Any]:
        return []

    monkeypatch.setattr(rules_store, "declared_key_kinds", no_key_kinds)

    async def selectable(
        org: str, namespaces: Sequence[str], *, names: Sequence[str] = (), kinds: Sequence[str] = ()
    ) -> list[KnowledgeSource]:
        return [
            s
            for s in registry
            if s.namespace in namespaces
            and (not names or s.name in names)
            and (not kinds or s.kind in kinds)
        ]

    monkeypatch.setattr(source_filter.store, "selectable_sources_in", selectable)


@pytest.mark.parametrize(
    "fields",
    [
        {"kinds": ["drive"]},
        {"sources": ["team-wiki"], "kinds": ["drive"]},
        # A mirrored source in a namespace with no live mirror holds no copy to keep.
        {"sources": ["unhomed-docs"]},
        {"query": "", "kinds": ["drive"]},
    ],
)
async def test_a_filter_that_selects_no_source_reads_no_chunk(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    """Fails when a `sources` or `kinds` that selects no readable source is refused,
    reads the order statement or a chunk, or answers anything but an empty page."""
    registry = [_source("team-wiki"), _source("unhomed-docs", access=MIRRORED_ACCESS)]

    async def no_mirror(org: str, namespaces: list[str]) -> dict[str, str]:
        return {}

    ch = _world(monkeypatch, [_row("new", 9)], dated={"new"})
    _registered(monkeypatch, registry)
    monkeypatch.setattr(source_filter.mirrors, "live_mirrors", no_mirror)
    out = await ks.handle_knowledge_search(_input(**fields))
    assert out.results == [] and out.next_cursor is None
    assert ch.statements(CUT) == [] and ch.statements(KEYED) == []


async def test_a_selected_source_past_the_namespace_limit_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller reads more namespaces than the limit, and the one source a filter names
    sits in a namespace past it. Fails when that namespace is left unread, so a filter
    that names one source answers nothing, or when the limit stops bounding what the
    narrowed search reads."""
    registry = [
        _source("ops-wiki", namespace="ops"),
        *(_source(f"wiki-{n}", namespace=f"ns-{n}") for n in range(3)),
    ]

    async def fan_out(_input: Any) -> tuple[Split, AudienceCut]:
        return Split(["team", "ns-0", "ns-1"], ["ns-2", "ops"]), AudienceCut()

    _registered(monkeypatch, registry)
    monkeypatch.setattr(ks, "_search_scope", fan_out)
    scope = await ks.resolve_scope(_input(sources=["ops-wiki"]))
    assert (scope.namespaces, scope.skipped) == (("ops",), ())
    kinds = await ks.resolve_scope(_input(kinds=["wiki"]))
    assert (kinds.namespaces, kinds.skipped) == (("ns-0", "ns-1", "ns-2"), ("ops",))
    # The source past the limit binds no home and is not judged in the coverage.
    assert kinds.sources is not None
    assert [s.name for s in kinds.sources.sources] == ["wiki-0", "wiki-1", "wiki-2"]
    assert [ns for ns, _tag in kinds.sources.homes] == ["ns-0", "ns-1", "ns-2"]


async def test_a_key_kind_needs_a_term_and_keeps_its_keys_of_the_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`team-wiki`'s profile declares the key kind `error_code`. Fails when a search
    under it whose query holds no term is not refused (422 `key_kind_needs_query` on
    `kinds`), when it keeps a source that does not declare it, or when its kind keys
    are not the query's terms under it, which every leg keeps a chunk by."""

    async def fan_out(_input: Any) -> tuple[Split, AudienceCut]:
        return Split(["team"], []), AudienceCut()

    async def declared(org: str, keys: Sequence[tuple[str, str]]) -> list[Any]:
        return [("team", "team-wiki", "id-team-wiki", ["error_code"])]

    _registered(monkeypatch, [_source("team-wiki"), _source("team-docs")])
    monkeypatch.setattr(rules_store, "declared_key_kinds", declared)
    monkeypatch.setattr(ks, "_search_scope", fan_out)
    for query in ("", "?!"):
        with pytest.raises(ValidationError) as refused:
            await ks.resolve_scope(_input(query=query, kinds=["error_code"]))
        detail = refused.value.to_detail()
        assert (detail["reason"], detail["field"]) == ("key_kind_needs_query", "kinds")
    asked = _input(query="Error 62", kinds=["error_code"])
    scope = await ks.resolve_scope(asked)
    assert scope.sources is not None
    assert [s.name for s in scope.sources.sources] == ["team-wiki"]
    request = ks.SearchRequest(asked, scope.namespaces, scope.skipped, sources=scope.sources)
    assert request.kind_keys() == ("error_code:error", "error_code:62")
    assert ks.SearchRequest(asked, ("team",), ()).kind_keys() == ()


async def test_a_source_filter_counts_nothing_the_audience_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A selection holds no source of a namespace the audience cut, so no read can count
    what it cut there: the cut is read by none and marked uncounted. Fails when a filtered
    search under an audience reads as complete while it lost a namespace."""

    async def fan_out(_input: Any) -> tuple[Split, AudienceCut]:
        return Split(["team", "ops"], []), AudienceCut(("cut",))

    _registered(monkeypatch, [_source("ops-wiki", namespace="ops")])
    monkeypatch.setattr(ks, "_search_scope", fan_out)
    filtered = await ks.resolve_scope(_input(sources=["ops-wiki"]))
    assert filtered.namespaces == ("ops",)
    assert filtered.audience_cut == AudienceCut(uncounted=True)
    assert (await ks.resolve_scope(_input())).audience_cut == AudienceCut(("cut",))


async def test_a_selected_source_alone_judges_the_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search filtered to `team-wiki`, current, in a namespace whose `archive` fails
    to sync. Fails when the coverage lists `archive`, which could serve no hit, or reads
    the answer as incomplete for its state."""
    registry = [_source("team-wiki"), _source("archive")]

    async def states(org: str, namespaces: list[str]) -> dict[str, tuple[Any, ...]]:
        listed = (_listed("archive", "not_syncing"), _listed("team-wiki", "current"))
        return {ns: listed if ns == "team" else () for ns in namespaces}

    _world(monkeypatch, [_row("new", 9)], dated={"new"})
    _registered(monkeypatch, registry)
    monkeypatch.setattr(coverage_sources, "_read", states)
    out = await ks.handle_knowledge_search(_input(sources=["team-wiki"]))
    assert out.coverage is not None
    assert [(s.name, s.state) for s in out.coverage.sources] == [("team-wiki", "current")]
    assert out.coverage.complete
    coverage_sources.reset()
    every = await ks.handle_knowledge_search(_input())
    assert every.coverage is not None and not every.coverage.complete
    assert {s.name for s in every.coverage.sources} == {"archive", "team-wiki"}


def _listed(name: str, state: str) -> Any:
    return coverage_sources._Listed(
        source_id=f"id-{name}",
        shown_to_all=True,
        name=name,
        kind="wiki",
        state=state,  # type: ignore[arg-type]
        last_synced_at=None,
        lag_bound_s=None,
    )


@pytest.mark.parametrize(
    ("fields", "named"),
    [
        ({"sources": ["team-wiki"]}, "sources or kinds"),
        ({"kinds": ["wiki"]}, "sources or kinds"),
        ({"date": "created", "since": datetime(2024, 1, 1, tzinfo=UTC)}, 'date "created"'),
    ],
)
async def test_a_search_at_a_past_time_refuses_a_source_or_creation_filter(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], named: str
) -> None:
    """Its legs apply neither filter. Fails when `knowledge.search` with `known_as_of`
    serves `sources`, `kinds` or `date: "created"`, which would answer every source's
    documents dated by their last change, or reads anything before it refuses."""

    async def no_read(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a refused search read")

    monkeypatch.setattr(ks, "resolve_search", no_read)
    asked = KnowledgeSearchInput(
        org="acme",
        namespace="team",
        query="harbour pilot",
        known_as_of=datetime(2024, 6, 1, tzinfo=UTC),
        **fields,
    )
    with pytest.raises(PastTimeUnsupportedError) as refused:
        await ks.handle_knowledge_search(asked)
    assert refused.value.code == "PAST_TIME_UNSUPPORTED" and named in str(refused.value)
