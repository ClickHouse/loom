"""The code-repos refresher's step that decides each undecided registry branch once
(`server.code.app.index.inheritance_decide`), and the journal records of its write
(`CodeRepo.decide_inheritance`)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from server.code.app.index import inheritance_decide
from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.core import governance_journal, leases
from server.core.errors import GovernanceOutboxUnavailable
from server.core.governance_journal import Change
from server.identity.app import namespace_classification as nc
from tests.unit.code_fixtures import repo_config

ORG = "acme"
TRUNK = "code-api"
BRANCH = "code-api-dev"
# The stored-row read the unit suite's conftest replaces (`_no_governance_reads`), put back.
HELD = governance_journal._held


def _registry(namespace: str = BRANCH, branch: str = "dev", **kw: Any) -> RepoConfig:
    return reg.row_to_config(
        {
            "org": ORG,
            "namespace": namespace,
            "repo": "acme/api",
            "git_branch": branch,
            "classification": "standard",
            "join_policy": "open",
            **kw,
        }
    )


class _Store:
    """The registry rows the step reads and the decisions it writes."""

    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.decided: list[tuple[str, int]] = []
        self.fail: set[str] = set()

    async def code_repo_row(self, org: str, ns: str) -> dict[str, Any] | None:
        return self.rows.get(ns)

    async def decide_inheritance(self, org: str, ns: str, value: int) -> bool:
        if ns in self.fail:
            raise RuntimeError("down")
        self.decided.append((ns, value))
        return True


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entries: list[RepoConfig] = []
        self.policies: dict[str, str] = {TRUNK: "open", BRANCH: "open"}
        self.restricted: set[str] = set()
        self.store = _Store({})
        self.leases: list[str] = []
        self.busy = False
        self.events: list[tuple[str, str, Any]] = []
        self.claims: list[str] = []
        monkeypatch.setattr(repos, "config_entries", lambda: list(self.entries))
        monkeypatch.setattr(repos, "_index", None)
        monkeypatch.setattr(nc, "restricted_set", self._restricted_set)
        monkeypatch.setattr(inheritance_decide, "CodeRepo", lambda _ch=None: self.store)
        monkeypatch.setattr(inheritance_decide.leases, "cluster_lease", self._lease)
        monkeypatch.setattr(inheritance_decide, "account_change", self._claim)
        monkeypatch.setattr(inheritance_decide.audit, "emit", self._emit)

    def branches(self, *entries: RepoConfig) -> None:
        self.entries = list(entries)
        self.store.rows = {
            c.namespace: {
                "active": True,
                "inherits_trunk_access": inheritance.UNDECIDED
                if c.inherits_trunk_access is None
                else int(c.inherits_trunk_access),
            }
            for c in entries
            if c.source == "registry"
        }

    async def _restricted_set(self, org: str) -> frozenset[str]:
        rules = {
            ns: (ns in self.restricted, False, self.policies.get(ns))
            for ns in {*self.policies, *self.restricted}
        }
        return nc._kept(org, rules, None)

    @contextlib.asynccontextmanager
    async def _lease(self, name: str, **_: Any) -> AsyncIterator[None]:
        if self.busy:
            raise leases.LeaseBusy(name)
        self.leases.append(name)
        yield

    @contextlib.asynccontextmanager
    async def _claim(self, org: str, namespace: str) -> AsyncIterator[None]:
        self.claims.append(namespace)
        yield

    async def _emit(self, event: str, **kw: Any) -> str:
        self.events.append((event, kw["namespace"], kw["subject"]))
        return ""


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    nc.reset()
    yield _World(monkeypatch)
    nc.reset()


def _trunk() -> RepoConfig:
    return repo_config(org=ORG, namespace=TRUNK, repo="acme/api", git_branch="main")


async def test_a_standard_branch_with_an_equal_join_takes_its_trunks_readers(
    world: _World,
) -> None:
    world.branches(_trunk(), _registry())
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(BRANCH, inheritance.YES)]
    assert world.leases == [inheritance_decide.LEASE] and world.claims == [BRANCH]
    assert world.events == [
        ("code.repo.inheritance_decided", BRANCH, {"inherits_trunk_access": True})
    ]


@pytest.mark.parametrize("why", ["restricted", "stricter"])
async def test_a_restricted_or_stricter_branch_keeps_its_own_readers(
    world: _World, why: str
) -> None:
    if why == "restricted":
        world.restricted = {TRUNK, BRANCH}
        branch = _registry(classification="restricted", join_policy="approval")
    else:
        world.policies[BRANCH] = "closed"
        branch = _registry(join_policy="closed")
    world.branches(_trunk(), branch)
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(BRANCH, inheritance.NO)]
    assert world.events[0][2] == {"inherits_trunk_access": False}


async def test_a_row_decided_meanwhile_is_left_as_it_is(world: _World) -> None:
    """A maintainer's value written after the snapshot was read is never overwritten."""
    world.branches(_trunk(), _registry())
    world.store.rows[BRANCH]["inherits_trunk_access"] = inheritance.NO
    assert await inheritance_decide.run() == 0
    assert world.store.decided == [] and world.events == []


async def test_a_removed_row_is_not_decided(world: _World) -> None:
    world.branches(_trunk(), _registry())
    world.store.rows[BRANCH]["active"] = False
    assert await inheritance_decide.run() == 0
    assert world.store.decided == []


async def test_a_join_rule_not_read_yet_leaves_the_branch_undecided(world: _World) -> None:
    """A directory row the snapshot does not hold yet would close the branch for good."""
    del world.policies[BRANCH]
    world.branches(_trunk(), _registry())
    assert await inheritance_decide.run() == 0
    assert world.store.decided == [] and world.claims == []


async def test_a_trunk_a_decided_branch_and_a_branch_with_no_trunk_take_no_lease(
    world: _World,
) -> None:
    world.branches(
        _trunk(),
        _registry(namespace="code-api-main", branch="main"),
        _registry(namespace="code-api-old", inherits_trunk_access=inheritance.NO),
        _registry(namespace="code-lone-dev", repo="acme/lone"),
    )
    assert await inheritance_decide.run() == 0
    assert world.leases == [] and world.store.decided == []


async def test_a_lease_another_replica_holds_decides_nothing(world: _World) -> None:
    world.branches(_trunk(), _registry())
    world.busy = True
    assert await inheritance_decide.run() == 0
    assert world.store.decided == []


async def test_one_branchs_failure_leaves_the_others_decided(world: _World) -> None:
    other = "code-api-next"
    world.policies[other] = "open"
    world.branches(_trunk(), _registry(), _registry(namespace=other, branch="next"))
    world.store.fail = {BRANCH}
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(other, inheritance.YES)]


class _Journal:
    def __init__(self) -> None:
        self.log: list[tuple[str, Any]] = []
        self.refuse = False

    async def record(self, changes: Any, *, pg_conn: Any = None) -> list[str]:
        if self.refuse:
            raise GovernanceOutboxUnavailable()
        changes = [changes] if isinstance(changes, Change) else list(changes)
        self.log += [(c.effect, c) for c in changes]
        return [c.record_id for c in changes]


class _CH:
    def __init__(self, journal: _Journal) -> None:
        self.journal = journal
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.journal.log.append(("write", None))
        self.statements.append((sql, params))


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> _Journal:
    """The journal's records, over one undecided stored row."""
    found = _Journal()
    stored = {
        "org": ORG,
        "namespace": BRANCH,
        "active": True,
        "inherits_trunk_access": inheritance.UNDECIDED,
    }

    async def _stored(table: str, keyed: Any, pg_conn: Any) -> list[dict[str, Any]]:
        return [stored]

    monkeypatch.setattr(governance_journal, "record", found.record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(governance_journal, "_held", HELD)
    monkeypatch.setattr(governance_journal, "_stored", _stored)
    monkeypatch.setattr(governance_journal, "_actor", lambda: "loom")
    return found


@pytest.mark.parametrize(
    ("value", "effects"),
    [(inheritance.YES, ["write", "widening"]), (inheritance.NO, ["restrictive", "write"])],
)
async def test_a_decision_is_journalled_around_its_write(
    journal: _Journal, value: int, effects: list[str]
) -> None:
    """A yes opens the branch to its trunk's readers, recorded after the write; a no
    closes it, recorded before."""
    ch = _CH(journal)
    assert await CodeRepo(ch).decide_inheritance(ORG, BRANCH, value)  # type: ignore[arg-type]
    assert [effect for effect, _ in journal.log] == effects
    (change,) = [c for _, c in journal.log if c is not None]
    assert (change.kind, change.org, change.namespace) == ("code_repos", ORG, BRANCH)
    (entry,) = change.body["rows"]
    assert entry["fields"] == {
        "inherits_trunk_access": {"old": inheritance.UNDECIDED, "new": value}
    }
    ((sql, params),) = ch.statements
    assert "inherits_trunk_access = {undecided:UInt8}" in sql
    assert (params["value"], params["undecided"]) == (value, inheritance.UNDECIDED)


async def test_a_refused_restrictive_record_leaves_the_row_undecided(journal: _Journal) -> None:
    """The next refresh decides it again."""
    journal.refuse = True
    ch = _CH(journal)
    with pytest.raises(GovernanceOutboxUnavailable):
        await CodeRepo(ch).decide_inheritance(ORG, BRANCH, inheritance.NO)  # type: ignore[arg-type]
    assert ch.statements == []
