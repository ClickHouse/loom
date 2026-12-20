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
