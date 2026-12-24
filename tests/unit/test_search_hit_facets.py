"""A search hit's facet values (`fields: ["facets"]`): the one keyed read of a page's
stored addresses (`document_facets.items_facets`), their place on each hit
(`facet_reads.fill_hit_facets`, through `knowledge_search.dressed_hits`), and the hit
field that serves them. A defect these fail on: facets read for a search that does not
name them, a mirrored hit's facets read at its served address rather than its copy's, an
item with none served as absent rather than read, values served before every replica
writes them, a hit without them that still carries the key, and a `search.query` whose
knowledge hits never read them."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.api.models_knowledge import (
    KNOWLEDGE_HIT_FIELDS,
    KnowledgeSearchInput,
    _SearchHit,
)
from server.knowledge.app import (
    discussion_hits,
    facet_reads,
    hit_marks,
    item_links_write,
    knowledge_search,
)
from server.knowledge.store import document_facets
from server.memory.api.models_loom_search import SearchInput
from server.memory.app.loom_search import plan as loom_plan
from server.settings import settings
from tests.unit.ch_fake import RecordingCH


def _hit(uri: str, namespace: str = "eng") -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        namespace=namespace,
        chunk_idx=0,
        content="Checkout ticket.",
        tags=[],
        distance=0.2,
        similarity=0.8,
    )


async def test_one_keyed_read_serves_each_items_values_by_field() -> None:
    ch = RecordingCH().on(
        "FROM loom.document_facet_items",
        [
            {"namespace": "eng", "source_uri": "t/1", "field": "component", "value": "A"},
            {"namespace": "eng", "source_uri": "t/1", "field": "component", "value": "B"},
            {"namespace": "eng", "source_uri": "t/1", "field": "severity", "value": "High"},
            {"namespace": "mirror", "source_uri": "d/2#sid", "field": "component", "value": "C"},
        ],
    )
    found = await document_facets.items_facets(
        "acme",
        [("eng", "t/1"), ("mirror", "d/2#sid"), ("eng", "t/1")],
        limit=64,
        ch=ch,  # type: ignore[arg-type]
    )
    assert found == {
        ("eng", "t/1"): {"component": ["A", "B"], "severity": ["High"]},
        ("mirror", "d/2#sid"): {"component": ["C"]},
    }
    (st,) = ch.statements("FROM loom.document_facet_items")
    assert " FINAL " in st.sql and "removed = 0" in st.sql
    assert "LIMIT {n:UInt32} BY namespace, source_uri" in st.sql
    assert st.params == {
        "org": "acme",
        "nss": ["eng", "mirror"],
        "items": [("eng", "t/1"), ("mirror", "d/2#sid")],
        "n": 64,
    }


def _stub_reads(monkeypatch: pytest.MonkeyPatch, *, links_open: bool = True) -> list[Any]:
    """Every read of a dressed page stood in; returns the items each facet read asked."""
    asked: list[Any] = []

    async def unread(*_: Any, **__: Any) -> None:
        return None

    async def opened() -> bool:
        return links_open

    async def items_facets(
        org: str, items: list[tuple[str, str]], *, limit: int
    ) -> dict[tuple[str, str], dict[str, list[str]]]:
        asked.append((org, list(items), limit))
        return {("mirror", "d/2#sid"): {"component": ["C"]}}

    monkeypatch.setattr(discussion_hits, "attach_discussion", unread)
    monkeypatch.setattr(hit_marks, "read", unread)
    monkeypatch.setattr(hit_marks, "reader_rules", unread)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(document_facets, "items_facets", items_facets)
    return asked


async def _dressed(hits: list[_SearchHit], **fields: Any) -> list[_SearchHit]:
    asked = KnowledgeSearchInput(org="acme", namespace="eng", query="checkout", **fields)
    return await knowledge_search.dressed_hits(
        asked,
        hits,
        documents=True,
        lmap=None,
        read_lifecycles=False,
        proofs=None,
        keep_order=True,
        filled={},
    )


async def test_a_page_reads_its_hits_facets_only_when_fields_names_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _stub_reads(monkeypatch)
    plain, mirrored = _hit("t/1"), _hit("drive:d/2")
    mirrored._stored_at = ("mirror", "d/2#sid")
    await _dressed([plain, mirrored], fields=["facets", "title"])
    # One read of the stored addresses: a mirrored hit's copy, not its served address.
    assert asked == [
        ("acme", [("eng", "t/1"), ("mirror", "d/2#sid")], settings.knowledge_facets_per_item_max)
    ]
    assert (plain.facets, mirrored.facets) == ({}, {"component": ["C"]})
    assert plain.model_dump()["facets"] == {}
    asked.clear()
    other = _hit("t/3")
    await _dressed([other])
    await _dressed([other], fields=["title"])
    assert asked == [] and other.facets is None
    assert "facets" not in other.model_dump()


async def test_no_value_is_served_before_every_replica_writes_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _stub_reads(monkeypatch, links_open=False)
    hit = _hit("t/1")
    await facet_reads.fill_hit_facets("acme", [hit])
    assert asked == [] and hit.facets is None


def test_facets_is_a_hit_field_and_search_query_passes_it_to_its_knowledge_search() -> None:
    assert "facets" in KNOWLEDGE_HIT_FIELDS

    def asked(**fields: Any) -> list[str] | None:
        sent = SearchInput(org="acme", namespace="eng", query="checkout", **fields)
        return loom_plan.knowledge_input(sent, "this", order="relevance").fields

    assert asked(fields=["memory_key", "facets"]) == ["facets"]
    assert asked(fields=["memory_key"]) is None
    assert asked() is None
