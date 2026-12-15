"""`loom code backfill --phase embed --namespace <member>` embeds the member's chunks.

A member of a multi-branch repository holds no chunk rows of its own: its content sits in
the repository's store, so the phase scans the store (as the embed worker does,
`embed_recovery._chunk_namespaces`) and republishes the counts of every member the vectors
complete. A namespace that is no member scans itself, as before."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.cli import code_backfill
from server.code.domain.index import stores

STORE = "crs-" + "c" * 24


class _Repo:
    """The embed queue of the namespaces named in `pending`, one page each."""

    def __init__(self, pending: dict[str, list[dict[str, Any]]]) -> None:
        self.pending = {ns: list(rows) for ns, rows in pending.items()}
        self.asked: list[str] = []
        self.written: list[dict[str, Any]] = []
        self.republished: list[str] = []

    async def pending_embed_chunks(
        self, org: str, ns: str, *_a: Any, **_k: Any
    ) -> list[dict[str, Any]]:
        self.asked.append(ns)
        rows, self.pending[ns] = self.pending.get(ns, []), []
        return rows

    async def published_chunks_behind(self, org: str, ns: str) -> bool:
        return False

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.written.extend(rows)

    @staticmethod
    def tombstone_of(table: str, live_row: dict[str, Any]) -> dict[str, Any]:
        return dict(live_row)


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    class _Embedder:
        model_name, dim = "m", 2

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            return [[0.5, 0.5] for _ in texts]

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def read_stores(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: _Embedder())
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr("server.code.app.index.repo_registry.read_stores", read_stores)
    monkeypatch.setattr(code_backfill, "_record_manual_pass", nothing)
    monkeypatch.setattr(code_backfill, "_compact_after_bulk", nothing)
    monkeypatch.setattr(code_backfill, "connect_code_plane", nothing)
    stores.set_store_rows(
        [{"org": "o", "namespace": STORE, "row_kind": "repository", "active": True}]
        + [
            {
                "org": "o",
                "namespace": ns,
                "row_kind": "member",
                "repository": STORE,
                "store": STORE,
                "active": True,
            }
            for ns in ("main", "dev")
        ]
    )
    yield
    stores.set_store_rows([])


def _row(ns: str) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": ns,
        "chunk_id": "c1",
        "path": "a.py",
        "content": "def f(): ...",
    }


def _embed(repo: _Repo, ns: str, monkeypatch: pytest.MonkeyPatch) -> tuple[int, list[str]]:
    republished: list[str] = []

    async def republish(_repo: Any, org: str, name: str) -> None:
        republished.append(name)

    monkeypatch.setattr(code_backfill, "_republish_counts", republish)
    args = argparse.Namespace(org="o")
    return asyncio.run(code_backfill._backfill_embed(repo, "o", ns, args)), republished


def test_a_members_unembedded_store_chunks_are_embedded_through_the_members_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo({STORE: [_row(STORE)]})
    code, republished = _embed(repo, "main", monkeypatch)
    assert code == 0
    assert repo.asked[0] == STORE, "the member's rows sit in its store"
    assert [r["namespace"] for r in repo.written] == [STORE]
    assert repo.written[0]["embedding_dim"] == 2
    assert republished == ["dev", "main"], "every member the store's vectors complete"


def test_a_run_whose_rows_an_entry_lease_keeps_ends_instead_of_asking_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows the pass leaves to its next one (their member's lease is held) come back as
    the same page: the run stops at the first page that embedded nothing for that reason."""
    calls: list[int] = []

    async def held(_repo: Any, _table: str, rows: list[Any], *_a: Any, **kw: Any) -> int:
        calls.append(len(rows))
        assert len(calls) < 4, "the run asked for the same page again and again"
        kw["result"].held += 1
        return 0

    class _Again(_Repo):
        async def pending_embed_chunks(
            self, org: str, ns: str, *_a: Any, **_k: Any
        ) -> list[dict[str, Any]]:
            return [_row(ns)]

    monkeypatch.setattr("server.code.workers.embed_recovery._embed_rows", held)
    code, _ = _embed(_Again({}), "single", monkeypatch)
    assert code == 1
    assert calls == [1]


def test_a_namespace_that_is_no_member_scans_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _Repo({"single": [_row("single")]})
    code, republished = _embed(repo, "single", monkeypatch)
    assert code == 0 and repo.asked[0] == "single"
    assert [r["namespace"] for r in repo.written] == ["single"]
    assert republished == ["single"]
