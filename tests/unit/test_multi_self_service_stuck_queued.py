"""A multi-branch self-service add decides its store membership by the rule the sweep
applies, and a queued entry is indexed whether it shares a store or has content of its
own, including a name added again after its retirement.

Two defects left a multi-branch repository queued for hours. The add put the trunk in the store on
its access settings alone, and the sweep, which also reads the grants, moved it out
again: a copy of a store member nobody could read. And the name had been retired
before: its soft-deleted directory row was never made active again, so the ingest pass
(`_inactive_namespaces`) kept off it, never cloning it.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.code.app.index.registry as registry
import server.identity.app.namespace_classification as nc
from server.code.app import repo_admin
from server.code.app.index import ingest_pass
from server.code.app.index import repo_registry as reg
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.app.index.store_control.keeper import snapshot
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store
from server.identity.app import org_rule_readers
from server.identity.store import grants as grants_repo
from tests.unit.code_fixtures import repo_config

ORG = "acme"
TRUNK = "code-widgets-mb"
CREATOR = "maker@acme.example"
BORN = datetime(2026, 12, 1, 12, 0, 0)


def _person(subject: str, granted_by: str | None = None) -> Any:
    """A live admin grant: the registration's own (dated before its row) unless
    `granted_by` names someone else, whose grant came after it."""
    return SimpleNamespace(
        subject=subject,
        also=(),
        role="admin",
        status="active",
        granted_by=subject if granted_by is None else granted_by,
        granted_at=BORN - timedelta(seconds=1) if granted_by is None else BORN + timedelta(days=1),
    )


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    repos.reset_for_tests()
    stores.set_store_rows([])
    registry.reset_for_tests()
    nc.reset()
    # Unwired for this test, and the session wiring put back after it: the suites share
    # one process, so `None` must not outlive the fixture.
    previous = content_store.use_eligibility(None)
    yield
    repos.reset_for_tests()
    stores.set_store_rows([])
    registry.reset_for_tests()
    nc.reset()
    content_store.use_eligibility(previous)


class _Grants:
    """The grants table as the sweep and the registration read it: who holds a grant on
    the namespace, and which subjects are principals of the org."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held: list[str | tuple[str, str]] = []
        self.ours: set[str] = {CREATOR}

        async def _people(org: str, namespace: str, **_kw: Any) -> list[Any]:
            return [_person(*h) if isinstance(h, tuple) else _person(h) for h in self.held]

        async def _principals(org: str, subjects: list[str], **_kw: Any) -> set[str]:
            return {s.lower() for s in subjects if s.lower() in self.ours}

        async def _creator(org: str, namespace: str, **_kw: Any) -> tuple[str, datetime]:
            return CREATOR, BORN  # the registration the sweep reads

        monkeypatch.setattr(grants_repo, "people_page", _people)
        monkeypatch.setattr(grants_repo, "org_principals", _principals)
        monkeypatch.setattr(grants_repo, "registered_creator", _creator)


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> _Grants:
    async def _unrestricted(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(nc, "is_restricted", _unrestricted)
    monkeypatch.setattr(repo_admin, "current_caller", lambda: (CREATOR, ORG))
    return _Grants(monkeypatch)


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def _insert(self: Any, rows: list[dict[str, Any]]) -> None:
        sent.extend(rows)

    monkeypatch.setattr(CodeRepo, "insert_store_rows", _insert)
    monkeypatch.setattr(repo_admin.reg, "read_stores", AsyncMock())
    monkeypatch.setattr(snapshot, "read_stores", AsyncMock())
    # The store registry read at creation (a re-add revives this repository's store) and
    # the bindings a name re-added over an unpurged earlier one kept: both are durable
    # reads this suite's doubles do not answer, and neither is what it tests.
    monkeypatch.setattr(CodeRepo, "store_registry_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(CodeRepo, "drop_member_rows", AsyncMock())
    return sent


async def _add_defaults() -> str:
    """`code.repo.add` with the access it defaults to: standard and open."""
    return await repo_admin._create_store(
        org=ORG,
        namespace=TRUNK,
        repo="acme/widgets",
        git_remote="https://forge.example/acme/widgets.git",
        branch="main",
        classification="standard",
        join_policy="open",
        path_prefixes=[],
        exclude=[],
        exclude_generated=True,
    )


def _trunk(written: list[dict[str, Any]]) -> dict[str, Any]:
    [row] = [r for r in written if r["row_kind"] == stores.MEMBER_ROW]
    return row


async def _the_sweep_says(grants: _Grants) -> bool:
    """What the sweep decides for the trunk once it is registered: the production
    eligibility over the registered entry."""
    row = {
        "org": ORG,
        "namespace": TRUNK,
        "repo": "acme/widgets",
        "git_branch": "main",
        "row_kind": "page",
        "active": True,
        "classification": "standard",
        "join_policy": "open",
        "store_member": 1,
    }
    repos.set_registry_repos([reg.row_to_config(row)], frozenset())
    content_store.use_eligibility(org_rule_readers.only_org_rule_readers)
    grants.held = [*grants.held, CREATOR]  # the registration wrote the creator's admin grant
    return await content_store.member_eligible(ORG, TRUNK)


@pytest.mark.parametrize(
    ("held", "ours", "shared"),
    [
        ([], {CREATOR}, True),  # a creator of the org, nothing else granted
        ([], set(), True),  # a creator the directory cannot place: its own grant, not outside
        (
            [(CREATOR, "ops@acme.example")],
            set(),
            False,
        ),  # a grant given after the registration, not the creator's
        (["user:someone"], {CREATOR}, False),  # a grant left by an earlier index of the name
        (
            [("outsider@other.example", "ops@acme.example")],
            {CREATOR},
            False,
        ),  # another org, granted by an operator
    ],
)
async def test_the_store_decision_of_a_default_add_is_the_sweeps(
    grants: _Grants,
    written: list[dict[str, Any]],
    held: list[str],
    ours: set[str],
    shared: bool,
) -> None:
    """A default (standard, open) add puts the trunk in the store exactly when the sweep
    would keep it there: no create-then-move-out."""
    grants.held, grants.ours = held, ours
    name = await _add_defaults()
    trunk = _trunk(written)
    assert (trunk["store"] == name) is shared
    assert await _the_sweep_says(grants) is shared


class _Dir:
    """loom.namespaces and loom.code_repos as the registration reads and writes them."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.inserted: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        if "loom.code_repos" in sql:
            return {"active": True, "classification": "standard", "join_policy": "open"}
        return self.row

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.extend(rows)


def _entry(**extra: Any) -> Any:
    return repo_config(
        org=ORG,
        namespace=TRUNK,
        repo="acme/widgets",
        git_branch="main",
        source="registry",
        public=True,
        **extra,
    )


def _retired_row() -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": TRUNK,
        "owner_email": "",
        "description": "d",
        "tags": ["code"],
        "active": False,
        "kind": "code",
        "visibility": "private",
        "classification": "standard",
        "join_policy": "open",
        "retention_days": 30,
    }


async def test_an_operator_entry_over_a_retired_row_is_left_alone() -> None:
    client = _Dir(_retired_row())
    cfg = repo_config(org=ORG, namespace=TRUNK, repo="acme/widgets", source="config")
    assert await registry.ensure_registered(cfg, ch=client) is False
    assert client.inserted == []


@pytest.mark.parametrize("store_member", [True, False])
async def test_a_queued_multi_entry_is_planned_for_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, store_member: bool
) -> None:
    """A queued self-service entry with no watermark is selected and planned for the
    bootstrap leg whether it is a member of its repository's store or, after a move-out,
    has content of its own: the pass has no filter on the store."""
    cfg = _entry(
        git_dir=str(tmp_path),
        git_remote="https://forge.example/acme/widgets.git",
        store_member=store_member,
    )
    repos.set_registry_repos([cfg], frozenset())
    assert [c.namespace for c in ingest_pass.selected_repos(ORG, TRUNK)] == [TRUNK]

    async def _no_state(self: Any, *a: Any, **k: Any) -> str:
        return ""

    async def _no_states(self: Any, *a: Any, **k: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(CodeRepo, "get_state", _no_state)
    monkeypatch.setattr(CodeRepo, "get_states", _no_states)
    monkeypatch.setattr(ingest_pass, "fetch_entry", AsyncMock(return_value=True))
    monkeypatch.setattr(ingest_pass, "_publish_clone_head", AsyncMock())
    monkeypatch.setattr("server.code.app.index.registry.ensure_registered", AsyncMock())
    monkeypatch.setattr("server.code.app.index.bootstrap.restrict_if_restricted", AsyncMock())
    monkeypatch.setattr("server.code.app.index.gitrepo.head_sha", AsyncMock(return_value="a" * 40))
    plan = await ingest_pass._run_repo(cfg, CodeIngestResult())
    assert plan is not None and plan.bootstrap is True
