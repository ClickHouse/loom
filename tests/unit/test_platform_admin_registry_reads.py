"""An org-wide rollup reads the repository registry once per org, not once per namespace.

A platform admin's check at writer or above on a namespace no claim or grant covers is
covered unless the namespace is a repository, read from the registry at the check
(`authz._platform_covers`). A rollup that asks that check over many namespaces
(`learnings.quality` with no namespace, `skills.reach`) reads the org's repositories in
one statement (`directory.repositories_read_once`). These tests count the registry
statements, compare every caller's answers with the checks made one namespace at a
time, and run the point read and the org read on clickhouse-local.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.context import OrgScopeFilter
from server.auth.jwt import AuthInfo
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from server.core import grant_cache
from server.core.errors import BackendUnavailableError
from server.identity.app import namespace_classification as classification
from server.memory.api.models_learnings import LearningsQualityInput
from server.operations.base import Role, grant_rank
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

ORG = "acme"
CONFIGURED = "code-configured"  # an operator's entry: a repository with no registry read
# The org's registry, one merged row per namespace: a repository added from the page, a
# maintainer's access row and a removed repository, which are none.
REGISTRY = {
    "repo-page": {"active": True, "row_kind": "page"},
    "repo-access": {"active": True, "row_kind": "access"},
    "repo-removed": {"active": False, "row_kind": "page"},
}
NAMES = ["team-a", "repo-page", "team-b", "repo-access", "repo-removed", CONFIGURED]

pytestmark = pytest.mark.registry_rows


class _Registry:
    """A client holding `REGISTRY`: it answers the point read and the org read from it,
    any other statement with no row, and keeps every statement on loom.code_repos."""

    def __init__(self) -> None:
        self.reads: list[str] = []
        self.down = False

    def _read(self, sql: str) -> bool:
        if "loom.code_repos" not in sql:
            return False
        self.reads.append(sql)
        if self.down:
            raise OSError("registry down")
        return True

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        if not self._read(sql) or params.get("org") != ORG:
            return None
        return REGISTRY.get(params["ns"])

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if not self._read(sql) or (params or {}).get("org") != ORG:
            return []
        return [
            {"namespace": ns}
            for ns, row in REGISTRY.items()
            if row["active"] and row["row_kind"] != "access"
        ]


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    entry = repo_config(org=ORG, namespace=CONFIGURED, repo="acme/configured")
    monkeypatch.setattr(
        repos, "config_entry", lambda org, ns: entry if (org, ns) == (ORG, CONFIGURED) else None
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [entry])
    monkeypatch.setattr(classification, "restricted_set", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    fake = _Registry()
    monkeypatch.setattr("server.core.ch.get_client", lambda: fake)
    return fake


def _platform_admin() -> AuthInfo:
    # A dashboard session's claim names only the person's own namespace.
    return principal(Role.PLATFORM_ADMIN, org=ORG, namespaces=("personal",), service_account=False)


# Not a repository to platform authority: no row, an access row, a removed row.
PLATFORM_ADMIN_SEES = ["team-a", "team-b", "repo-access", "repo-removed"]


async def test_a_platform_admins_quality_rollup_reads_the_registry_once(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import context
    from server.memory.app.learnings import handle_learnings_quality
    from server.memory.store import learnings as learnings_repo

    kept: list[list[str] | None] = []

    async def quality(where: str, params: dict[str, Any], private: list[str] | None) -> list:
        kept.append(private)
        return []

    monkeypatch.setattr(
        context, "resolve_org_scope", AsyncMock(return_value=OrgScopeFilter(True, "", {}))
    )
    monkeypatch.setattr(
        learnings_repo, "private_candidate_namespaces", AsyncMock(return_value=NAMES)
    )
    monkeypatch.setattr(learnings_repo, "quality_by_namespace", quality)
    with acting_as(_platform_admin()):
        await handle_learnings_quality(LearningsQualityInput(org=ORG, source_kind=None))
    assert kept == [PLATFORM_ADMIN_SEES]
    assert len(registry.reads) == 1


async def test_a_platform_admins_skill_reach_reads_the_registry_once(registry: _Registry) -> None:
    from server.identity.app import skills

    with acting_as(_platform_admin()):
        readable, writable, administered = await skills.reach(ORG, NAMES, admin=True)
    assert readable == NAMES  # platform authority reads every repository
    assert writable == administered == set(PLATFORM_ADMIN_SEES)
    assert len(registry.reads) == 1


def _member() -> AuthInfo:
    return principal(Role.WRITER, org=ORG, namespaces=("*",), service_account=False)


def _scoped() -> AuthInfo:
    return principal(
        Role.ADMIN,
        org=ORG,
        namespaces=("team-a", "repo-page"),
        ns_roles=(("team-a", "admin"), ("repo-page", "viewer")),
        service_account=False,
    )


def _org_admin() -> AuthInfo:
    return principal(Role.ORG_ADMIN, org=ORG, namespaces=("*",), service_account=False)


ADMIN_GRANTS = {"team-b": grant_rank("admin"), "repo-page": grant_rank("admin")}


@pytest.mark.parametrize(
    ("caller", "grants", "sees", "reads"),
    [
        (_platform_admin, {}, PLATFORM_ADMIN_SEES, 1),
        # A grant admits a platform admin before the registry is asked.
        (
            _platform_admin,
            ADMIN_GRANTS,
            ["team-a", "repo-page", "team-b", "repo-access", "repo-removed"],
            1,
        ),
        # A member's admin grants decide, a repository's included; the scoped token's
        # own roles; an org admin's `*` claim covers every namespace. None reads the
        # registry: platform authority is never asked for them.
        (_member, ADMIN_GRANTS, ["repo-page", "team-b"], 0),
        (_scoped, {}, ["team-a"], 0),
        (_org_admin, {}, NAMES, 0),
    ],
)
async def test_each_caller_sees_what_its_checks_one_by_one_see(
    registry: _Registry,
    monkeypatch: pytest.MonkeyPatch,
    caller: Any,
    grants: dict[str, int],
    sees: list[str],
    reads: int,
) -> None:
    from server.memory.app.learning_access import (
        private_candidates_visible,
        private_candidates_visible_in,
    )

    held = grant_cache.GrantMap(grants)
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=held))
    with acting_as(caller()):
        one_by_one = [ns for ns in NAMES if await private_candidates_visible(ORG, ns)]
        point_reads = len(registry.reads)
        assert await private_candidates_visible_in(ORG, NAMES) == one_by_one == sees
    assert len(registry.reads) - point_reads == reads


async def test_an_unreadable_registry_answers_the_rollup_a_retry(registry: _Registry) -> None:
    """As a check one namespace at a time does: a 503, never the namespaces passed over."""
    from server.memory.app.learning_access import private_candidates_visible_in

    registry.down = True
    with acting_as(_platform_admin()), pytest.raises(BackendUnavailableError):
        await private_candidates_visible_in(ORG, NAMES)


async def test_no_check_outside_the_rollup_answers_from_its_read(registry: _Registry) -> None:
    """The org's set ends with the call: a check after it reads its row at the check, and
    the next rollup reads the org again."""
    from server.auth.directory import repositories_read
    from server.memory.app.learning_access import (
        private_candidates_visible,
        private_candidates_visible_in,
    )

    with acting_as(_platform_admin()):
        await private_candidates_visible_in(ORG, NAMES)
        assert repositories_read() is None
        assert await private_candidates_visible(ORG, "team-a")
        await private_candidates_visible_in(ORG, NAMES)
    point_reads = ["namespace = {ns:String}" in sql for sql in registry.reads]
    assert point_reads == [False, True, False]  # the org read, the point read, the org read


async def test_the_org_read_reads_no_registry_with_self_service_off(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the point read: with self-service off the snapshot reads no registry either."""
    from server.code.app.index import repo_registry

    assert await repo_registry.registered_namespaces(ORG) == {"repo-page"}
    assert len(registry.reads) == 1
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    assert await repo_registry.registered_namespaces(ORG) == frozenset()
    assert len(registry.reads) == 1


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

_COLUMNS = "org, namespace, repo, git_remote, git_branch, row_kind, active, version"


def _row(org: str, ns: str, kind: str, active: bool, version: int) -> str:
    return (
        f"INSERT INTO loom.code_repos ({_COLUMNS}) VALUES "
        f"('{org}', '{ns}', 'acme/r', 'https://example.com/acme/r', 'main', '{kind}', "
        f"{str(active).lower()}, {version})"
    )


@needs_clickhouse
async def test_the_org_read_agrees_with_the_point_read_on_clickhouse() -> None:
    """Merges are stopped, so each insert stays its own part and only `FINAL` decides
    which version counts."""
    ch = LocalCH(
        ddl("code_repos"),
        "SYSTEM STOP MERGES loom.code_repos",
        _row(ORG, "repo-page", "page", True, 1),
        _row(ORG, "repo-unkinded", "", True, 1),
        _row(ORG, "repo-access", "access", True, 1),
        _row(ORG, "repo-removed", "page", True, 1),
        _row(ORG, "repo-removed", "page", False, 2),
        _row(ORG, "repo-readded", "page", False, 1),
        _row(ORG, "repo-readded", "page", True, 2),
        _row("other", "repo-elsewhere", "page", True, 1),
    )
    store = CodeRepo(ch)
    found = await store.registered_repository_namespaces(ORG)
    assert found == {"repo-page", "repo-unkinded", "repo-readded"}
    for ns in ("repo-page", "repo-unkinded", "repo-access", "repo-removed", "repo-readded"):
        assert await store.is_registered_repository(ORG, ns) is (ns in found)
    for ns in ("team", "repo-elsewhere"):
        assert await store.is_registered_repository(ORG, ns) is False and ns not in found
