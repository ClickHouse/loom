"""`context.pack` serves a knowledge passage as a search would: its use guidance follows
the code its section describes (never `not_applicable` for a tracked section, `unknown`
when the marks could not be read), a section an open mark ranks lower is led by its
stale note and moved below its fresh peers, in the rendered pack too, and that note is
worded for the caller's review verdict from rules read beside the passages' documents."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import document_rules, hit_marks
from server.knowledge.app.marks_read import ServedDocumentMarks
from server.knowledge.store.documents import PageDocument
from server.memory.api.models_context import ContextPackInput
from server.memory.app import context_pack
from server.memory.domain.use_guidance import document_guidance
from server.observability import degradations
from tests.unit._served_marks import check, mark

ORG, NS = "acme", "docs"


def _passage(uri: str, score: float = 0.0, content: str = "") -> _SearchHit:
    hit = _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content=content or f"what {uri} says",
        tags=[],
        distance=0.2,
        similarity=0.8,
        namespace=NS,
        section_path=["Auth"],
        source_class="asserted",
        score=score,
    )
    # what the pack's search answered before its marks were read
    hit.use_guidance = document_guidance("asserted")
    return hit


def _row(uri: str) -> PageDocument:
    return PageDocument(
        namespace=NS,
        source_uri=uri,
        title="",
        source_link="",
        source_modified_at="",
        actor="human:dana",
        metadata="{}",
        version=1,
        content_sha256="sha",
        tags=[],
        format="",
        source_class="asserted",
        protected_by="",
    )


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> None:
    """`doc://stale`'s section `Auth` holds a demoting code mark; no other document one."""

    async def rows(_org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        return [_row(uri) for _ns, uri in keys]

    async def read(_org: str, _hits: Any, *, op: str) -> hit_marks.ServedPage:
        key = (NS, "doc://stale")
        doc = ServedDocumentMarks(key, None, (mark(),), (), {"r1": check()})
        return hit_marks.ServedPage({key: doc}, {"r1": "widgets"})

    monkeypatch.setattr(hit_marks, "page_rows", rows)
    monkeypatch.setattr(hit_marks, "read", read)


def _pack(passages: list[_SearchHit], knowledge_tokens: int | None = None) -> str:
    budgets = {} if knowledge_tokens is None else {"knowledge": knowledge_tokens}
    st = context_pack._PackState(
        ContextPackInput(org=ORG, namespace=NS, agent="a", section_token_budgets=budgets), {}
    )
    context_pack._put_knowledge(st, passages)
    return st.sections["knowledge"]


async def _served(*passages: _SearchHit) -> list[_SearchHit]:
    return await hit_marks.mark_passages(ORG, list(passages), op="context.pack")


async def test_a_marked_section_reaches_the_pack_with_its_note_and_guidance(marked: None) -> None:
    served = await _served(_passage("doc://stale"), _passage("doc://fresh"))
    assert [h.source_uri for h in served] == ["doc://fresh", "doc://stale"]
    fresh, stale = served
    assert fresh.use_guidance is not None and fresh.use_guidance.freshness.code == "not_applicable"
    assert stale.use_guidance is not None and stale.use_guidance.freshness.code == "changed"
    assert stale.use_guidance.next_step == "recheck_source"

    text = _pack(served)
    # the note leads the passage: the line under it holds the text
    assert stale.stale_note.strip() + "\n  what doc://stale says" in text
    assert "what doc://fresh says" in text and text.count("code_state=changed") == 1


async def test_a_stale_passage_prints_after_its_fresh_peers_and_is_cut_first(marked: None) -> None:
    """Fails when the pack orders passages by their search score: the stale one, ranked
    first by the search, would print first and keep its place under a tight budget."""
    long = "x" * 80
    served = await _served(
        _passage("doc://stale", 0.9, f"stale {long}"),
        _passage("doc://fresh-a", 0.8, f"fresh-a {long}"),
        _passage("doc://fresh-b", 0.7, f"fresh-b {long}"),
    )
    text = _pack(served)
    assert text.index("fresh-a") < text.index("fresh-b") < text.index("stale x")
    tight = _pack(served, knowledge_tokens=80)  # room for two passages
    assert "fresh-a" in tight and "fresh-b" in tight and "stale x" not in tight


@pytest.mark.review_rules
async def test_an_agents_passages_are_judged_by_rules_read_beside_their_documents(
    marked: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rules read starts with the documents and marks reads, not after them: the
    documents read here answers only once the rules read has started. A namespace whose
    every document is protected words an agent's note for a protected document."""
    started = asyncio.Event()

    async def rules(_org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        started.set()
        every = {"prefix": "", "set_by": "human:ada", "set_at": datetime(2026, 1, 2)}
        return {ns: {"protected_prefixes": [every], "document_review": "off"} for ns in namespaces}

    async def rows(_org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        await asyncio.wait_for(started.wait(), 1)
        return [_row(uri) for _ns, uri in keys]

    monkeypatch.setattr(document_rules.document_rules, "read", rules)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "process:ci-bot")
    monkeypatch.setattr(hit_marks, "page_rows", rows)
    [stale] = await _served(_passage("doc://stale"))
    assert "protected: tell the user what should change" in stale.stale_note


async def test_a_failed_marks_read_serves_the_pack_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse is away")

    monkeypatch.setattr(hit_marks, "page_rows", fails)
    degradations.begin()
    served = await _served(_passage("doc://a"))
    assert served[0].use_guidance is not None
    assert served[0].use_guidance.freshness.code == "unknown"
    # the note names the op that served the passages
    assert "context.pack: marks_unread (ConnectionError)" in degradations.current()


async def test_a_pack_names_who_said_its_passages_from_the_rows_its_marks_read(
    marked: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pack's passages read their documents again for their speakers, or
    when the marks' document read does not hand its rows to the attach: each pack path
    (`current()`, `_fallback()`) marks its passages through `mark_passages`."""
    from server.knowledge.app import discussion_hits

    attached: list[tuple[list[str], list[tuple[str, str]], bool]] = []

    async def attach(
        org: str, hits: Any, *, include_turns: bool, narrow: bool = False, rows: Any = None
    ) -> None:
        attached.append(([h.source_uri for h in hits], sorted(rows), include_turns))

    monkeypatch.setattr(discussion_hits, "attach_discussion", attach)
    await _served(_passage("doc://a"), _passage("doc://b"))
    assert attached == [(["doc://a", "doc://b"], [(NS, "doc://a"), (NS, "doc://b")], False)]
