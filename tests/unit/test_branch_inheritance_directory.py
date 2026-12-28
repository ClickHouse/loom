"""What the directory answers about a branch's trunk readers (`IdentityDirectory.trunk_of`,
`inheriting_branches`, `branch_inheritance`), the fleet gate in front of it, and the list
of readable namespaces each inheriting branch joins (`context._with_branches`)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import context, machines
from server.auth.directory import ClassificationUnavailable
from server.code.app.index import inheritance_state
from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.identity.app import directory as identity_directory
from server.identity.app import namespace_classification as nc
from server.identity.app.directory import BranchInheritance, IdentityDirectory
from tests.unit.code_fixtures import repo_config

ORG, TRUNK = "acme", "code-api"
DEV, OLD, SHUT = "code-api-dev", "code-api-old", "code-api-shut"


def _branch(namespace: str, branch: str, column: int = inheritance.YES, **kw: Any) -> RepoConfig:
    return reg.row_to_config(
        {
            "org": ORG,
            "namespace": namespace,
            "repo": "acme/api",
            "git_branch": branch,
            "classification": "standard",
            "join_policy": "open",
            "inherits_trunk_access": column,
            **kw,
        }
    )


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entries = [
            repo_config(org=ORG, namespace=TRUNK, repo="acme/api", git_branch="main"),
            _branch(DEV, "dev"),
            _branch(OLD, "old", inheritance.UNDECIDED),
            _branch(SHUT, "shut", inheritance.NO),
        ]
        self.policies = {TRUNK: "approval", DEV: "open", OLD: "approval", SHUT: "approval"}
        self.down = False
        monkeypatch.setattr(repos, "config_entries", lambda: list(self.entries))
        monkeypatch.setattr(repos, "_index", None)
        monkeypatch.setattr(nc, "restricted_set", self._restricted_set)
        monkeypatch.setattr(inheritance_state, "_applied", True)

    async def _restricted_set(self, org: str) -> frozenset[str]:
        if self.down:
            raise ClassificationUnavailable("the restricted set could not be read")
        rules = {ns: (False, False, p) for ns, p in self.policies.items()}
        return nc._kept(org, rules, None, time.monotonic())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    nc.reset()
    yield _World(monkeypatch)
    nc.reset()


async def test_the_fleet_gate_asks_for_the_release_that_adds_the_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []
    answer = {"at": True}

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return answer["at"]

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(inheritance_state, "_applied", False)
    await inheritance_state.refresh_fleet(object())
    assert inheritance_state.applied() and asked == [inheritance.INHERITANCE_MIGRATION]
    answer["at"] = False  # a process below the release joined: off again
    await inheritance_state.refresh_fleet(object())
    assert not inheritance_state.applied()


async def test_a_branch_names_its_trunk_only_while_it_inherits(world: _World) -> None:
    found = IdentityDirectory()
    assert await found.trunk_of(ORG, DEV) == TRUNK
    # undecided, set not to, and the trunk itself
    for namespace in (OLD, SHUT, TRUNK, "code-none"):
        assert await found.trunk_of(ORG, namespace) == ""
    world.policies[DEV] = "closed"
    nc.reset()
    assert await found.trunk_of(ORG, DEV) == ""


async def test_no_branch_names_a_trunk_before_the_fleet_runs_the_release(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inheritance_state, "_applied", False)
    found = IdentityDirectory()
    await nc.restricted_set(ORG)
    assert await found.trunk_of(ORG, DEV) == ""
    assert found.inheriting_branches(ORG, [TRUNK]) == {}


async def test_an_unread_classification_is_no_answer(world: _World) -> None:
    world.down = True
    with pytest.raises(ClassificationUnavailable):
        await IdentityDirectory().trunk_of(ORG, DEV)


async def test_a_trunk_lists_only_the_branches_that_take_its_readers(world: _World) -> None:
    found = IdentityDirectory()
    await nc.restricted_set(ORG)
    assert found.inheriting_branches(ORG, [TRUNK, DEV, "team"]) == {TRUNK: (DEV,)}


async def test_a_trunk_change_finds_its_branches_before_the_fleet_runs_the_release(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `code.repo.set_access` on a trunk would leave out a branch that takes
    its readers while the gate does not apply inheritance yet: that branch would stay
    wider than its trunk once it does."""
    monkeypatch.setattr(inheritance_state, "_applied", False)
    assert await identity_directory.trunk_branches(ORG, TRUNK) == ((DEV,), (OLD, SHUT))
    assert identity_directory.branch_trunk(ORG, DEV).namespace == TRUNK
    assert identity_directory.branch_trunk(ORG, TRUNK) is None
    # A branch has no branches, and a trunk without any reads no snapshot.
    world.down = True
    assert await identity_directory.trunk_branches(ORG, DEV) == ((), ())
    with pytest.raises(ClassificationUnavailable):
        await identity_directory.trunk_branches(ORG, TRUNK)
    # The trunk's own write lists them all, with no snapshot to read.
    assert identity_directory.branches_of(ORG, TRUNK) == {DEV, OLD, SHUT}
    assert identity_directory.branches_of(ORG, DEV) == frozenset()


def test_each_entry_names_the_trunk_a_call_on_it_reaches_from(world: _World) -> None:
    """Fails when an entry the operator marks `trunk` off `main` is not named its
    repository's trunk, or an entry of a repository without one names a trunk, or so does
    another entry on `main` or `master`: the page would give a branch the trunk's controls,
    or take that entry for the trunk."""
    world.entries = [
        repo_config(org=ORG, namespace=TRUNK, repo="acme/api", git_branch="develop", trunk=True),
        _branch(DEV, "2.0"),
        _branch("code-api-main", "main"),
        repo_config(org=ORG, namespace="code-lone", repo="acme/lone", git_branch="2.0"),
        repo_config(org=ORG, namespace="code-two-main", repo="acme/two", git_branch="main"),
        repo_config(org=ORG, namespace="code-two-master", repo="acme/two", git_branch="master"),
    ]
    named = {ns: identity_directory.access_trunk(ORG, ns) for ns in (TRUNK, DEV, "code-lone")}
    assert named == {TRUNK: TRUNK, DEV: TRUNK, "code-lone": ""}
    # Neither the trunk nor a branch of it, and two candidates, so no trunk.
    for namespace in ("code-api-main", "code-two-main", "code-two-master"):
        assert identity_directory.access_trunk(ORG, namespace) == ""
    assert identity_directory.access_trunk(ORG, "code-unknown") == ""


async def test_code_repos_states_each_branchs_inheritance(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = identity_directory.branch_inheritance
    assert await state(ORG, DEV) == BranchInheritance(True, "inherits")
    assert await state(ORG, OLD) == BranchInheritance(None, "off", "undecided")
    assert await state(ORG, SHUT) == BranchInheritance(False, "off", "field")
    assert await state(ORG, TRUNK) == BranchInheritance()
    monkeypatch.setattr(inheritance_state, "_applied", False)
    assert await state(ORG, DEV) == BranchInheritance(True, "from_upgrade")
    world.down = True
    nc.reset()
    assert await state(ORG, DEV) == BranchInheritance(True, "off", "unknown")


async def test_a_repository_with_several_trunks_lists_its_branches_as_keeping_their_own(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two operator entries could be the trunk, so none is: no branch takes either's
    readers, and `code.repos` says why."""
    world.entries.append(
        repo_config(org=ORG, namespace="code-api-master", repo="acme/api", git_branch="master")
    )
    monkeypatch.setattr(repos, "_index", None)
    state = identity_directory.branch_inheritance
    assert await state(ORG, DEV) == BranchInheritance(True, "off", "several_trunks")
    assert await state(ORG, TRUNK) == BranchInheritance()
    assert await IdentityDirectory().trunk_of(ORG, DEV) == ""


async def test_a_trunk_added_from_the_page_after_a_branch_gives_it_none_of_its_readers(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer who adds `main` to a repository registered on another branch is its admin:
    a branch stored to take its trunk's readers before that is not read through it, and
    `code.repos` says why; a branch added after it is."""
    added = datetime(2026, 1, 5, 9, 30)
    new = "code-api-new"
    world.entries = [
        _branch(DEV, "dev", created_at=added),
        _branch(TRUNK, "main", inheritance.UNDECIDED, created_at=added + timedelta(minutes=5)),
        _branch(new, "new", created_at=added + timedelta(minutes=6)),
    ]
    world.policies[new] = "open"
    monkeypatch.setattr(repos, "_index", None)
    directory = IdentityDirectory()
    assert await identity_directory.branch_inheritance(ORG, DEV) == BranchInheritance(
        True, "off", "newer_trunk"
    )
    assert await directory.trunk_of(ORG, DEV) == ""
    assert await directory.trunk_of(ORG, new) == TRUNK
    assert directory.inheriting_branches(ORG, [TRUNK]) == {TRUNK: (new,)}


class _Gate:
    def __init__(self, readable: set[str]) -> None:
        self.readable = readable

    async def admits(self, namespace: str, role: Any) -> bool:
        return namespace in self.readable


class _Branches:
    def __init__(self, branches: dict[str, tuple[str, ...]]) -> None:
        self.branches = branches

    def inheriting_branches(self, org: str, trunks: Any) -> dict[str, tuple[str, ...]]:
        return {t: self.branches[t] for t in trunks if t in self.branches}


async def test_each_readable_trunk_is_followed_by_the_branches_the_gate_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    branches = _Branches({TRUNK: (DEV, OLD, "team")})
    monkeypatch.setattr(context, "directory", lambda: branches)
    gate = _Gate({TRUNK, DEV, "team"})
    out = await context._with_branches(None, ORG, [TRUNK, "team"], gate)  # type: ignore[arg-type]
    assert out == [TRUNK, DEV, "team"]


def test_each_arm_of_the_heads_snapshot_read_has_a_partial_index() -> None:
    """Fails when the head's snapshot read names an arm no partial index of
    `loom.namespaces` holds: Postgres then reads every namespace row of the org through the
    primary key at each refill, every TTL, per org and replica."""
    from pathlib import Path

    from server.core.schema import pg_online_index

    root = Path(__file__).resolve().parents[2] / "schemas" / "pg_migrations"
    code = pg_online_index.parse((root / "146_namespaces_code.sql").read_text())
    assert code is not None and (code.table, code.columns) == ("namespaces", ("org",))
    restricted = "classification = 'restricted' OR join_policy = 'closed'"
    assert (
        f"ON loom.namespaces (org)\nWHERE {restricted};"
        in (root / "095_namespaces.sql").read_text()
    )
    assert nc._SNAPSHOT_ROWS == f"org = $1 AND ({restricted} OR {code.predicate})"
