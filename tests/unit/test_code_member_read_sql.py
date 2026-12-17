"""How a namespace's chunk statements are read (`CodeRepoBase.chunk_query_all`,
`content_store.chunk_source`): a plain member of a repository's store reads the store's
partition through its member table; a pinned member, a member with content of its own and a
namespace no store holds read their own rows with today's statement, no join and no store
parameter."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.repo_registry import row_to_config
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store

ORG = "o"
STORE = "crs-" + "c" * 24
PLAIN, PINNED, OWN_CONTENT, SINGLE = "code-w-b1", "code-w-trunk", "code-w-b2", "code-gadgets"


class _Client:
    """Records every statement; answers no rows."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.sent.append((sql, dict(params or {})))
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sent.append((sql, dict(params or {})))
        return None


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


async def _sent(ns: str, reader: str) -> tuple[str, dict[str, Any]]:
    client = _Client()
    repo = CodeRepo(client)  # type: ignore[arg-type]
    if reader == "innermost":
        await repo.innermost_chunk_at(ORG, ns, "a.py", 3)
    elif reader == "span":
        await repo.chunk_line_span(ORG, ns, "a.py", 1, 9)
    elif reader == "grep":
        await repo.grep_chunks(ORG, ns, "needle", limit=5)
    else:
        raise AssertionError(reader)
    [(sql, params)] = [s for s in client.sent if re.search(r"loom\.code_chunks\b", s[0])]
    return sql, params


@pytest.mark.parametrize("reader", ["innermost", "span"])
@pytest.mark.parametrize("ns", [PINNED, OWN_CONTENT, SINGLE])
async def test_a_namespace_with_rows_of_its_own_reads_today_s_statement(
    ns: str, reader: str
) -> None:
    sql, params = await _sent(ns, reader)
    assert "code_chunk_members" not in sql and " JOIN " not in sql.upper()
    assert "namespace = {ns:String}" in sql
    assert content_store.STORE_PARAM not in params and content_store.MEMBER_PARAM not in params


@pytest.mark.parametrize("reader", ["innermost", "span"])
async def test_a_plain_member_reads_the_store_through_its_member_rows(reader: str) -> None:
    sql, params = await _sent(PLAIN, reader)
    assert "loom.code_chunk_members" in sql
    assert params[content_store.STORE_PARAM] == STORE
    assert params[content_store.MEMBER_PARAM] == PLAIN


async def test_a_pinned_member_s_grep_scan_has_no_join_and_a_plain_member_s_none_either() -> None:
    """The line scan: a pinned member's statement is the namespace's own; a plain member's
    scans the store's partition filtered to the chunk ids it names, with no join (its lines
    come from its member rows, read beside the scan)."""
    sql, params = await _sent(PINNED, "grep")
    assert "code_chunk_members" not in sql and content_store.STORE_PARAM not in params
    sql, params = await _sent(PLAIN, "grep")
    assert " JOIN " not in sql.upper()
    assert "chunk_id IN" in sql and params[content_store.STORE_PARAM] == STORE
