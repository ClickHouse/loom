"""A self-service entry is store-eligible exactly when every member of its org may read it
(a standard classification with an open join policy; `share_open`, never a right to read),
and only such an entry joins its repository's store.

A self-service store member that cannot be eligible has content of its own from the
start (`repo_admin._create_store`, `_join_store`), so no chunk read of it answers INDEXING
from creation until the sweep moves it out; the one that can be is eligible at once.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app import repo_admin
from server.code.app.index import repo_registry as reg
from server.code.app.index.store_control.keeper import lifecycle, snapshot
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store
from server.core import leases
from server.identity.app import org_rule_readers
from server.identity.store import grants as grants_repo
from tests.unit.store_keys_fake import StoreKeysFake

ORG = "acme"
TRUNK = "code-widgets"
STORE = "crs-" + "b" * 24


def _row(namespace: str = TRUNK, **extra: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "repo": "acme/widgets",
        "git_branch": "main",
        "row_kind": "page",
        "active": True,
        **extra,
    }


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    repos.reset_for_tests()
    stores.set_store_rows([])
    # Unwired for this test, and the session wiring put back after it: the suites share
    # one process, so `None` must not outlive the fixture.
    previous = content_store.use_eligibility(None)
    yield
    repos.reset_for_tests()
    stores.set_store_rows([])
    content_store.use_eligibility(previous)


@pytest.mark.parametrize(
    ("classification", "policy", "readable"),
    [
        ("standard", "open", True),
        ("standard", "approval", False),
        ("standard", "closed", False),
        ("restricted", "approval", False),
        ("restricted", "closed", False),
    ],
)
def test_an_entry_is_store_eligible_when_standard_and_open(
    classification: str, policy: str, readable: bool
) -> None:
    cfg = reg.row_to_config(_row(classification=classification, join_policy=policy))
    assert cfg.store_eligible is readable
    assert cfg.store_eligible == reg.access_org_readable(classification, policy)
    assert cfg.org_readable is False  # eligibility to share is not a right to read


def test_a_row_that_names_no_access_reads_as_standard_and_open() -> None:
    assert reg.row_to_config(_row()).store_eligible is True
    assert reg.row_to_config(_row(classification="restricted")).store_eligible is False


def _wire_org_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """The production eligibility, with the two reads that need a directory row and the
    grants table answered as for an entry nobody restricted or granted."""

    async def _not_restricted(org: str, namespace: str) -> bool:
        return False

    async def _no_outside_grant(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(
        "server.identity.app.namespace_classification.is_restricted", _not_restricted
    )
    monkeypatch.setattr(org_rule_readers, "outside_grant", _no_outside_grant)
    content_store.use_eligibility(org_rule_readers.only_org_rule_readers)


def _snapshot(*rows: dict[str, Any]) -> None:
    repos.set_registry_repos([reg.row_to_config(r) for r in rows], frozenset())


def _store_of(namespace: str, store: str) -> None:
    rows = [
        {
            "org": ORG,
            "namespace": STORE,
            "row_kind": "repository",
            "store": STORE,
            "active": True,
        },
        {
            "org": ORG,
            "namespace": namespace,
            "row_kind": "member",
            "repository": STORE,
            "store": store,
            "active": True,
        },
    ]
    stores.set_store_rows(rows)
    if StoreKeysFake.current is not None:
        StoreKeysFake.current.seed(rows)


class _Ch:
    """Answers a chunk statement with a row, as a reachable ClickHouse does."""

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"n": 3}


async def test_a_standard_open_store_member_is_eligible_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its trunk is a member from creation: eligible, so it reads through the store and
    the chunk count `code.index_status` starts with does not answer INDEXING."""
    _wire_org_rule(monkeypatch)
    _snapshot(_row(classification="standard", join_policy="open", store_member=1))
    _store_of(TRUNK, STORE)

    assert await content_store.member_eligible(ORG, TRUNK) is True
    src = await content_store.chunk_source(ORG, TRUNK)
    assert src.shared and src.store == STORE
    row = await CodeRepo(_Ch()).chunk_query_one(ORG, TRUNK, "SELECT 1 AS n", {})  # type: ignore[arg-type]
    assert row == {"n": 3}


@pytest.mark.parametrize(
    ("classification", "policy"),
    [("standard", "approval"), ("standard", "closed"), ("restricted", "approval")],
)
async def test_a_member_that_is_not_org_readable_is_not_eligible(
    monkeypatch: pytest.MonkeyPatch, classification: str, policy: str
) -> None:
    """The state a store member is left in when set_access takes the entry out of the org
    rule: ineligible, which the sweep moves out as for an operator entry."""
    _wire_org_rule(monkeypatch)
    _snapshot(_row(classification=classification, join_policy=policy, store_member=1))
    _store_of(TRUNK, STORE)
    assert await content_store.member_eligible(ORG, TRUNK) is False


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> StoreKeysFake:
    keys = StoreKeysFake().install(monkeypatch)

    @contextlib.asynccontextmanager
    async def _held(name: str, **_k: Any) -> AsyncIterator[None]:
        yield

    # the store's lease is not what this suite tests
    monkeypatch.setattr(leases, "cluster_lease", _held)
    monkeypatch.setattr(repo_admin.reg, "read_stores", AsyncMock())
    monkeypatch.setattr(snapshot, "read_stores", AsyncMock())
    # a fleet that reads stores
    monkeypatch.setattr(lifecycle, "fleet", SimpleNamespace(require_fleet_reads_stores=AsyncMock()))
    # The store registry read at creation (a re-add revives this repository's store) and
    # the bindings a name re-added over an unpurged earlier one kept: both are durable
    # reads this suite's doubles do not answer, and neither is what it tests.
    monkeypatch.setattr(CodeRepo, "drop_member_rows", AsyncMock())
    # No grant on the namespace admits a reader outside the org rule.
    monkeypatch.setattr(org_rule_readers, "outside_grant", AsyncMock(return_value=False))
    return keys


def _members(written: StoreKeysFake) -> list[dict[str, Any]]:
    """The members a change wrote: the ones the test did not seed."""
    return [
        r
        for r in written.rows()
        if r["row_kind"] == stores.MEMBER_ROW and r["namespace"] not in written.seeded
    ]


async def _create(classification: str, policy: str) -> str:
    return await repo_admin._create_store(
        org=ORG,
        namespace=TRUNK,
        repo="acme/widgets",
        git_remote="https://github.com/acme/widgets.git",
        branch="main",
        classification=classification,
        join_policy=policy,
        path_prefixes=[],
        exclude=[],
        exclude_generated=True,
    )


async def test_a_standard_open_trunk_joins_the_store(written: StoreKeysFake) -> None:
    name = await _create("standard", "open")
    [trunk] = _members(written)
    assert trunk["store"] == name


@pytest.mark.parametrize(
    ("classification", "policy"),
    [("standard", "approval"), ("standard", "closed"), ("restricted", "approval")],
)
async def test_a_trunk_that_is_not_org_readable_has_content_of_its_own(
    written: StoreKeysFake, classification: str, policy: str
) -> None:
    await _create(classification, policy)
    [trunk] = _members(written)
    assert trunk["store"] == ""


@pytest.mark.parametrize(("org_readable", "shared"), [(True, True), (False, False)])
async def test_a_branch_joins_the_store_only_when_it_is_org_readable(
    written: StoreKeysFake, monkeypatch: pytest.MonkeyPatch, org_readable: bool, shared: bool
) -> None:
    _store_of(TRUNK, STORE)
    monkeypatch.setattr(repo_admin, "_store_admits", AsyncMock(return_value=True))
    store = await repo_admin._join_store(ORG, TRUNK, "code-widgets-26", org_readable=org_readable)
    [row] = _members(written)
    assert row["store"] == (STORE if shared else "")
    assert store == row["store"]


async def test_a_member_with_content_of_its_own_reads_it_without_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever its eligibility: a member whose store is '' never needs it."""
    _wire_org_rule(monkeypatch)
    _snapshot(_row(classification="standard", join_policy="approval", store_member=0))
    _store_of(TRUNK, "")
    src = await content_store.chunk_source(ORG, TRUNK)
    assert not src.shared
    row = await CodeRepo(_Ch()).chunk_query_one(ORG, TRUNK, "SELECT 1 AS n", {})  # type: ignore[arg-type]
    assert row == {"n": 3}


def test_an_operator_entry_keeps_its_own_org_readable_flag() -> None:
    """An access row beside an operator entry decides classification and join policy; the
    entry's own `org_readable` stays the operator's (restricted still clears it)."""
    from tests.unit.code_fixtures import repo_config

    entry = repo_config(org=ORG, namespace=TRUNK, org_readable=True, classification="standard")
    off = repo_config(
        org=ORG, namespace="code-gadgets", org_readable=False, classification="standard"
    )
    access = reg.row_to_config(
        _row(TRUNK, row_kind="access", classification="standard", join_policy="approval")
    )
    access_off = reg.row_to_config(
        _row("code-gadgets", row_kind="access", classification="standard", join_policy="open")
    )
    repos.set_registry_repos([access, access_off], frozenset())
    merged = {c.namespace: c for c in repos._with_registry([entry, off])}
    assert merged[TRUNK].org_readable is True
    assert merged["code-gadgets"].org_readable is False


# --- the identity answer a fresh self-service namespace really gets ----------------
#
# The fixtures above answer `outside_grant` False, so they exercise the store decision
# without the grants table. In a deployment the answer comes from the table, and a code
# namespace is written with no owner (`registry.insert_first_row`), so the directory
# places nobody for it: `written_live` is that shape.


BORN = datetime(2026, 12, 1, 12, 0, 0)


def _person(
    subject: str,
    granted_by: str | None = None,
    role: str = "admin",
    granted_at: datetime = BORN - timedelta(seconds=1),
) -> Any:
    return SimpleNamespace(
        subject=subject,
        also=(),
        role=role,
        status="active",
        granted_by=subject if granted_by is None else granted_by,
        granted_at=granted_at,
    )


@pytest.fixture
def written_live(monkeypatch: pytest.MonkeyPatch) -> StoreKeysFake:
    """`written` with the two identity reads a fresh namespace really answers: no grant
    on the name yet, and no namespace of the org carries the caller as its owner."""
    keys = StoreKeysFake().install(monkeypatch)

    async def _no_people(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _nobody(*_a: Any, **_k: Any) -> set[str]:
        return set()

    @contextlib.asynccontextmanager
    async def _held(name: str, **_k: Any) -> AsyncIterator[None]:
        yield

    # the store's lease is not what this suite tests
    monkeypatch.setattr(leases, "cluster_lease", _held)
    monkeypatch.setattr(repo_admin.reg, "read_stores", AsyncMock())
    monkeypatch.setattr(snapshot, "read_stores", AsyncMock())
    # a fleet that reads stores
    monkeypatch.setattr(lifecycle, "fleet", SimpleNamespace(require_fleet_reads_stores=AsyncMock()))
    # The store registry read at creation (a re-add revives this repository's store) and
    # the bindings a name re-added over an unpurged earlier one kept: both are durable
    # reads this suite's doubles do not answer, and neither is what it tests.
    monkeypatch.setattr(CodeRepo, "drop_member_rows", AsyncMock())

    monkeypatch.setattr(grants_repo, "people_page", _no_people)
    monkeypatch.setattr(grants_repo, "org_principals", _nobody)
    return keys


async def test_a_default_add_shares_when_the_directory_cannot_place_the_creator(
    written_live: StoreKeysFake,
) -> None:
    """A self-service repository's shape: the caller owns no namespace in the org and the name holds no
    grant yet. The trunk still joins its store — the creator's own grant, which the
    registration writes next, is the only reader and never one from outside the org.
    An add that wrote `store=""` here would re-chunk the whole repository on every
    branch while the `crs-` row sat empty."""
    name = await _create("standard", "open")
    [trunk] = _members(written_live)
    assert trunk["store"] == name


async def test_the_creator_grant_is_not_an_outside_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep reads the registered entry: the creator's admin grant is the one the
    registration wrote (the registered creator, dated no later than the registration),
    and the directory not placing them does not make them a reader from outside."""
    monkeypatch.setattr(
        grants_repo, "people_page", AsyncMock(return_value=[_person("creator@example.test")])
    )
    monkeypatch.setattr(grants_repo, "org_principals", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        grants_repo, "registered_creator", AsyncMock(return_value=("creator@example.test", BORN))
    )
    assert await org_rule_readers.outside_grant(ORG, TRUNK) is False


async def test_a_grant_someone_else_wrote_is_still_an_outside_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the creator's own grant is exempt: an admin grant an operator wrote for a
    subject the directory cannot place keeps the member out of the store."""
    monkeypatch.setattr(
        grants_repo,
        "people_page",
        AsyncMock(return_value=[_person("someone@other.example", granted_by="ops@acme.example")]),
    )
    monkeypatch.setattr(grants_repo, "org_principals", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        grants_repo, "registered_creator", AsyncMock(return_value=("creator@example.test", BORN))
    )
    assert await org_rule_readers.outside_grant(ORG, TRUNK) is True


async def test_a_branch_added_by_its_creator_joins_the_store_at_once(
    written_live: StoreKeysFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.repo.add_branch` asks `_shares_store` for the branch's own name, which holds
    no grant yet: the same creator grant decides, so the branch's member row names the
    trunk's store and it builds from the store instead of chunking its content again."""
    _store_of(TRUNK, STORE)
    monkeypatch.setattr(repo_admin, "_store_admits", AsyncMock(return_value=True))
    org_readable = await repo_admin._shares_store(ORG, "code-widgets-26", "standard", "open")
    assert org_readable is True
    store = await repo_admin._join_store(ORG, TRUNK, "code-widgets-26", org_readable=org_readable)
    [row] = _members(written_live)
    assert store == STORE and row["store"] == STORE and row["repository"] == STORE


async def test_a_members_chunk_reader_resolves_the_stores_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read side joins through `store_of`, not through the flag: every chunk
    statement of a member scans the store's partition filtered to the member's rows, and
    its statistics are the store's."""
    _wire_org_rule(monkeypatch)
    _snapshot(_row(classification="standard", join_policy="open", store_member=1))
    _store_of(TRUNK, STORE)
    src = await content_store.chunk_source(ORG, TRUNK)
    assert src.shared and src.store == STORE and src.stats_namespace() == STORE
    sql, params = src.bind(
        "SELECT * FROM loom.code_chunks FINAL WHERE org = {org:String} AND " + src.namespace_sql(),
        {"org": ORG},
    )
    store_param, member_param = content_store.STORE_PARAM, content_store.MEMBER_PARAM
    assert params[store_param] == STORE and params[member_param] == TRUNK and params["org"] == ORG
    assert f"c.namespace = {{{store_param}:String}}" in sql and "code_chunk_members" in sql


async def test_a_join_of_a_branch_whose_store_is_retired_writes_no_membership(
    written: StoreKeysFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source whose repository row is gone (its last member was forgotten) names no
    store: the new branch is no member of it."""
    stores.set_store_rows(
        [
            {
                "org": ORG,
                "namespace": TRUNK,
                "row_kind": "member",
                "repository": STORE,
                "store": STORE,
                "active": True,
            }
        ]
    )
    monkeypatch.setattr(repo_admin, "_store_admits", AsyncMock(return_value=True))
    assert await repo_admin._join_store(ORG, TRUNK, "code-widgets-26", org_readable=True) is None
    assert written.writes == []
