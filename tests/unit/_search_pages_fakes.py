"""Fakes for the tests of memory.search pages: search hits, the client that stores and reads
a page, and a caller's namespaces."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit


def search_hit(key: str, rank: float, ns: str = "ns", session: str = "") -> _MemorySearchHit:
    """A hit of `key` at `rank`, with the row identity and version a page checks."""
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"about {key}",
        distance=1 - rank,
        similarity=rank,
        rank_score=rank,
        namespace=ns,
        session_id=session,
        version=7,
    )
    hit._row_identity = ("writer", "user", session or "-")
    return hit


def cut_answer(*keys: str, ns: str = "n") -> MemorySearchOutput:
    """A searched answer holding a hit of each of `keys`, best first, each at the version
    its head holds."""
    hits = [search_hit(key, 1 - i / 10, ns=ns) for i, key in enumerate(keys)]
    for hit in hits:
        hit._row_version = 7
    return MemorySearchOutput(
        results=hits,
        candidates_total=len(hits),
        namespaces_searched=[ns],
        embedding_model="m",
    )


class BlobClient:
    """A client that records each insert and read, and reads `blob` for every key."""

    def __init__(self, blob: str | None = None) -> None:
        self.blob = blob
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, rows))
        self.settings = settings

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        self.queries.append((sql, params or {}))
        return {"content": self.blob} if self.blob is not None else None


class PageStore(BlobClient):
    """A store that serves each page it was given by its key."""

    def __init__(self) -> None:
        super().__init__()
        self.by_key: dict[str, str] = {}

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        await super().insert(table, rows, settings)
        self.by_key.update({row["blob_key"]: row["content"] for row in rows})

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        self.queries.append((sql, params or {}))
        content = self.by_key.get((params or {}).get("key", ""))
        return {"content": content} if content is not None else None


def callers_namespaces(monkeypatch: pytest.MonkeyPatch, mine: list[str]) -> list[str]:
    """A caller whose fan-out is `mine` now; returns the orgs each read of it was made
    for."""
    import server.auth.fanout as fanout

    reads: list[str] = []

    async def _mine(org: str, *_: object) -> fanout.Fanout:
        reads.append(org)
        return fanout.Fanout(org=org, namespaces=tuple(mine), cap=32)

    monkeypatch.setattr(fanout, "resolve_fanout", _mine)
    return reads
