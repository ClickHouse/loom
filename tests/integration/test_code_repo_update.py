"""Per-repository settings on the live registry of the authority the run is configured for
(ClickHouse, or the Postgres head under LOOM_STORAGE_AUTHORITY): an add stores the fields
only the configuration set, `code.repo.update` changes them in place and reseals a rotated
token, and a write over a row that changed since it was read writes nothing."""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.integration.test_code_repo_name_stem import world  # noqa: F401

pytestmark = pytest.mark.asyncio


def _mirror(root: str) -> str:
    return os.path.join(os.path.abspath(root), "mine.git")


@pytest.fixture
def admin_of(world: str) -> Any:  # noqa: F811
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


async def test_an_add_and_an_update_move_the_fields_only_the_configuration_set(
    admin_of: str,
) -> None:
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.settings import settings

    org = admin_of
    mirror = _mirror(settings.code_repos_root)
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=org,
            repo="team-a/api",
            branch="main",
            access_token="first-token",
            forge="forgejo",
            depends_on=["code-zlib"],
            scip_extra_producers=["python"],
            scip_ts_projects=["web"],
            org_readable=True,
            git_dir=mirror,
        )
    )
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and cfg.git_dir == mirror and cfg.org_readable
    assert (cfg.forge, cfg.depends_on) == ("forgejo", ("code-zlib",))
    assert (cfg.scip_extra_producers, cfg.scip_ts_projects) == (("python",), ("web",))

    out = await repo_admin.handle_code_repo_update(
        CodeRepoUpdateInput(
            org=org,
            namespace=added.namespace,
            forge="git",
            depends_on=[],
            org_readable=False,
            access_token="second-token",
            scip_producer="go",
            scip_extra_producers=[],
        )
    )
    assert out.changed == [
        "forge",
        "depends_on",
        "org_readable",
        "access_token",
        "scip_producer",
        "scip_extra_producers",
    ]
    assert out.applies_at_once == ["depends_on", "org_readable"]
    assert "access_token" in out.applies_next_pass
    await reg.refresh_db_repos(force=True)  # read back from the registry, as a restart does
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and not cfg.org_readable and cfg.git_dir == mirror
    assert (cfg.forge, cfg.depends_on, cfg.scip_producer) == ("git", (), "go")
    assert (cfg.github_token, cfg.scip_extra_producers, cfg.scip_ts_projects) == (
        "second-token",
        (),
        ("web",),
    )


async def test_a_write_over_a_row_that_changed_since_it_was_read_writes_nothing(
    admin_of: str,
) -> None:
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    store = CodeRepo()
    read = await store.code_repo_row(org, added.namespace)
    assert read is not None
    assert await store.change_code_repo_fields(read, {"forge": "git"})
    assert not await store.change_code_repo_fields(read, {"forge": "forgejo"})  # `read` is stale
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["forge"] == "git"
