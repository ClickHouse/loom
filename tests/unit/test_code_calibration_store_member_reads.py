"""`code.calibrate` and the stub scans read a member's chunks as every other chunk read does
(`CodeRepoBase.chunk_query_all`, `content_store.chunk_source`): a plain member of a
repository's store through its member rows, any namespace with rows of its own unchanged.

A plain member holds no chunk row of its own, so a statement scoped by its own namespace
alone reads nothing: `calibration_units` and `calibration_pool` found no probes (the
namespace was calibrated from the fixed corpus and that row served ahead of the
repository's), and `pending_embed_chunks` found no stub (a worker published counts over
stubs the store still holds)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.repo_registry import row_to_config
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store
from server.core.errors import IndexingError

ORG = "o"
STORE = "crs-" + "d" * 24
PLAIN, PINNED, OWN_CONTENT, SINGLE = "code-w-b1", "code-w-trunk", "code-w-b2", "code-gadgets"
CHUNK_ID = uuid.UUID(int=7)


class _Client:
    """Records every statement; answers the symbol read with one documented function and
    the stub scan's candidate read with one key, so each later statement is sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        if "FROM loom.code_symbols" in sql:
            return [{"symbol_id": "s1", "name": "f", "doc": "Does f."}]
        if "GROUP BY path, chunk_id" in sql:
            return [{"path": "a.py", "chunk_id": CHUNK_ID}]
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sent.append((sql, dict(params or {})))
        return None

    def chunk_statements(self) -> list[tuple[str, dict[str, Any]]]:
        return [s for s in self.sent if "loom.code_chunks" in s[0]]


def _entry(ns: str, **extra: Any) -> Any:
    return row_to_config(
        {
            "org": ORG,
            "namespace": ns,
            "repo": "acme/widgets",
            "git_branch": "main",
            "row_kind": "page",
            "active": True,
            **extra,
        }
    )


@pytest.fixture(autouse=True)
def _world() -> Iterator[None]:
    repos.set_registry_repos(
        [
            _entry(PLAIN, store_member=1),
            _entry(PINNED, store_member=1),
            _entry(OWN_CONTENT, store_member=1),
            _entry(SINGLE),
        ],
        frozenset(),
    )

    def member(ns: str, *, store: str, pinned: int = 0) -> dict[str, Any]:
        return {
            "org": ORG,
            "namespace": ns,
            "row_kind": "member",
            "repository": STORE,
            "store": store,
            "pinned": pinned,
            "active": True,
        }

    stores.set_store_rows(
        [
            {"org": ORG, "namespace": STORE, "row_kind": "repository", "store": STORE},
            member(PLAIN, store=STORE),
            member(PINNED, store="", pinned=1),
            member(OWN_CONTENT, store=""),
        ]
    )
    previous = content_store.use_eligibility(AsyncMock(return_value=True))
    yield
    content_store.use_eligibility(previous)
    stores.reset_for_tests()
    repos.reset_for_tests()


async def _read(ns: str, reader: str) -> _Client:
    client = _Client()
    repo = CodeRepo(client)  # type: ignore[arg-type]
    if reader == "units":
        await repo.calibration_units(ORG, ns, "m", limit=5)
    elif reader == "pool":
        await repo.calibration_pool(ORG, ns, "m", limit=5)
    elif reader == "pending":
        await repo.pending_embed_chunks(ORG, ns, "m", 3, 10)
    else:
        raise AssertionError(reader)
    return client


READERS = ["units", "pool", "pending"]


@pytest.mark.parametrize("reader", READERS)
async def test_a_plain_member_is_read_through_its_member_rows(reader: str) -> None:
    client = await _read(PLAIN, reader)
    statements = client.chunk_statements()
    assert statements, "the reader sent a chunk statement"
    for sql, params in statements:
        assert "loom.code_chunk_members" in sql, sql
        assert params[content_store.STORE_PARAM] == STORE
        assert params[content_store.MEMBER_PARAM] == PLAIN


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("ns", [PINNED, OWN_CONTENT, SINGLE])
async def test_a_namespace_with_rows_of_its_own_reads_today_s_statement(
    ns: str, reader: str
) -> None:
    client = await _read(ns, reader)
    statements = client.chunk_statements()
    assert statements
    for sql, params in statements:
        assert "code_chunk_members" not in sql and " JOIN " not in sql.upper()
        assert content_store.STORE_PARAM not in params


@pytest.mark.parametrize("reader", READERS)
async def test_a_member_an_outside_grant_reaches_is_refused_not_read_as_empty(
    reader: str,
) -> None:
    content_store.use_eligibility(AsyncMock(return_value=False))
    with pytest.raises(IndexingError):
        await _read(PLAIN, reader)
