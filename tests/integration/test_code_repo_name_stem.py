"""Two repositories whose paths end alike sit side by side when the second is added under a
name, and a branch added later follows that name, on the live registry of the authority the
run is configured for (ClickHouse, or the Postgres head under LOOM_STORAGE_AUTHORITY)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    from server.code.app.index import repo_registry as reg
    from server.code.app.index import sandbox
    from server.core.ch import get_client
    from server.identity.store import grants as grants_repo
    from server.settings import settings

    await get_client().connect()
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(sandbox, "_available", True)

    async def remote_ok(*_a: Any, **_k: Any) -> str:
        return "0" * 40

    async def insert_grant(_row: dict[str, Any], **_k: Any) -> None:
        return None

    monkeypatch.setattr(reg, "remote_has_branch", remote_ok)
    monkeypatch.setattr(grants_repo, "insert_row", insert_grant)
    reg.reset_for_tests()
    # A test's own database has no sender process: under the Postgres authority a write
    # waits for its rows to land in the mirror, so one pass of it runs beside the test.
    from server.core import pg, pg_code_repos, pg_mirrors

    async def sender() -> None:
        while True:
            for table in pg_mirrors.tables():
                await pg_mirrors.send_pass(table)
            await asyncio.sleep(0.1)

    pump = None
    if pg.enabled():
        pg_code_repos.register_mirror()
        pump = asyncio.create_task(sender())
    yield unique_org("name-stem")
    if pump is not None:
        pump.cancel()
    reg.reset_for_tests()


async def test_a_named_add_and_a_later_branch_sit_beside_a_repository_of_the_same_last_name(
    world: str,
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.api.models_repos import CodeRepoAddBranchInput, CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from server.core.errors import ValidationError
    from server.operations.base import Role

    org = world
    set_current_auth(
        AuthInfo(
            subject="ops@x",
            org=org,
            namespaces=("*",),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=True,
        )
    )
    try:
        first = await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
        )
        assert first.namespace == "code-api"
        with pytest.raises(ValidationError):  # without a name the second is refused
            await repo_admin.handle_code_repo_add(
                CodeRepoAddInput(org=org, repo="team-b/api", branch="main")
            )
        second = await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=org, repo="team-b/api", branch="main", name="api-b")
        )
        assert second.namespace == "code-api-b"
        await CodeRepo().set_state(org, "code-api-b", "git_head", "b" * 40)
        later = await repo_admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=org, namespace="code-api-b", branch="dev")
        )
    finally:
        set_current_auth(None)
    assert later.namespace == "code-api-b-dev"
    await reg.refresh_db_repos(force=True)  # read back from the registry, as a restart does
    stems = {
        ns: getattr(repo_for_namespace(org, ns), "name_stem", None)
        for ns in ("code-api", "code-api-b", "code-api-b-dev")
    }
    assert stems == {"code-api": "", "code-api-b": "api-b", "code-api-b-dev": "api-b"}


@pytest.fixture
def as_platform_admin(world: str) -> Any:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="ops@x",
            org=world,
            namespaces=("*",),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=True,
        )
    )
    yield world
    set_current_auth(None)


def _pause_register_of(monkeypatch: pytest.MonkeyPatch, stem: str) -> tuple[asyncio.Event, Any]:
    """Hold the add whose name is `stem` just before `_register`, after its own checks passed;
    the returned event is set once it waits, and `.go` lets it go on."""
    from server.code.app import repo_admin

    real = repo_admin._register
    reached, go = asyncio.Event(), asyncio.Event()

    async def paused(**kw: Any) -> Any:
        if kw["name_stem"] == stem:
            reached.set()
            await go.wait()
        return await real(**kw)

    monkeypatch.setattr(repo_admin, "_register", paused)
    return reached, go


async def test_two_adds_of_one_branch_under_different_names_make_one_index(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.core.errors import ValidationError

    org = as_platform_admin
    reached, go = _pause_register_of(monkeypatch, "left")
    left = asyncio.create_task(
        repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="left")
        )
    )
    await asyncio.wait_for(reached.wait(), 30)
    right = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="right")
    )
    assert right.namespace == "code-right"
    go.set()
    with pytest.raises(ValidationError) as refused:
        await left
    assert refused.value.to_detail()["code"] == "REPO_EXISTS"
    await reg.refresh_db_repos(force=True)
    assert repo_for_namespace(org, "code-left") is None
    assert repo_for_namespace(org, "code-right") is not None
    assert await reg.active_count(org) == 1


async def test_two_branch_adds_of_one_branch_from_differently_named_entries_make_one_index(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_repos import CodeRepoAddBranchInput, CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from server.core.errors import ValidationError

    org = as_platform_admin
    one = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="left")
    )
    two = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="dev", name="right")
    )
    for ns in (one.namespace, two.namespace):
        await CodeRepo().set_state(org, ns, "git_head", "b" * 40)
    reached, go = _pause_register_of(monkeypatch, "left")
    left = asyncio.create_task(
        repo_admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=org, namespace=one.namespace, branch="feat")
        )
    )
    await asyncio.wait_for(reached.wait(), 30)
    right = await repo_admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=org, namespace=two.namespace, branch="feat")
    )
    go.set()
    with pytest.raises(ValidationError) as refused:
        await left
    assert refused.value.to_detail()["code"] == "REPO_EXISTS"
    await reg.refresh_db_repos(force=True)
    assert repo_for_namespace(org, right.namespace) is not None
    assert repo_for_namespace(org, "code-left-feat") is None
    assert await reg.active_count(org) == 3


async def test_a_registry_read_that_fails_under_the_claim_refuses_the_add(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index import repos as domain
    from server.core import pg, pg_code_repos
    from server.core.errors import GrantBusyError, ValidationError

    org = as_platform_admin
    reached, go = _pause_register_of(monkeypatch, "left")
    left = asyncio.create_task(
        repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="left")
        )
    )
    await asyncio.wait_for(reached.wait(), 30)
    await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="right")
    )
    # This process's snapshot is the empty one `left` last read, and the next read times out.
    domain.set_registry_repos([], frozenset())
    monkeypatch.setattr(reg, "_cursor", None)
    owner: Any = pg_code_repos
    if not pg.enabled():
        from server.code.store.index import CodeRepo

        owner = CodeRepo
    name = "registry_rows"
    real = getattr(owner, name)
    failed: list[bool] = []

    async def times_out_once(*a: Any, **k: Any) -> Any:
        if not failed:
            failed.append(True)
            raise TimeoutError
        return await real(*a, **k)

    monkeypatch.setattr(owner, name, times_out_once)
    go.set()
    with pytest.raises(GrantBusyError):
        await left
    assert failed == [True]
    assert await reg.active_count(org) == 1
    with pytest.raises(ValidationError) as again:
        await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="left")
        )
    assert again.value.to_detail()["code"] == "REPO_EXISTS"
    assert await reg.active_count(org) == 1
