"""A world for memory.import_evidence: a target that keeps the rows inserted into it by
table and answers that no deletion refuses a text, an embedder that answers `VECTOR` for
each text, a blacklist that refuses a text holding `SECRET`, a caller whose runs read
nothing, so its chunks take no label (`test_import_evidence_label.py` computes one), and a
fleet whose every replica erases and names an import's labelled chunks with no user
(`label_scope.IMPORT_CHUNKS_MIGRATION`); any other mark reads as it would.

    from tests.unit.evidence_import_world import wired as wired  # the fixture

    async def test_x(wired: tuple[ImportCH, list[str]]) -> None:
        ch, hits = wired
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances, label_scope
from server.memory.domain.labels import LabelSet

SECRET = "sk-live-canary"
VECTOR = [0.1, 0.2, 0.3]


class Embedder:
    model_name = "fake-embed"
    dim = 3

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.seen.extend(texts)
        return [list(VECTOR) for _ in texts]


class ImportCH:
    def __init__(self) -> None:
        self.inserts: dict[str, list[dict[str, Any]]] = {}

    async def query_all(self, sql, params=None):
        if "memory_refusals" in sql:
            return []
        raise AssertionError(sql)

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.setdefault(table, []).extend(rows)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> tuple[ImportCH, list[str]]:
    from server import embedding
    from server.memory.app import blacklist_guard as blacklist
    from server.memory.app import evidence_transfer as mod
    from tests.unit.memory_store import seed_summary_sources

    seed_summary_sources(
        monkeypatch,
        [
            {
                "org": "acme",
                "namespace": "ns",
                "agent": "a",
                "user_id": "-",
                "session_id": "s1",
                "summary_text": "a parade happened",
            }
        ],
    )
    ch = ImportCH()
    hits: list[str] = []

    async def _find_match(*, org: str, namespace: str, value: str, policy=None) -> Any:
        if SECRET in value:
            return SimpleNamespace(pattern_id="p-1", scope="namespace", reason="secret")
        if "too long to check" in value:  # what the regex budget answers past it
            return SimpleNamespace(pattern_id="", scope="namespace", reason="too long")
        return None

    async def _note_hit(pattern_id: str, **_: str) -> None:
        hits.append(pattern_id)

    async def _read_nothing(input: Any, chunks: Any, user: str | None) -> Any:
        return LabelSet((), (), "bot", "agent", declaration="implicit"), user

    real = instances.fleet_at_cached

    async def _fleet_at_cached(migration: int) -> bool:
        return migration == label_scope.IMPORT_CHUNKS_MIGRATION or await real(migration)

    monkeypatch.setattr(instances, "fleet_at_cached", _fleet_at_cached)
    monkeypatch.setattr(mod, "get_client", lambda: ch)
    monkeypatch.setattr(mod, "_chunk_label", _read_nothing)
    monkeypatch.setattr(embedding, "get_embedder", lambda: Embedder())
    monkeypatch.setattr(blacklist, "find_match", _find_match)
    monkeypatch.setattr(blacklist, "note_hit", _note_hit)
    return ch, hits
