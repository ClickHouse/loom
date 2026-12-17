"""A member's chunk source is the store registry's answer, never a copied flag.

`loom.code_repos.store_member` is written beside a membership switch (and by every access
write that copies the row), so it can disagree with the store registry: an access write that
read the row before an unpin and lands after it writes the older flag back. A read decided
by that copy turned a member into one that reads its own, empty partition and answered 200
with nothing. The one source of a member's read path is `loom.code_stores`
(`stores.store_of`); the column only says that a membership is expected.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.code.app.index.repo_registry import row_to_config
from server.code.domain.index import repos, stores
from server.code.domain.index.repos import RegistryUnread
from server.code.store.index import content_store
from server.core.errors import IndexingError

ORG = "acme"
STORE = "crs-" + "b" * 24
MEMBER = "code-widgets-dev"
PINNED = "code-widgets-pin"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def eligible(org: str, ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    repos.reset_for_tests()
    stores.reset_for_tests()
    yield
    repos.reset_for_tests()
    stores.reset_for_tests()


def _members(**by_ns: dict[str, Any]) -> None:
    rows: list[dict[str, Any]] = [
        {"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True}
    ]
    for ns, extra in by_ns.items():
        rows.append(
            {
                "org": ORG,
                "namespace": ns.replace("_", "-"),
                "row_kind": "member",
                "repository": STORE,
                "store": extra.get("store", STORE),
                "pinned": extra.get("pinned", False),
                "active": True,
            }
        )
    stores.set_store_rows(rows)


def _repos_rows(**marker: int) -> None:
    """The repos registry as it reads: one registry entry per namespace, with the
    `store_member` marker the row carries."""
    repos.set_registry_repos(
        [
            row_to_config(
                {
                    "org": ORG,
                    "namespace": ns.replace("_", "-"),
                    "repo": "acme/widgets",
                    "git_branch": ns,
                    "row_kind": "page",
                    "active": True,
                    "store_member": flag,
                }
            )
            for ns, flag in marker.items()
        ],
        frozenset(),
    )


async def test_a_member_whose_row_lost_its_flag_still_reads_through_its_store() -> None:
    """The lost update of an access write: the member is unpinned in the store registry
    and its repos row says 0."""
    _members(code_widgets_dev={})
    _repos_rows(code_widgets_dev=0)
    src = await content_store.chunk_source(ORG, MEMBER)
    assert src.shared and src.store == STORE
    assert repos.store_member_flag(ORG, MEMBER) is True
    assert repos.store_member_marker(ORG, MEMBER) is False


async def test_a_pinned_member_whose_row_still_says_member_reads_its_own_rows() -> None:
    _members(code_widgets_pin={"pinned": True, "store": ""})
    _repos_rows(code_widgets_pin=1)
    src = await content_store.chunk_source(ORG, PINNED)
    assert not src.shared
    assert repos.store_member_flag(ORG, PINNED) is False


async def test_a_namespace_the_registry_does_not_name_reads_its_own_rows() -> None:
    _members(code_widgets_dev={})
    _repos_rows(code_widgets_dev=1)
    assert not (await content_store.chunk_source(ORG, "code-single")).shared
    assert repos.store_member_flag(ORG, "code-single") is False


async def test_a_row_that_expects_a_membership_this_process_cannot_name_answers_indexing() -> None:
    _members()
    _repos_rows(code_widgets_dev=1)
    with pytest.raises(IndexingError):
        await content_store.chunk_source(ORG, MEMBER)


async def test_nothing_is_decided_before_the_store_registry_is_read() -> None:
    _repos_rows(code_widgets_dev=0)
    assert repos.store_member_flag(ORG, MEMBER) is None
    with pytest.raises(RegistryUnread):
        await content_store.chunk_source(ORG, MEMBER)
