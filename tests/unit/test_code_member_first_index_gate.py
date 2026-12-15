"""A plain member of a repository's store is read only once its first index is published:
`transport.gates.refuse_unpublished` is the one gate for a namespace that holds rows not yet
published, and `common.seeding` is its predicate. A pinned member, a member with content of
its own and a namespace no store holds read as before (`server/code/app/common.py`)."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import common
from server.code.app.index.repo_registry import row_to_config
from server.code.domain.index import repos, stores
from server.code.domain.repo_groups import named_group
from server.core.errors import BackendUnavailableError
from server.transport import gates

# The member clause of the gate is part of the real read (`common.seeding_each`), which the
# suite's autouse stub answers empty unless a test is marked `seeding_read`.
pytestmark = [pytest.mark.asyncio, pytest.mark.seeding_read]

ORG = "o"
STORE = "crs-" + "a" * 24
PLAIN, PINNED, OWN_CONTENT, SINGLE = "code-w-b1", "code-w-trunk", "code-w-b2", "code-gadgets"
HEAD = {"git_head": {"value": "a" * 40}}


def _store_rows() -> list[dict[str, Any]]:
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

    return [
        {"org": ORG, "namespace": STORE, "row_kind": "repository", "store": STORE, "active": True},
        member(PLAIN, store=STORE),
        member(PINNED, store="", pinned=1),
        member(OWN_CONTENT, store=""),
    ]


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
def _registry() -> Iterator[None]:
    repos.set_registry_repos(
        [
            _entry(PLAIN, store_member=1),
            _entry(PINNED, store_member=1),
            _entry(OWN_CONTENT, store_member=1),
            _entry(SINGLE),
        ],
        frozenset(),
    )
    stores.set_store_rows(_store_rows())
    yield
    stores.reset_for_tests()
    repos.reset_for_tests()


class _Repo:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        return {k: str(self.state[k].get("value") or "") for k in keys if k in self.state}

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[Any, dict[str, Any]]:
        return {pair: self.state for pair in pairs}

    async def state_versions(
        self, pairs: list[tuple[str, str]], keys: list[str]
    ) -> dict[tuple[str, str], dict[str, tuple[str, int]]]:
        return {
            pair: {k: (str(self.state[k].get("value") or ""), 0) for k in keys if k in self.state}
            for pair in pairs
        }


def _world(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], *namespaces: str) -> None:
    store = __import__("server.code.store.index", fromlist=["CodeRepo"])
    monkeypatch.setattr(store, "CodeRepo", lambda: _Repo(state))
    for ns in namespaces:
        common._AS_OF_CACHE.pop((ORG, ns))


def _op(name: str = "code.search") -> Any:
    return SimpleNamespace(name=name, read_only=True)


def _input(ns: str) -> Any:
    return SimpleNamespace(org=ORG, namespace=ns, namespaces=[])


async def test_a_plain_member_without_its_first_index_is_seeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {}, PLAIN)
    assert await common.seeding(ORG, PLAIN)


async def test_a_plain_member_mid_seed_is_refused_and_served_once_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "heal"}}, PLAIN)
    for name in ("code.search", "code.grep", "code.callers"):
        with pytest.raises(BackendUnavailableError):
            await gates.refuse_unpublished(_op(name), _input(PLAIN))
    # the seed's last step writes `git_head`: the namespace is read at that head
    _world(monkeypatch, {"seed_cursor": {"value": ""}, **HEAD}, PLAIN)
    for name in ("code.search", "code.grep", "code.callers"):
        await gates.refuse_unpublished(_op(name), _input(PLAIN))


async def test_a_plain_member_in_a_fan_out_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {}, PLAIN, SINGLE)
    inp = SimpleNamespace(org=ORG, namespace="", namespaces=[SINGLE, PLAIN])
    with pytest.raises(BackendUnavailableError):
        await gates.refuse_unpublished(_op(), inp)


async def test_the_status_ops_still_answer_for_a_member_being_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {}, PLAIN)
    await gates.refuse_unpublished(_op("code.index_status"), _input(PLAIN))
    await gates.refuse_unpublished(_op("code.repos"), _input(PLAIN))


@pytest.mark.parametrize("ns", [PINNED, OWN_CONTENT, SINGLE, "code-not-registered"])
async def test_a_namespace_that_reads_rows_of_its_own_is_not_held_back(
    monkeypatch: pytest.MonkeyPatch, ns: str
) -> None:
    """A pinned member, a member with content of its own, a namespace no store holds: the
    index of a branch of this kind is read while it builds, as for any namespace."""
    _world(monkeypatch, {}, ns)
    assert not await common.seeding(ORG, ns)
    await gates.refuse_unpublished(_op(), _input(ns))


async def test_an_unread_store_registry_holds_nothing_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Until the registry is read the chunk reads of a member answer RegistryUnread
    themselves; the gate does not turn every code read into a refusal."""
    stores.reset_for_tests()
    _world(monkeypatch, {}, PLAIN)
    assert not await common.seeding(ORG, PLAIN)


# The namespaces Loom expands itself, or a request names outside `namespace`/`namespaces`,
# pass the same refusal at the shared seam (`search_fanout`), not only the gate.


def _building(monkeypatch: pytest.MonkeyPatch, *building: str) -> None:
    async def seeding_each(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return [p for p in pairs if p[1] in building]

    monkeypatch.setattr(common, "seeding_each", seeding_each)

    import server.auth.authz as authz

    async def row_reach(org: str, ns: str, role: object) -> bool:
        return True

    async def row_in_scope(org: str, ns: str, role: object) -> bool:
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)


async def test_a_listed_namespace_in_its_first_index_is_refused_by_the_fan_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import search_fanout

    _building(monkeypatch, PLAIN)
    await search_fanout.authorize(ORG, [SINGLE], op="code.branch.diff")
    with pytest.raises(BackendUnavailableError):
        await search_fanout.authorize(ORG, [SINGLE, PLAIN], op="code.branch.diff")


async def test_a_namespace_loom_adds_in_its_first_index_is_skipped_like_an_unreadable_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import search_fanout

    _building(monkeypatch, PLAIN)
    for kwargs in ({"op": "code.verify_citations"}, {}, {"skip_members": True}):
        readable, skipped = await search_fanout.readable_subset(ORG, [SINGLE, PLAIN], **kwargs)
        assert readable == [SINGLE]
        assert skipped == [{"namespace": PLAIN, "reason": "not_readable"}]


async def test_backport_gap_skips_and_discloses_a_release_branch_in_its_first_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import backport

    _building(monkeypatch, PLAIN)
    kept, skipped = await backport._implicit_branches_readable(
        ORG, [(SINGLE, "main"), (PLAIN, "26.1")], explicit=False
    )
    assert kept == [(SINGLE, "main")]
    assert skipped == [{"namespace": PLAIN, "reason": "not_readable"}]
    with pytest.raises(BackendUnavailableError):
        await backport._implicit_branches_readable(
            ORG, [(SINGLE, "main"), (PLAIN, "26.1")], explicit=True
        )


async def test_verify_citations_refuses_a_base_in_its_first_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import citations

    _building(monkeypatch, PLAIN)
    with pytest.raises(BackendUnavailableError):
        await citations._readable_namespaces(ORG, SINGLE, PLAIN)


async def test_an_admin_op_that_reads_chunks_is_held_like_a_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`code.calibrate` reads a member's chunks and persists a row from them; mid first
    index the sample is a fraction of the index and the row outlives it. The gate holds
    every op that reads chunks, not only the read-only ones, and leaves an admin op that
    reads none."""
    from server.code.app.store_members import CHUNK_READ_OPS

    _world(monkeypatch, {}, PLAIN)
    for name in sorted(CHUNK_READ_OPS):
        op = SimpleNamespace(name=name, read_only=False)
        with pytest.raises(BackendUnavailableError):
            await gates.refuse_unpublished(op, _input(PLAIN))
    await gates.refuse_unpublished(
        SimpleNamespace(name="code.reindex", read_only=False), _input(PLAIN)
    )


@pytest.mark.parametrize("blank", ["", " ", "\t\n"])
async def test_a_blank_repo_group_is_no_group_for_the_gate_as_for_the_handler(
    monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    """A `repo_group` of only whitespace names no group: the search handler reads the
    single namespace then (`repo_groups.named_group`), so the gate checks that namespace's
    publication; a group's name still hands the check to `groups.authorize`."""
    _world(monkeypatch, {}, PLAIN)
    blank_group = SimpleNamespace(org=ORG, namespace=PLAIN, namespaces=[], repo_group=blank)
    with pytest.raises(BackendUnavailableError):
        await gates.refuse_unpublished(_op(), blank_group)
    assert named_group(blank_group.repo_group) == ""
    named = SimpleNamespace(org=ORG, namespace=PLAIN, namespaces=[], repo_group=" g ")
    assert named_group(named.repo_group) == "g"
    await gates.refuse_unpublished(_op(), named)
