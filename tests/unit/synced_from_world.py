"""What a search's and a read's source evidence is filled from, for unit tests: the live
documents a page of hits reads, as the store answers them (`page_row`, a worker's upload
`upload_row`, an MCP worker source's mirror row `worker_copy_row`), each namespace's sync
states (`sync_state`, `copy_state`), the reads recorded (`Reads`), and `knowledge.search`
run over the chunks its legs ranked (`search_over`)."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import hit_documents, hit_marks, synced_from
from server.knowledge.app import knowledge_search as app
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.mcp_identity import resource_digest, resource_uri
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store.documents import PageDocument
from server.observability import degradations

ORG = "acme"
SOURCE_ID = "00000000-0000-0000-0000-00000000000a"
WORKER = "sa:fleet:scout"
LINK = "https://pages.example.com/page-1"
VERIFIED = "2031-02-03T04:05:06+00:00"
WRITTEN = datetime(2031, 2, 1, 9, 0, 0)


def copy_address(document_id: str) -> str:
    return f"source-doc:{SOURCE_ID}:{document_id}"


def page_row(
    namespace: str,
    uri: str,
    title: str,
    metadata: dict[str, Any],
    actor: str = SYNC_WORKER_ACTOR,
) -> PageDocument:
    """A live document as the page's read answers it: `actor`'s row (the sync's by
    default), its link and date the text `metadata` holds under their keys ('' for none
    or another type)."""

    def held(key: str) -> str:
        return metadata[key] if isinstance(metadata.get(key), str) else ""

    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": title,
        "source_link": held("source_link"),
        "source_modified_at": held("source_modified_at"),
        "actor": actor,
        "metadata": json.dumps(metadata),
        "version": 1,
        "content_sha256": "c" * 64,
        "tags": [],
        "format": "text",
        "source_class": "imported",
        "protected_by": "",
        "revision": 1,
        "hidden_json": "",
        "hidden_visible": (),
    }


def upload_row(namespace: str, document_id: str, **metadata: Any) -> PageDocument:
    """The row the store reads for a worker's upload of the host's `document_id`."""
    return page_row(
        namespace,
        copy_address(document_id),
        f"Page {document_id}",
        {
            "source_kind": "mcp",
            "source_reader": "pages",
            "source_name": "notes",
            "source_revision": "r1",
            "source_document_id": document_id,
            "source_link": LINK,
            "source_worker_subject": WORKER,
            "ingested_from": document_id,
            "ingested_format": "markdown",
        }
        | metadata,
    )


def sync_state(**detail: Any) -> dict[str, str]:
    return {"state_value": "", "detail": json.dumps(detail)}


class Reads:
    """The reads, recorded: the documents at the asked addresses, each namespace's sync
    states, and the live sources' ids by `(namespace, name)`."""

    def __init__(
        self,
        copies: list[PageDocument],
        states: dict[str, dict[str, dict[str, str]]],
        sources: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.copies, self.states, self.sources = copies, states, sources or {}
        self.document_reads: list[tuple[str, list[tuple[str, str]]]] = []
        self.state_reads: list[tuple[str, str, list[str]]] = []
        self.source_reads: list[list[str]] = []

    async def live_sources(self, org: str, namespaces: list[str]) -> dict[tuple[str, str], str]:
        self.source_reads.append(sorted(namespaces))
        return {k: v for k, v in self.sources.items() if k[0] in namespaces}

    async def page_documents(
        self, org: str, addresses: list[tuple[str, str]]
    ) -> list[PageDocument]:
        self.document_reads.append((org, sorted(addresses)))
        return [c for c in self.copies if (c["namespace"], c["source_uri"]) in addresses]

    async def read_states(
        self, org: str, namespace: str, names: dict[str, str], **_: Any
    ) -> dict[str, dict[str, str]]:
        self.state_reads.append((org, namespace, sorted(names)))
        return {n: s for n, s in self.states.get(namespace, {}).items() if n in names}


def ranked_chunk(namespace: str, uri: str, source_class: str = "imported") -> ChunkHit:
    return ChunkHit(
        namespace,
        uri,
        0,
        f"Text of {uri}",
        [],
        0.2,
        score=0.8,
        ingested_at=WRITTEN,
        source_class=source_class,
    )


async def search_over(
    monkeypatch: pytest.MonkeyPatch,
    store: Reads,
    chunks: list[ChunkHit],
    reranker: str = "",
    **fields: Any,
) -> KnowledgeSearchOutput:
    """`knowledge.search` over `chunks` as its legs ranked them, with `store` as the
    documents and the sync states, `reranker` as the deployment's reranker; `fields` set more
    of the request."""
    by_ns: dict[str, list[ChunkHit]] = {}
    for chunk in chunks:
        by_ns.setdefault(chunk.namespace, []).append(chunk)
    embedder = SimpleNamespace(model_name="fake", embed=AsyncMock(return_value=[1.0]))
    monkeypatch.setattr(app, "get_embedder", lambda: embedder)
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: reranker)
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=list(by_ns.items())))
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    monkeypatch.setattr(hit_documents.documents, "page_documents", store.page_documents)
    monkeypatch.setattr(synced_from.store, "read_states", store.read_states)
    monkeypatch.setattr(synced_from.coverage_sources, "live_sources", store.live_sources)
    no_marks = hit_marks.ServedPage({}, {})  # no document is marked
    monkeypatch.setattr(hit_marks, "read", AsyncMock(return_value=no_marks))
    degradations.begin()
    request = app.SearchRequest(
        KnowledgeSearchInput(org=ORG, namespace="team", query="lamp", top_k=20, **fields),
        tuple(by_ns),
        (),
    )
    return (await app.run_checked_search(request, ReadPlan(ORG))).output


MIRROR = "acl-" + "1" * 24


def worker_copy_row(resource: str, **metadata: Any) -> PageDocument:
    """The mirror row an MCP worker source's copy turn writes for `resource`."""
    return page_row(
        MIRROR,
        resource_uri(SOURCE_ID, resource),
        f"Page {resource}",
        {
            "source_kind": "mcp",
            "source_name": "handbook",
            "source_revision": "r1",
            "ingested_from": resource_digest(resource),
            "ingested_format": "worker",
            "content_sha256": "c" * 64,
            "mime_type": "text/plain",
            "source_document_id": resource,
            "source_link": LINK,
        }
        | metadata,
    )


def mirrored_chunk(resource: str) -> ChunkHit:
    """A hit of `resource`'s copy as the mirror read gate serves it: in the original
    namespace at the address without its source id, the mirror row kept aside."""
    stored = resource_uri(SOURCE_ID, resource)
    chunk = ranked_chunk("team", stored.rsplit("#", 1)[0])
    return dataclasses.replace(chunk, stored_at=(MIRROR, stored))


CHECKED = "2031-09-09T09:09:09+00:00"


def copy_state(**copied: str) -> dict[str, str]:
    """A worker source's mirror sync state: when each resource's text was last read and
    matched, its access confirmed later."""
    copies = {
        resource_digest(r): {"sha": "c" * 64, "copied_at": at, "verified_at": CHECKED}
        for r, at in copied.items()
    }
    return sync_state(worker_copies=copies, verified_at=CHECKED)
