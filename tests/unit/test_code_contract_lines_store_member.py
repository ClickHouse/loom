"""The line text of a cross-repository site is read as its namespace reads its chunks.

`code.callers` and `code.impact` show the line each matched site is on, read from the
chunks that cover it. A branch that shares its repository's store holds no chunk row under
its own name, so a statement scoped by the member's namespace alone finds nothing and the
site shows no line. Both reads (`lines_naming`, `site_lines`) go through the member's view
of the store, one read per namespace.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store

ORG = "acme"
STORE = "crs-" + "c" * 24
MEMBER = "code-widgets-dev"
OWN = "code-widgets-own"


class _CH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        ns = (params or {}).get("ns", "")
        return [
            {
                "namespace": ns,
                "path": "a.py",
                "start_line": 1,
                "end_line": 9,
                "content": "x",
                "kind": "function",
            }
        ]


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def eligible(org: str, ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    repos.reset_for_tests()
    stores.reset_for_tests()
    repos.set_registry_repos([], frozenset())
    stores.set_store_rows(
        [
            {"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True},
            {
                "org": ORG,
                "namespace": MEMBER,
                "row_kind": "member",
                "repository": STORE,
                "store": STORE,
                "pinned": False,
                "active": True,
            },
        ]
    )
    yield
    repos.reset_for_tests()
    stores.reset_for_tests()


def _names_the_store(call: tuple[str, dict[str, Any]]) -> bool:
    sql, params = call
    return STORE in {str(v) for v in params.values()} or STORE in sql


async def test_the_lines_naming_a_name_are_read_through_the_store_of_a_member() -> None:
    ch = _CH()
    await CodeRepo(ch).lines_naming(ORG, MEMBER, "m", [("a.py", 3)], "route_name")  # type: ignore[arg-type]
    own = _CH()
    await CodeRepo(own).lines_naming(ORG, OWN, "m", [("a.py", 3)], "route_name")  # type: ignore[arg-type]
    assert _names_the_store(ch.calls[0])
    assert not _names_the_store(own.calls[0])


async def test_the_site_lines_are_read_once_per_namespace_through_each_ones_source() -> None:
    ch = _CH()
    rows = await CodeRepo(ch).site_lines(  # type: ignore[arg-type]
        ORG, "m", [(MEMBER, "a.py", 3), (OWN, "a.py", 4), (MEMBER, "b.py", 5)]
    )
    assert len(ch.calls) == 2
    by_ns = {call[1]["ns"]: call for call in ch.calls}
    assert _names_the_store(by_ns[MEMBER]) and not _names_the_store(by_ns[OWN])
    assert by_ns[MEMBER][1]["site_paths"] == ["a.py", "b.py"]
    assert {r["namespace"] for r in rows} == {MEMBER, OWN}
    assert [r["namespace"] for r in rows] == sorted(r["namespace"] for r in rows)


async def test_a_namespace_whose_store_cannot_be_read_yet_is_noted_not_raised() -> None:
    """With a set to note it in, the site lines of the other namespaces are returned and
    the one answering INDEXING is named in the set; without one the error stands."""
    from server.core.errors import IndexingError

    class _Unreadable(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            if (params or {}).get("ns") == MEMBER:
                raise IndexingError("the store is being read")
            return await super().query_all(sql, params)

    sites = [(MEMBER, "a.py", 3), (OWN, "a.py", 4)]
    with pytest.raises(IndexingError):
        await CodeRepo(_Unreadable()).site_lines(ORG, "m", sites)  # type: ignore[arg-type]
    unavailable: set[str] = set()
    rows = await CodeRepo(_Unreadable()).site_lines(  # type: ignore[arg-type]
        ORG, "m", sites, unavailable=unavailable
    )
    assert unavailable == {MEMBER}
    assert {r["namespace"] for r in rows} == {OWN}
