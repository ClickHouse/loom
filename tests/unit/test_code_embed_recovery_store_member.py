"""Embed recovery asks a repository's store, not a plain member's empty own partition,
whether stubs remain before it republishes the member's counts and coverage."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.repo_registry import row_to_config
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store
from server.code.workers import embed_recovery

ORG = "o"
STORE = "crs-" + "e" * 24
PLAIN = "code-w-b1"
CHUNK_ID = uuid.UUID(int=9)


class _StoreClient:
    """A store holding one stub that the plain member names. The member's own partition
    is empty: a statement answers the stub only when it reads through the store."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        params = dict(params or {})
        self.sent.append((sql, params))
        if "loom.code_chunks" not in sql or content_store.STORE_PARAM not in params:
            return []
        if "GROUP BY path, chunk_id" in sql:
            return [{"path": "a.py", "chunk_id": CHUNK_ID}]
        return [{"path": "a.py", "chunk_id": CHUNK_ID, "created_at": 1, "embedding_dim": 0}]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return None


@pytest.fixture
def _members() -> Iterator[None]:
    repos.set_registry_repos(
        [
            row_to_config(
                {
                    "org": ORG,
                    "namespace": PLAIN,
                    "repo": "acme/widgets",
                    "git_branch": "main",
                    "row_kind": "page",
                    "active": True,
                    "store_member": 1,
                }
            )
        ],
        frozenset(),
    )
    stores.set_store_rows(
        [
            {"org": ORG, "namespace": STORE, "row_kind": "repository", "store": STORE},
            {
                "org": ORG,
                "namespace": PLAIN,
                "row_kind": "member",
                "repository": STORE,
                "store": STORE,
                "pinned": 0,
                "active": True,
            },
        ]
    )
    previous = content_store.use_eligibility(AsyncMock(return_value=True))
    yield
    content_store.use_eligibility(previous)
    stores.reset_for_tests()
    repos.reset_for_tests()


@pytest.mark.usefixtures("_members")
async def test_a_plain_member_with_stubs_in_its_store_is_not_republished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The member's own partition holds nothing, so asking it said "no stub left" and the
    counts and coverage were published over the store's stubs, and the member struck from
    the unpublished set."""
    repo = CodeRepo(_StoreClient())  # type: ignore[arg-type]
    repo.refresh_coverage = AsyncMock()  # type: ignore[method-assign]
    repo.refresh_table_counts = AsyncMock()  # type: ignore[method-assign]
    monkeypatch.setattr(embed_recovery, "_unpublished", {(ORG, PLAIN)})
    result = embed_recovery.CodeEmbedRecoveryResult()

    await embed_recovery._republish(repo, {(ORG, PLAIN)}, _Embedder(), 3, result, [])

    repo.refresh_coverage.assert_not_awaited()
    repo.refresh_table_counts.assert_not_awaited()
    assert embed_recovery._unpublished == {(ORG, PLAIN)}
    assert result.errors == []


class _Embedder:
    model_name = "m"
