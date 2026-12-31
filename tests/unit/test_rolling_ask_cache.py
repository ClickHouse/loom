"""memory.ask over a knowledge passage that may be a copy of a rolling source keeps nothing
derived from it past the request: its model calls neither read nor write the response
cache, and its answer stores no precedent. A Drive copy, stamped or written before the
stamp existed, a copy at a worker-fed source's addresses while its source's terms bound
its copies, and a passage whose document row or source window is not read count as such
a copy; the same ask over another document's passage, or over a worker-fed copy of a
source whose terms bound nothing, is cached and kept as before. A search marks its hits
from their rows alone and reads no source; the ask reads the windows of the sources
behind the copies only those windows decide, once per source: each the active source a
copy's address names, registered in the hit's namespace whichever row stores it; a copy
of a removed source is under the default window."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import hit_documents, source_windows
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.contract_choice import terms_json
from server.knowledge.domain.rolling import DEFAULT_DAYS, Rolling, marked, unresolved_at
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import REMOVAL_MARK, KnowledgeSource, mirror_uri_suffix
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as sources_store
from server.memory.app.ask.context_blocks import AskBlock
from server.settings import settings
from tests.unit.model_cache_fake import CacheTables, settle
from tests.unit.test_memory_ask_precedents import _ask
from tests.unit.test_memory_ask_precedents import prec_env as prec_env  # the fixture

DOC = "https://docs.example.com/document/d/doc1/edit"
PAGE = "https://notes.example.com/page/plan"
DRIVE_STAMPED = {"source_kind": "gdrive", "source_name": "plans", "source_terms": "rolling"}
DRIVE_UNSTAMPED = {"source_kind": "gdrive", "source_name": "plans"}
NOTES = {"source_kind": "notion", "source_name": "notes"}
# Worker-fed sources, and a copy of `threads` written before its terms bound its copies,
# or by an earlier build: no stamp, and a kind that is not rolling.
THREADS, MAIL = (
    KnowledgeSource(
        "o", "ns", name, "mcp", source_id, credential_mode="worker", worker_subject="sa:mail"
    )
    for name, source_id in [
        ("threads", "7d9c1b0e-4f3a-4c2d-9e8b-1a2b3c4d5e6f"),
        ("mail", "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"),
    ]
)
WORKER = assigned_uri(THREADS.source_id, "conv-1")
WORKER_UNSTAMPED = {"source_kind": "mcp", "source_name": "threads"}
BOUNDED = Rolling(7, True, worker_fed=True)
BOUND = Terms("bounded", 7)  # the terms whose window is BOUNDED


class _Windows:
    """The source registry and the worker-fed sources' windows, each read counted: the
    registry holds the latest row of each name of `registry`, every source's window is
    `window`, and an exception fails the windows read. `sources` records the ids each read
    by id asked, `named` each read of an active source by name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.registry: list[KnowledgeSource] = [THREADS, MAIL]
        self.window: Rolling | Exception | None = None
        self.sources: list[list[str]] = []
        self.named: list[tuple[str, str]] = []
        self.reads: list[list[str]] = []
        monkeypatch.setattr(source_windows.store, "latest_by_id", self.latest_by_id)
        monkeypatch.setattr(source_windows.store, "get_source", self.get_source)
        monkeypatch.setattr(source_windows, "windows", self.windows)

    async def latest_by_id(self, org: str, ids: Any) -> list[KnowledgeSource]:
        assert org == "o"
        self.sources.append(list(ids))
        return [s for s in self.registry if s.source_id in ids]

    async def get_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        assert org == "o"
        self.named.append((namespace, name))
        return next(
            (
                s
                for s in self.registry
                if (s.namespace, s.name, s.active) == (namespace, name, True)
            ),
            None,
        )

    async def windows(self, srcs: Any) -> dict[str, Rolling | None]:
        self.reads.append([s.name for s in srcs])
        if isinstance(self.window, Exception):
            raise self.window
        return {s.source_id: self.window for s in srcs}


class _Cache(CacheTables):
    """The response cache's table, counting its reads."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.reads += 1
        return await super().query_one(sql, params)


@pytest.fixture
def passage(prec_env: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The knowledge block's one passage (its address), the metadata its document row
    reads (None: no row), the response cache, which the ask uses, and the sources'
    windows the rolling check reads."""
    state: dict[str, Any] = {
        "uri": DOC,
        "metadata": DRIVE_STAMPED,
        "cache": _Cache(),
        "windows": _Windows(monkeypatch),
    }

    class _Knowledge:
        async def current(self) -> AskBlock:
            hit = _SearchHit(
                source_uri=state["uri"],
                chunk_idx=0,
                content="The plan ships in May.",
                tags=[],
                distance=0.2,
                similarity=0.8,
                namespace="ns",
            )
            return AskBlock(f"[knowledge:{state['uri']}#0] The plan ships in May.", 1, (hit,))

    async def knowledge(*_a: Any, **_k: Any) -> _Knowledge:
        return _Knowledge()

    async def page_rows(org: str, keys: Any) -> list[dict[str, Any]]:
        meta = state["metadata"]
        if meta is None:
            return []
        return [
            {"namespace": ns, "source_uri": uri, "metadata": json.dumps(meta)} for ns, uri in keys
        ]

    monkeypatch.setattr("server.memory.app.ask.pipeline.knowledge_passages", knowledge)
    monkeypatch.setattr(hit_documents, "page_rows", page_rows)
    monkeypatch.setattr(settings, "memory_ask_llm_cache_default", True)
    monkeypatch.setattr("server.core.ch.get_client", lambda: state["cache"])
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata", [DRIVE_STAMPED, DRIVE_UNSTAMPED, None], ids=["stamped", "unstamped", "no-row"]
)
async def test_an_ask_over_a_rolling_copy_keeps_nothing_past_the_request(
    prec_env: Any, passage: dict[str, Any], metadata: dict[str, Any] | None
) -> None:
    """Fails when an answer derived from a copy of a rolling source, derived again within
    its window, outlives the request in the response cache or as a precedent."""
    passage["metadata"] = metadata
    out = await _ask()
    await settle()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 1
    assert passage["cache"].reads == 0 and passage["cache"].rows == {}
    assert prec_env.inserts == []


@pytest.mark.asyncio
async def test_the_same_ask_over_another_document_is_cached_and_kept(
    prec_env: Any, passage: dict[str, Any]
) -> None:
    """Fails when the rolling check keeps an ordinary answer out of the caches."""
    passage["uri"], passage["metadata"] = PAGE, NOTES
    out = await _ask()
    await settle()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 1
    assert passage["cache"].reads == 1 and len(passage["cache"].rows) == 1
    assert len(prec_env.inserts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("window", "kept"),
    [(BOUNDED, False), (None, True), (RuntimeError("cards unread"), False)],
    ids=["bounded", "unbounded", "unreadable"],
)
async def test_an_ask_over_an_unstamped_worker_fed_copy_keeps_text_only_off_its_window(
    prec_env: Any, passage: dict[str, Any], window: Rolling | Exception | None, kept: bool
) -> None:
    """Fails when the passage's rolling check reads the copy's stamp and kind alone, or
    counts every copy at a worker-fed source's addresses as rolling: such a copy carries
    neither when written before its source's terms bound its copies, or by an earlier
    build, so its source's window decides. Under a window nothing derived from it outlives
    the request; a source whose terms bound nothing keeps the cache and the precedent; a
    window that cannot be read counts as one. One registry read and one windows read."""
    passage["uri"], passage["metadata"] = WORKER, WORKER_UNSTAMPED
    passage["windows"].window = window
    out = await _ask()
    await settle()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 1
    assert passage["windows"].sources == [[THREADS.source_id]]
    assert passage["windows"].reads == [["threads"]]
    assert passage["cache"].reads == int(kept) and len(passage["cache"].rows) == int(kept)
    assert len(prec_env.inserts) == int(kept)


@pytest.mark.asyncio
async def test_an_ask_over_other_documents_reads_no_source(
    prec_env: Any, passage: dict[str, Any]
) -> None:
    """Fails when the rolling check reads a source for a passage its row decides."""
    for uri, metadata in [(DOC, DRIVE_UNSTAMPED), (PAGE, NOTES)]:
        passage["uri"], passage["metadata"] = uri, metadata
        await _ask()
    assert passage["windows"].sources == [] and passage["windows"].reads == []
    assert passage["windows"].named == []


class _Shown:
    def hides_address(self, *_a: Any, **_k: Any) -> bool:
        return False


def _page(monkeypatch: pytest.MonkeyPatch, stored: dict[str, dict[str, Any]]) -> list[_SearchHit]:
    """A search page of one hit at each address of `stored`, whose row holds its metadata,
    with the documents read `fill` makes faked."""

    async def withheld_for(org: str, keys: Any) -> _Shown:
        return _Shown()

    async def page_documents(org: str, keys: Any) -> list[dict[str, Any]]:
        return [
            {
                "namespace": ns,
                "source_uri": uri,
                "metadata": json.dumps(stored[uri]),
                "format": "markdown",
                "title": uri,
                "source_link": "",
                "source_modified_at": None,
                "actor": "sync",
            }
            for ns, uri in keys
        ]

    async def no_origin(*_a: Any) -> None:
        return None

    monkeypatch.setattr(hit_documents.copy_freshness, "withheld_for", withheld_for)
    monkeypatch.setattr(hit_documents.documents, "page_documents", page_documents)
    monkeypatch.setattr(hit_documents.synced_from, "fill", no_origin)
    return [
        _SearchHit(
            source_uri=uri,
            chunk_idx=0,
            content="text",
            tags=[],
            distance=0.2,
            similarity=0.8,
            namespace="ns",
        )
        for uri in stored
    ]


@pytest.mark.asyncio
async def test_a_search_page_marks_its_hits_with_no_source_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the page's documents read reads a source, or marks a hit by more than
    its row: a Drive copy is marked rolling and an ordinary page not, with no source read;
    an unstamped copy at a worker-fed source's addresses is left to its source's window,
    which `any_rolling` reads only when no other hit already answers, once."""
    windows = _Windows(monkeypatch)
    hits = _page(monkeypatch, {DOC: DRIVE_UNSTAMPED, WORKER: WORKER_UNSTAMPED, PAGE: NOTES})
    await hit_documents.fill("o", hits)
    assert {h.source_uri: h._rolling for h in hits} == {DOC: True, WORKER: None, PAGE: False}
    assert [h._unresolved for h in hits] == [None, WORKER_UNSTAMPED, None]
    assert await hit_documents.any_rolling("o", hits) is True
    assert await hit_documents.any_rolling("o", hits[2:]) is False
    assert windows.sources == [] and windows.reads == []
    assert await hit_documents.any_rolling("o", hits[1:]) is False
    assert windows.sources == [[THREADS.source_id]] and windows.reads == [["threads"]]
    assert (hits[1]._rolling, hits[1]._unresolved) == (False, None)


@pytest.mark.asyncio
async def test_an_ask_reads_each_source_behind_its_worker_fed_copies_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rolling check reads a source per copy, or a window per source: two
    copies of one worker-fed source and one of another take one registry read and one
    windows read for both sources, and a copy whose source's terms bound it marks the page
    rolling."""
    windows = _Windows(monkeypatch)
    windows.window = BOUNDED
    stored = {
        WORKER: WORKER_UNSTAMPED,
        assigned_uri(THREADS.source_id, "conv-2"): WORKER_UNSTAMPED,
        assigned_uri(MAIL.source_id, "msg-1"): {"source_kind": "mcp", "source_name": "mail"},
    }
    hits = _page(monkeypatch, stored)
    await hit_documents.fill("o", hits)
    assert await hit_documents.any_rolling("o", hits) is True
    assert windows.sources == [sorted([THREADS.source_id, MAIL.source_id])]
    assert len(windows.reads) == 1 and sorted(windows.reads[0]) == ["mail", "threads"]
    assert windows.named == []
    assert [h._rolling for h in hits] == [True, True, True]


MIRROR = "acl-0123456789abcdef01234567"


@pytest.mark.asyncio
@pytest.mark.parametrize(("window", "rolls"), [(BOUNDED, True), (None, False)])
async def test_an_ask_judges_a_mirrored_copy_by_its_sources_window(
    monkeypatch: pytest.MonkeyPatch, window: Rolling | None, rolls: bool
) -> None:
    """Fails when a mirrored copy, which a mail source assigned with no `access` keeps, is
    judged by a source looked up in the mirror that stores its row: the source is
    registered in the hit's namespace, read once for the copy, and its window decides."""
    windows = _Windows(monkeypatch)
    windows.window = window
    stored = assigned_uri(THREADS.source_id, "conv-1") + mirror_uri_suffix(THREADS.source_id)
    [hit] = _page(monkeypatch, {stored: WORKER_UNSTAMPED})
    hit._stored_at = (MIRROR, stored)
    await hit_documents.fill("o", [hit])
    assert hit._unresolved == WORKER_UNSTAMPED
    assert await hit_documents.any_rolling("o", [hit]) is rolls
    assert windows.sources == [[THREADS.source_id]] and windows.reads == [["threads"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "window"),
    [("removed", BOUNDED), ("removed", None), ("name-taken", None)],
)
async def test_a_copy_whose_writer_is_not_active_is_under_the_default_window(
    monkeypatch: pytest.MonkeyPatch, held: str, window: Rolling | None
) -> None:
    """Fails when the writer of an unstamped copy at a worker-fed source's addresses is
    read among the active sources of its name, so that once another source took the name
    the copy reads as that one's, or when a removed writer found by the id decides:
    removal blanks its card, so its window reads as its declared terms alone, and the
    copy, served until it is purged, would read as no rolling source's. A copy whose
    active writer is not found is under the default window, and no window is read."""
    windows = _Windows(monkeypatch)
    windows.window = window
    if held == "removed":
        windows.registry = [dataclasses.replace(THREADS, active=False)]
    else:
        windows.registry = [dataclasses.replace(MAIL, name=THREADS.name)]
    hits = _page(monkeypatch, {WORKER: WORKER_UNSTAMPED})
    await hit_documents.fill("o", hits)
    assert await hit_documents.any_rolling("o", hits) is True
    assert windows.sources == [[THREADS.source_id]] and windows.named == []
    assert windows.reads == []


@pytest.mark.asyncio
async def test_a_source_registered_in_another_namespace_never_decides_a_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the source a copy's address names is matched by its id alone: the id's
    latest row is registered in another namespace, so it never wrote this copy and its
    window, here none, never decides and is never read. The copy is under the default
    window."""
    windows = _Windows(monkeypatch)
    windows.registry = [dataclasses.replace(THREADS, namespace="other")]
    copy = assigned_uri(THREADS.source_id, "conv-1")
    found = await source_windows.resolve_rolling("o", {copy: ("ns", copy, WORKER_UNSTAMPED)})
    assert found == {copy: Rolling(DEFAULT_DAYS, True)}
    assert windows.sources == [[THREADS.source_id]] and windows.named == []
    assert windows.reads == []


@pytest.mark.asyncio
async def test_a_removed_source_whose_card_was_blanked_leaves_its_copies_rolling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a removed mail source decides its copies' window: its card's terms bound
    its copies, and removal blanks the card and keeps the sync state with the removal's
    mark, so its window, read for real (`windows`), is that of its declared terms alone,
    none. Its copy, still served until it is purged, is under the default window, and
    neither its sync state nor its card is read for it."""
    removed = dataclasses.replace(MAIL, active=False)
    detail = {REMOVAL_MARK: {"source_id": MAIL.source_id, "at": "2030-01-01T00:00:00+00:00"}}
    card = {**catalog_store.blank_changes(), "terms_override": json.dumps(terms_json(BOUND))}
    reads: list[str] = []

    async def latest_by_id(org: str, ids: Any) -> list[KnowledgeSource]:
        return [removed] if MAIL.source_id in ids else []

    async def read_states_across(srcs: Any, **_: Any) -> dict[tuple[str, str, str], Any]:
        reads.append("states")
        return {key: {"state_value": "", "detail": json.dumps(detail)} for key in srcs}

    async def read_cards(org: str, keys: Any) -> dict[tuple[str, str, str], Any]:
        reads.append("cards")
        return {tuple(key): card for key in keys}

    monkeypatch.setattr(sources_store, "latest_by_id", latest_by_id)
    monkeypatch.setattr(sources_store, "read_states_across", read_states_across)
    monkeypatch.setattr(catalog_store, "read_cards", read_cards)
    assert await source_windows.windows([MAIL]) == {MAIL.source_id: BOUNDED}
    card.update(catalog_store.blank_changes())  # what the removal writes
    assert await source_windows.windows([removed]) == {MAIL.source_id: None}
    reads.clear()
    copy, meta = (
        assigned_uri(MAIL.source_id, "msg-1"),
        {"source_kind": "mcp", "source_name": "mail"},
    )
    found = await source_windows.resolve_rolling("o", {copy: ("ns", copy, meta)})
    assert found == {copy: Rolling(DEFAULT_DAYS, True)}
    hits = _page(monkeypatch, {copy: meta})
    await hit_documents.fill("o", hits)
    assert await hit_documents.any_rolling("o", hits) is True
    assert reads == []


def test_a_row_marks_a_drive_copy_and_leaves_a_worker_fed_one_to_its_window() -> None:
    assert marked(DRIVE_STAMPED) and marked(DRIVE_UNSTAMPED) and not marked(NOTES)
    assert not marked(WORKER_UNSTAMPED) and unresolved_at(WORKER, WORKER_UNSTAMPED)
    assert not unresolved_at(PAGE, NOTES) and not unresolved_at(DOC, DRIVE_UNSTAMPED)
    assert not unresolved_at(WORKER, {**WORKER_UNSTAMPED, "source_terms": "rolling"})
