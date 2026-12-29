"""memory.ask over a knowledge passage that may be a copy of a rolling source keeps nothing
derived from it past the request: its model calls neither read nor write the response
cache, and its answer stores no precedent. A Drive copy, stamped or written before the
stamp existed, a copy at a worker-fed source's addresses, stamped or not, and a passage
whose document row is not read count as such a copy; the same ask over another
document's passage is cached and kept as before."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import hit_documents
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.rolling import may_be_rolling_at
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
# A worker-fed source's copy written before its terms bound its copies: no stamp, and a
# kind that is not rolling.
WORKER = assigned_uri("7d9c1b0e-4f3a-4c2d-9e8b-1a2b3c4d5e6f", "conv-1")
WORKER_UNSTAMPED = {"source_kind": "mcp", "source_name": "threads"}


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
    reads (None: no row), and the response cache, which the ask uses."""
    state: dict[str, Any] = {"uri": DOC, "metadata": DRIVE_STAMPED, "cache": _Cache()}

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
async def test_an_ask_over_an_unstamped_worker_fed_copy_keeps_nothing_past_the_request(
    prec_env: Any, passage: dict[str, Any]
) -> None:
    """Fails when the passage's rolling check reads the copy's stamp and kind alone: a
    worker-fed source rolls by its terms, and its copy written before they bound its
    copies, or by an earlier build, carries neither."""
    passage["uri"], passage["metadata"] = WORKER, WORKER_UNSTAMPED
    out = await _ask()
    await settle()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 1
    assert passage["cache"].reads == 0 and passage["cache"].rows == {}
    assert prec_env.inserts == []


@pytest.mark.asyncio
async def test_a_search_page_marks_each_hit_that_may_be_a_rolling_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the page's documents read marks a hit as no rolling copy (`_rolling`,
    which `any_rolling` then reads with no second read) by the copy's stamp and kind
    alone: an unstamped copy at a worker-fed source's addresses is marked like a Drive
    copy, and an ordinary page is not."""
    stored = {DOC: DRIVE_UNSTAMPED, WORKER: WORKER_UNSTAMPED, PAGE: NOTES}

    class _Shown:
        def hides_address(self, *_a: Any, **_k: Any) -> bool:
            return False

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
    hits = [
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
    await hit_documents.fill("o", hits)
    assert {h.source_uri: h._rolling for h in hits} == {DOC: True, WORKER: True, PAGE: False}
    assert await hit_documents.any_rolling("o", hits[2:]) is False


def test_a_drive_or_worker_fed_copy_may_be_rolling_and_a_page_may_not() -> None:
    assert may_be_rolling_at(DOC, DRIVE_STAMPED) and may_be_rolling_at(DOC, DRIVE_UNSTAMPED)
    assert may_be_rolling_at(WORKER, WORKER_UNSTAMPED)
    assert not may_be_rolling_at(PAGE, NOTES)
