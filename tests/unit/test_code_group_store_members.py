"""A repository group's plain members, read through their repository's store.

`groups.authorize` asks every member for publication once the caller reads them all
(`common.require_published`). A plain member is published when its own `git_head` is set:
a sibling of its store that is still building refuses a group that names the sibling, and
leaves a group of the member alone, whose rows it reads through the store.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from server.code.app import common, groups
from server.code.domain.index import repos, stores
from server.code.domain.repo_groups import GroupRecord
from server.core.errors import BackendUnavailableError

ORG = "o"
STORE = "crs-" + "d" * 24
MAIN = "code-main"
FEAT = "code-feat"
PUBLISHED = {"git_head": {"value": "a" * 40}}


class _Repo:
    def __init__(self, by_ns: dict[str, dict[str, Any]]) -> None:
        self.by_ns = by_ns

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        have = self.by_ns.get(ns, {})
        return {k: str(have[k].get("value") or "") for k in keys if k in have}

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[Any, dict[str, Any]]:
        return {(o, n): self.by_ns.get(n, {}) for o, n in pairs}

    async def state_versions(
        self, pairs: list[tuple[str, str]], keys: list[str]
    ) -> dict[tuple[str, str], dict[str, tuple[str, int]]]:
        return {
            pair: {
                k: (str(self.by_ns.get(pair[1], {}).get(k, {}).get("value") or ""), 0)
                for k in keys
                if k in self.by_ns.get(pair[1], {})
            }
            for pair in pairs
        }


@pytest.fixture(autouse=True)
def _stores() -> Iterator[None]:
    repos.reset_for_tests()
    stores.reset_for_tests()
    repos.set_registry_repos([], frozenset())
    rows: list[dict[str, Any]] = [
        {"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True}
    ]
    for ns in (MAIN, FEAT):
        rows.append(
            {
                "org": ORG,
                "namespace": ns,
                "row_kind": "member",
                "repository": STORE,
                "store": STORE,
                "pinned": False,
                "active": True,
            }
        )
    stores.set_store_rows(rows)
    yield
    repos.reset_for_tests()
    stores.reset_for_tests()


def _world(
    monkeypatch: pytest.MonkeyPatch, by_ns: dict[str, dict[str, Any]], *members: str
) -> None:
    store = __import__("server.code.store.index", fromlist=["CodeRepo"])
    monkeypatch.setattr(store, "CodeRepo", lambda: _Repo(by_ns))
    at = datetime(2026, 1, 1)
    record = GroupRecord(
        org=ORG,
        repo_group="g",
        members=members,
        description="",
        created_at=at,
        updated_at=at,
        is_deleted=False,
        version=1,
    )

    async def org_groups(org: str) -> tuple[Any, ...]:
        return (record,)

    async def listing_gates(auth: Any, org: str, namespaces: Any = None) -> dict[str, Any]:
        return {ns: True for ns in namespaces}

    from server.code.app import repos as code_repos

    monkeypatch.setattr(groups, "org_groups", org_groups)
    monkeypatch.setattr(code_repos, "listing_gates", listing_gates)


@pytest.mark.seeding_read
async def test_a_group_of_published_plain_members_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {MAIN: PUBLISHED, FEAT: PUBLISHED}, MAIN, FEAT)
    assert await groups.authorize(ORG, "g", op="code.search") == [MAIN, FEAT]


@pytest.mark.seeding_read
async def test_a_group_naming_a_sibling_whose_first_index_is_not_complete_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {MAIN: PUBLISHED}, MAIN, FEAT)
    with pytest.raises(BackendUnavailableError, match=FEAT):
        await groups.authorize(ORG, "g", op="code.search")


@pytest.mark.seeding_read
async def test_a_group_of_a_published_member_ignores_a_sibling_still_building(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sibling shares the member's store and is not in the group: the member's own
    `git_head` is the publication the group read asks for."""
    _world(monkeypatch, {MAIN: PUBLISHED}, MAIN)
    assert await groups.authorize(ORG, "g", op="code.search") == [MAIN]
    assert await common.seeding_each([(ORG, FEAT)]) == [(ORG, FEAT)]


@pytest.mark.seeding_read
async def test_a_group_with_a_member_whose_store_this_process_cannot_name_answers_indexing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The member is flagged a store's member and the registry this process read holds no
    store for it: a chunk read through the group answers INDEXING, as one naming the
    namespaces does, and a read that opens no chunk is as before."""
    from server.code.app.index.repo_registry import row_to_config
    from server.core.errors import IndexingError

    stores.set_store_rows([])
    repos.set_registry_repos(
        [
            row_to_config(
                {
                    "org": ORG,
                    "namespace": MAIN,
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
    _world(monkeypatch, {MAIN: PUBLISHED}, MAIN)
    with pytest.raises(IndexingError):
        await groups.authorize(ORG, "g", op="code.search")
    assert await groups.authorize(ORG, "g", op="code.repos") == [MAIN]


def _gate_inputs() -> tuple[Any, Any, Any]:
    from types import SimpleNamespace

    op = SimpleNamespace(name="code.search", read_only=True)
    plain = SimpleNamespace(repo_group="", namespace=MAIN, namespaces=[], org=ORG)
    grouped = SimpleNamespace(repo_group="g", namespace=MAIN, namespaces=[], org=ORG)
    return op, plain, grouped


@pytest.mark.seeding_read
async def test_the_gate_leaves_a_grouped_call_to_the_group_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The transport gate checks no publication for a call that names a `repo_group`, the
    namespace it names included: `groups.authorize` asks it of every member once the caller
    reads them all. A member that shares its store and has no `git_head` yet is refused by the
    gate when the call names it alone, and by the group authorization when a group does."""
    from server.transport import gates

    _world(monkeypatch, {}, MAIN)
    op, plain, grouped = _gate_inputs()
    with pytest.raises(BackendUnavailableError, match=MAIN):
        await gates.refuse_unpublished(op, plain)
    await gates.refuse_unpublished(op, grouped)
    with pytest.raises(BackendUnavailableError, match=MAIN):
        await groups.authorize(ORG, "g", op="code.search")


@pytest.mark.seeding_read
async def test_a_grouped_read_of_a_member_with_no_store_answers_indexing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store member this process cannot name, with no `git_head`: the gate passes the
    grouped call and the group authorization answers INDEXING (`refuse_store_member_reads`,
    ahead of the publication check)."""
    from server.code.app.index.repo_registry import row_to_config
    from server.core.errors import IndexingError
    from server.transport import gates

    stores.set_store_rows([])
    repos.set_registry_repos(
        [
            row_to_config(
                {
                    "org": ORG,
                    "namespace": MAIN,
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
    _world(monkeypatch, {}, MAIN)
    op, _, grouped = _gate_inputs()
    await gates.refuse_unpublished(op, grouped)
    with pytest.raises(IndexingError):
        await groups.authorize(ORG, "g", op="code.search")
