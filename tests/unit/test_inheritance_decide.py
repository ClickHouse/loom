"""The code-repos refresher's step that decides each undecided registry branch once
(`server.code.app.index.inheritance_decide`), when the refresher runs it, and the journal
records of its write (`CodeRepo.decide_inheritance`)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.code.app.index import inheritance_decide
from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.core import governance_journal, leases
from server.core.ch import decision_reads_var, sequential_reads_active
from server.core.errors import GovernanceOutboxUnavailable, GrantBusyError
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
    """The registry rows the step reads and the decisions it writes; through the real
    store over `ch` when one is given."""

    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.decided: list[tuple[str, int]] = []
        self.fail: set[str] = set()
        self.unread: set[str] = set()  # the namespaces whose registry row cannot be read
        self.ch: Any = None
        # (sequential, decision) of each read and write, as `server.core.ch` would send it.
        self.modes: list[tuple[bool, bool]] = []

    def _note_mode(self) -> None:
        self.modes.append((sequential_reads_active(), decision_reads_var.get()))

    async def code_repo_row(self, org: str, ns: str) -> dict[str, Any] | None:
        self._note_mode()
        if ns in self.unread:
            raise RuntimeError("down")
        return self.rows.get(ns)

    async def decide_inheritance(self, row: dict[str, Any], value: int) -> bool:
        self._note_mode()
        if row["namespace"] in self.fail:
            raise RuntimeError("down")
        if self.ch is not None and not await CodeRepo(self.ch).decide_inheritance(row, value):
            return False
        self.decided.append((row["namespace"], value))
        self.rows[row["namespace"]]["inherits_trunk_access"] = value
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
        self.actors: set[str] = set()  # the audit events' actors
        self.claims: list[tuple[list[str], Any]] = []
        self.held: set[str] = set()  # account claims another writer holds
        # Directory rows as they read now, where they differ from the snapshot's.
        self.now: dict[str, dict[str, Any] | None] = {}
        monkeypatch.setattr(repos, "config_entries", lambda: list(self.entries))
        monkeypatch.setattr(repos, "_index", None)
        monkeypatch.setattr(nc, "restricted_set", self._restricted_set)
        monkeypatch.setattr(inheritance_decide, "namespace_row", self._directory_row)
        monkeypatch.setattr(inheritance_decide, "CodeRepo", lambda _ch=None: self.store)
        # The trunk's registry row is read through `repo_registry.live_row`, off this store.
        monkeypatch.setattr("server.code.store.index.CodeRepo", lambda _ch=None: self.store)
        monkeypatch.setattr(inheritance_decide.leases, "cluster_lease", self._lease)
        monkeypatch.setattr(inheritance_decide, "accounts_change", self._claim)
        monkeypatch.setattr(inheritance_decide.audit, "emit", self._emit)

    def branches(self, *entries: RepoConfig) -> None:
        self.entries = list(entries)
        self.store.rows = {
            c.namespace: {
                "org": c.org,
                "namespace": c.namespace,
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
        return nc._kept(org, rules, None, time.monotonic())

    async def _directory_row(self, org: str, namespace: str, **_: Any) -> dict[str, Any] | None:
        if namespace in self.now:
            return self.now[namespace]
        return {
            "org": org,
            "namespace": namespace,
            "kind": "code",
            "classification": "restricted" if namespace in self.restricted else "standard",
            "join_policy": self.policies.get(namespace, ""),
        }

    @contextlib.asynccontextmanager
    async def _lease(self, name: str, **_: Any) -> AsyncIterator[None]:
        if self.busy:
            raise leases.LeaseBusy(name)
        self.leases.append(name)
        yield

    @contextlib.asynccontextmanager
    async def _claim(self, org: str, namespaces: list[str], **kw: Any) -> AsyncIterator[None]:
        if self.held & set(namespaces):
            raise GrantBusyError("another change to the account is running")
        self.claims.append((sorted(namespaces), kw.get("wait_s")))
        yield

    async def _emit(self, event: str, **kw: Any) -> str:
        self.events.append((event, kw["namespace"], kw["subject"]))
        self.actors.add(kw["actor"])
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
    # A writer holding the claim is not waited for (`wait_s=0`).
    # The trunk's claim with the branch's, neither waited for.
    assert world.leases == [inheritance_decide.LEASE] and world.claims == [([TRUNK, BRANCH], 0)]
    assert world.events == [
        ("code.repo.inheritance_decided", BRANCH, {"inherits_trunk_access": True})
    ]


async def test_the_row_is_read_and_decided_by_decision_statements_at_sequential_consistency(
    world: _World,
) -> None:
    """The rows read under the claims decide whether the branch takes its trunk's readers:
    the branch's, the trunk's and the write are sent with the condition cache off, and
    read current."""
    world.branches(_trunk(), _registry())
    assert await inheritance_decide.run() == 1
    assert world.store.modes == [(True, True)] * 3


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


@pytest.mark.parametrize(
    ("row", "now"),
    [
        ("directory", {"classification": "restricted", "join_policy": "approval"}),
        ("directory", {"classification": "standard", "join_policy": "closed"}),
        ("registry", {"classification": "restricted"}),
    ],
    ids=["restricted", "stricter", "registry-restricted"],
)
async def test_a_branch_narrowed_since_the_snapshot_was_read_decides_no(
    world: _World, row: str, now: dict[str, Any]
) -> None:
    """The value is decided on the rows read under the claim: a maintainer who restricted
    the branch, or tightened its join rule, after the snapshot was read is not undone."""
    world.branches(_trunk(), _registry())
    if row == "directory":
        world.now[BRANCH] = {"org": ORG, "namespace": BRANCH, "kind": "code", **now}
    else:
        world.store.rows[BRANCH].update(now)
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(BRANCH, inheritance.NO)]


# A trunk added from the page, and its branch registered after it.
ADDED = datetime(2026, 1, 5, 9, 30)


def _page_trunk() -> RepoConfig:
    return _registry(namespace=TRUNK, branch="main", created_at=ADDED)


def _later_branch() -> RepoConfig:
    return _registry(created_at=ADDED + timedelta(minutes=5))


@pytest.mark.parametrize("trunk", ["a-page-entry", "an-operator-entry"])
async def test_a_trunk_its_registry_row_alone_restricts_decides_no(
    world: _World, trunk: str
) -> None:
    """Fails when a branch is decided yes against a trunk that stands restricted: the pass
    listed the trunk standard, a restriction landed, and an opening stopped between the
    trunk's directory row and its registry row. The directory row and the pass's entry
    say standard and the registry row restricted: read under the trunk's claim, it
    restricts the trunk, as either row does for an access change."""
    if trunk == "a-page-entry":
        world.branches(_page_trunk(), _later_branch())
    else:
        world.branches(_trunk(), _registry())
        world.store.rows[TRUNK] = {"org": ORG, "namespace": TRUNK, "row_kind": "access"}
    world.store.rows[TRUNK].update(active=True, classification="restricted")
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(BRANCH, inheritance.NO)]


@pytest.mark.parametrize(
    "trunk", ["a-page-entry-removed", "a-page-entry-with-no-row", "an-operator-entry-retired"]
)
async def test_a_branch_whose_trunk_reads_as_no_repository_waits(world: _World, trunk: str) -> None:
    """Fails when a branch is decided against a trunk an access change refuses as no
    repository, by the copy of the entry the pass listed: a trunk added from the page
    whose registry row is inactive or gone, or an operator entry whose namespace holds a
    page row."""
    if trunk == "an-operator-entry-retired":
        world.branches(_trunk(), _registry())
        world.store.rows[TRUNK] = {
            "org": ORG,
            "namespace": TRUNK,
            "row_kind": "page",
            "active": False,
        }
    else:
        world.branches(_page_trunk(), _later_branch())
        if trunk == "a-page-entry-removed":
            world.store.rows[TRUNK]["active"] = False
        else:
            del world.store.rows[TRUNK]
    assert await inheritance_decide.run() == 0
    assert world.store.decided == [] and world.events == []


async def test_a_trunk_whose_registry_row_cannot_be_read_leaves_the_branch_undecided(
    world: _World,
) -> None:
    world.branches(_page_trunk(), _later_branch())
    world.store.unread = {TRUNK}
    assert await inheritance_decide.run() == 0
    assert world.store.decided == [] and world.events == []


async def test_an_operator_trunk_with_no_registry_row_stands_as_its_entry_classifies_it(
    world: _World,
) -> None:
    """An operator entry no maintainer set the access of has no registry row: its
    configuration stands, so its branches are decided, by the entry's classification."""
    world.branches(
        repo_config(
            org=ORG,
            namespace=TRUNK,
            repo="acme/api",
            git_branch="main",
            classification="restricted",
        ),
        _registry(),
    )
    assert TRUNK not in world.store.rows
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(BRANCH, inheritance.NO)]


async def test_a_branch_whose_directory_row_is_no_code_namespaces_now_waits(
    world: _World,
) -> None:
    world.branches(_trunk(), _registry())
    world.now[BRANCH] = None
    assert await inheritance_decide.run() == 0
    assert world.store.decided == [] and world.events == []


async def test_a_pass_decides_a_bounded_number_and_leaves_the_rest(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On upgrade every branch is undecided: one pass must not hold up the refresher's
    other steps for all of them."""
    other = "code-api-next"
    world.policies[other] = "open"
    world.branches(_trunk(), _registry(), _registry(namespace=other, branch="next"))
    monkeypatch.setattr(inheritance_decide, "_PER_PASS", 1)
    assert await inheritance_decide.run() == 1
    assert len(world.store.decided) == 1
    # The snapshot, not read again here, still reads both undecided: the decided one takes
    # none of the next pass's bound.
    assert await inheritance_decide.run() == 1
    assert sorted(ns for ns, _ in world.store.decided) == [BRANCH, other]


@pytest.mark.parametrize("unread", [BRANCH, TRUNK])
async def test_a_join_rule_not_read_yet_leaves_the_branch_undecided(
    world: _World, unread: str
) -> None:
    """A directory row the snapshot does not hold, not yet registered or not of kind
    `code`, would close the branch for good; no replica takes the lease for it."""
    del world.policies[unread]
    world.branches(_trunk(), _registry())
    assert await inheritance_decide.run() == 0
    assert world.store.decided == [] and world.claims == [] and world.leases == []


async def test_a_branch_whose_claim_another_writer_holds_is_left_for_the_next_pass(
    world: _World,
) -> None:
    other = "code-api-next"
    world.policies[other] = "open"
    world.branches(_trunk(), _registry(), _registry(namespace=other, branch="next"))
    world.held = {BRANCH}
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(other, inheritance.YES)]
    world.held = set()
    # The snapshot, not read again here, still reads both undecided; the store holds one.
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(other, inheritance.YES), (BRANCH, inheritance.YES)]


async def test_a_branch_whose_trunks_claim_another_writer_holds_is_left_for_the_next_pass(
    world: _World,
) -> None:
    """An access change of the repository holds the trunk's claim: no value is decided
    beside it."""
    world.branches(_trunk(), _registry())
    world.held = {TRUNK}
    assert await inheritance_decide.run() == 0 and world.store.decided == []
    world.held = set()
    assert await inheritance_decide.run() == 1
    assert world.store.decided == [(BRANCH, inheritance.YES)]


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


async def test_a_branch_registered_before_its_trunk_is_left_undecided(world: _World) -> None:
    """A trunk added from the page after the branch is none of its: deciding the branch
    against it would fix a value for a trunk a writer added later."""
    world.branches(
        _registry(namespace=TRUNK, branch="main", created_at=ADDED + timedelta(minutes=5)),
        _registry(created_at=ADDED),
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
    def __init__(self, journal: _Journal, wrote: int = 1) -> None:
        self.journal = journal
        self.wrote = wrote  # the rows of the write's version the read after it finds
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        assert "version = {v:UInt64}" in sql
        assert params["v"] == self.statements[-1][1]["v"]
        return {"n": self.wrote}

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.journal.log.append(("write", None))
        self.statements.append((sql, params))


# The row the decider read undecided under the account claim.
STORED = {
    "org": ORG,
    "namespace": BRANCH,
    "active": True,
    "inherits_trunk_access": inheritance.UNDECIDED,
}


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> _Journal:
    """The journal's records of a decision of `STORED`."""
    found = _Journal()

    async def _stored(table: str, keyed: Any, pg_conn: Any) -> list[dict[str, Any]]:
        raise AssertionError("the journal compares the row the decider read, not a new read")

    monkeypatch.setattr(governance_journal, "record", found.record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(governance_journal, "_held", HELD)
    monkeypatch.setattr(governance_journal, "stored_rows", _stored)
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
    assert await CodeRepo(ch).decide_inheritance(STORED, value)  # type: ignore[arg-type]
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
        await CodeRepo(ch).decide_inheritance(STORED, inheritance.NO)  # type: ignore[arg-type]
    assert ch.statements == []


async def test_a_decision_that_writes_no_row_records_no_widening(journal: _Journal) -> None:
    """The decision answers whether it wrote: a row decided since, by a writer that holds no
    claim, is left as it is, and the journal records no widening that never happened."""
    ch = _CH(journal, wrote=0)
    assert not await CodeRepo(ch).decide_inheritance(STORED, inheritance.YES)  # type: ignore[arg-type]
    assert [effect for effect, _ in journal.log] == ["write"]


async def test_a_decision_is_journalled_and_audited_as_the_deciders_own(
    world: _World, journal: _Journal
) -> None:
    """The refresher acts for no request: its records name the decider, never no one."""
    world.branches(_trunk(), _registry())
    world.store.ch = _CH(journal)
    assert await inheritance_decide.run() == 1
    assert {c.actor for _, c in journal.log if c is not None} == {inheritance_decide.ACTOR}
    assert world.actors == {inheritance_decide.ACTOR}


async def test_the_refresher_asks_the_fleet_before_serving_and_decides_only_in_its_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deciding every undecided branch of every org would hold up the start of the replica
    that wins the lease, the moment a rollout waits on it."""
    from server.code.app.index import (
        ingest_trigger,
        inheritance_state,
        sandbox,
        tier_health,
    )
    from server.knowledge.app import anchor_lag
    from server.memory.app import code_link_lag, event_coverage_gaps

    steps: list[str] = []

    def step(name: str, answer: Any = None) -> Any:
        async def called(*_: Any, **__: Any) -> Any:
            steps.append(name)
            return answer

        return called

    monkeypatch.setattr(reg, "refresh_db_repos", step("read"))
    monkeypatch.setattr(inheritance_state, "refresh_fleet", step("fleet"))
    monkeypatch.setattr(inheritance_decide, "run", step("decide", 1))
    for module, name in (
        (tier_health, "refresh_failing"),
        (ingest_trigger, "refresh"),
        (code_link_lag, "refresh"),
        (anchor_lag, "refresh"),
        (event_coverage_gaps, "refresh"),
    ):
        monkeypatch.setattr(module, name, step("other"))
    monkeypatch.setattr(sandbox, "probe_where_owed", step("other"))
    monkeypatch.setattr(reg.settings, "code_repos_refresh_seconds", 0)
    task = await reg.start_refresher()
    try:
        assert [s for s in steps if s != "other"] == ["read", "fleet"]
        for _ in range(100):
            if "decide" in steps:
                break
            await asyncio.sleep(0.05)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    # A decision is followed by another registry read, so the snapshot holds it.
    loop = [s for s in steps if s != "other"][2:]
    assert loop[:4] == ["read", "fleet", "decide", "read"]
