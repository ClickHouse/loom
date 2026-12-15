"""A pinned member of a code store keeps a plain namespace: it reads its own chunk rows
with today's statements, whatever else the store holds, and a namespace that is no
flagged member reads plain without waiting for the store registry
(server/code/domain/index/stores.py, server/code/store/index/content_store.py)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.code.app.index.repo_registry import row_to_config
from server.code.domain.index import repos, stores
from server.code.domain.index.repos import RegistryUnread
from server.code.domain.search_scope import build_scope
from server.code.store.index import CodeRepo, content_store

ORG = "acme"
STORE = "crs-" + "b" * 24
PINNED = "code-widgets"


def _rows(pinned: tuple[str, ...], others: int, pinned_store: str = "") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True}
    ]
    rows += [
        {
            "org": ORG,
            "namespace": ns,
            "row_kind": "member",
            "repository": STORE,
            "store": pinned_store,
            "pinned": 1,
            "active": True,
        }
        for ns in pinned
    ]
    rows += [
        {
            "org": ORG,
            "namespace": f"code-widgets-b{i}",
            "row_kind": "member",
            "repository": STORE,
            "store": STORE,
            "active": True,
        }
        for i in range(others)
    ]
    return rows


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    stores.reset_for_tests()
    repos.reset_for_tests()
    yield
    stores.reset_for_tests()
    repos.reset_for_tests()


def test_a_pinned_member_reads_no_store_but_belongs_to_one() -> None:
    stores.set_store_rows(_rows((PINNED,), 1))
    m = stores.member(ORG, PINNED)
    assert m is not None and m.pinned
    assert stores.store_of(ORG, PINNED) == ""
    assert stores.membership(ORG, PINNED) == STORE
    assert stores.store_of(ORG, "code-widgets-b0") == STORE
    assert stores.membership(ORG, "code-widgets-b0") == STORE
    assert stores.membership(ORG, "elsewhere") == ""
    assert stores.is_pinned(ORG, PINNED) and not stores.is_pinned(ORG, "code-widgets-b0")
    # a pinned member does not read through the store, so the store does not list it
    assert stores.members_of(ORG, STORE) == ["code-widgets-b0"]


def test_the_membership_answer_waits_for_the_registry_and_is_pinned_says_not_yet() -> None:
    with pytest.raises(RegistryUnread):
        stores.membership(ORG, PINNED)
    assert stores.is_pinned(ORG, PINNED) is False


def test_a_namespace_no_store_holds_is_a_pinned_branch_and_only_a_joined_member_is_not() -> None:
    stores.set_store_rows(_rows((PINNED,), 1))
    assert stores.pinned_branch(ORG, "elsewhere") is True
    assert stores.pinned_branch(ORG, PINNED) is True
    assert stores.pinned_branch(ORG, "code-widgets-b0") is False
    # a member with content of its own reads plain too
    stores.set_store_rows(
        [
            {"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True},
            {
                "org": ORG,
                "namespace": "code-own",
                "row_kind": "member",
                "repository": STORE,
                "store": "",
                "active": True,
            },
        ]
    )
    assert stores.pinned_branch(ORG, "code-own") is True


def test_the_pinned_display_says_not_yet_before_the_registry_is_read() -> None:
    assert stores.pinned_branch(ORG, "elsewhere") is False


class _Recorder:
    """Records every statement a repository read sends, with its parameters."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((sql, dict(params or {})))
        return {"n": 0}


async def _statements(ns: str) -> list[tuple[str, dict[str, Any]]]:
    """The statements of search (vector, lexical, identifier probe, scope count), grep and
    read for `ns`."""
    ch = _Recorder()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    scope = build_scope(pattern="parseQuotaKey", path_globs=["src/**"], langs=["cpp"])
    await repo.lexical_search_chunks(ORG, ns, "m", ["quota"], [1.5], scope=scope)
    await repo.vector_search_chunks(ORG, ns, "m", [0.1, 0.2, 0.3], scope=scope)
    await repo.literal_function_chunks(ORG, ns, "m", ["parseQuotaKey"], per_literal=3)
    await repo.scope_file_count(ORG, ns, "m", scope)
    await repo.grep_chunks(ORG, ns, "needle", scope=scope)
    await repo.grep_files(ORG, ns, "needle", regex=True, scope=scope)
    await repo.live_chunks_for_path(ORG, ns, "src/a.cpp", "m")
    return ch.calls


@pytest.mark.parametrize("pinned_store", ["", STORE], ids=["row-names-no-store", "row-names-store"])
@pytest.mark.parametrize("others", [0, 1, 4])
async def test_a_pinned_member_renders_the_statements_of_a_plain_namespace(
    others: int, pinned_store: str
) -> None:
    eligibility_calls: list[tuple[str, str]] = []

    async def eligible(org: str, ns: str) -> bool:
        eligibility_calls.append((org, ns))
        return True

    content_store.use_eligibility(eligible)
    stores.set_store_rows([])
    plain = await _statements(PINNED)
    assert plain and not any("code_chunk_members" in sql for sql, _ in plain)
    stores.set_store_rows(_rows((PINNED,), others, pinned_store))
    assert await _statements(PINNED) == plain
    assert eligibility_calls == [], "a pinned member's read asks no eligibility question"
    src = await content_store.chunk_source(ORG, PINNED)
    assert not src.shared and src.params() == {}


def _registered(namespace: str, **extra: Any) -> None:
    row = {
        "org": ORG,
        "namespace": namespace,
        "repo": "acme/widgets",
        "git_branch": "main",
        "row_kind": "page",
        "active": True,
        **extra,
    }
    repos.set_registry_repos([row_to_config(row)], frozenset())


async def test_a_read_waits_for_the_store_registry_whatever_its_row_says() -> None:
    """The store registry is the one source of a member's read path: a row that says the
    namespace is no member does not let its read go ahead before that registry is read."""
    _registered(PINNED)
    assert stores.stores_unread()
    with pytest.raises(RegistryUnread):
        await content_store.chunk_source(ORG, PINNED)


async def test_a_flagged_member_waits_for_the_store_registry() -> None:
    _registered("code-widgets-b0", store_member=1)
    with pytest.raises(RegistryUnread):
        await content_store.chunk_source(ORG, "code-widgets-b0")
    stores.set_store_rows(_rows((), 1))

    async def eligible(org: str, ns: str) -> bool:
        return True

    content_store.use_eligibility(eligible)
    assert (await content_store.chunk_source(ORG, "code-widgets-b0")).shared


async def test_the_registry_read_is_retried_at_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import repo_registry

    attempts: list[int] = []

    async def read(ch: Any = None) -> bool:
        attempts.append(1)
        return len(attempts) >= 3

    monkeypatch.setattr(repo_registry, "read_registry", read)

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(repo_registry.asyncio, "sleep", no_sleep)
    assert await repo_registry.read_registry_at_boot() is True
    assert len(attempts) == 3
