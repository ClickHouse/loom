"""Per-repository settings on the live registry of the authority the run is configured for
(ClickHouse, or the Postgres head under LOOM_STORAGE_AUTHORITY): an add stores the fields
only the configuration set, `code.repo.update` changes them in place and reseals a rotated
token, and a write over a row that changed since it was read writes nothing."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.repo_registry import remote_has_branch
from tests.integration.test_code_repo_name_stem import world  # noqa: F401

pytestmark = pytest.mark.asyncio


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
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace

    org = admin_of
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
        )
    )
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and cfg.org_readable
    assert (cfg.forge, cfg.depends_on) == ("forgejo", ("code-zlib",))
    assert (cfg.scip_extra_producers, cfg.scip_ts_projects) == (("python",), ("web",))

    # The rotation reads the remote through the real `remote_has_branch` (the add's stub
    # is put back); only the `git ls-remote` under it is replaced, by its own signature.
    async def ls_remote(
        repo: str,
        token: str,
        flag: str,
        *refs: str,
        timeout_s: float,
        by_path: bool,
        git_remote: str = "",
        proxy_identity: str = "",
    ) -> str:
        assert (token, refs, by_path) == ("second-token", ("refs/heads/main",), False)
        return f"{'a' * 40}\trefs/heads/main\n"

    monkeypatch.setattr(reg, "remote_has_branch", remote_has_branch)
    monkeypatch.setattr(reg, "_ls_remote", ls_remote)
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
    assert cfg is not None and not cfg.org_readable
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


async def test_an_update_refuses_a_namespace_another_repository_took_before_its_claim(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """acme/api and tools/api share their last segment, so both are named `code-api`: when
    the entry the update read is replaced by tools/api's before the account claim is taken,
    the update writes nothing and names the replacement, rather than changing tools/api's
    row and answering for acme/api."""
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.core.errors import ValidationError

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="acme/api", branch="main", forge="forgejo")
    )
    assert added.namespace == "code-api"
    store = CodeRepo()
    read_first = repo_admin._require_updatable

    async def replaced_before_the_claim(input: CodeRepoUpdateInput) -> Any:
        cfg = await read_first(input)
        row = await store.code_repo_row(org, added.namespace)
        assert row is not None and cfg.repo == "acme/api"
        assert await store.change_code_repo_fields(row, {"repo": "tools/api"})
        return cfg

    monkeypatch.setattr(repo_admin, "_require_updatable", replaced_before_the_claim)
    with pytest.raises(ValidationError, match="tools/api") as refused:
        await repo_admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=org, namespace=added.namespace, forge="git")
        )
    assert refused.value.to_detail()["code"] == "NOT_A_REPO"
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and (now["repo"], now["forge"]) == ("tools/api", "forgejo")


async def test_an_update_refuses_a_compiler_tier_for_an_entry_another_instance_indexes(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """acme/api at main added with indexer external: the compiler tier skips it on every
    pass and its indexer builds the index from its own entry, so `scip_producer` is refused
    and the row keeps what the add stored."""
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.domain.index.repos import externally_indexed, repo_for_namespace
    from server.core.errors import ValidationError
    from server.settings import settings

    monkeypatch.setattr(settings, "code_paths_apply_enabled", True)
    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="acme/api", branch="main", indexer="external")
    )
    with pytest.raises(ValidationError, match="takes no scip_producer") as refused:
        await repo_admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=org, namespace=added.namespace, scip_producer="go")
        )
    assert refused.value.to_detail()["code"] == "INDEXED_ELSEWHERE"
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and externally_indexed(cfg) and cfg.scip_producer == ""


@pytest.mark.parametrize(
    "field",
    [{"scip_producer": "go"}, {"access_token": "second-token"}],
    ids=lambda f: next(iter(f)),
)
async def test_an_update_checks_the_entry_its_claim_reads_not_the_one_read_before_it(
    admin_of: str, monkeypatch: pytest.MonkeyPatch, field: dict[str, str]
) -> None:
    """acme/api at main, indexed here when the update reads it, and turned external (same
    repository, branch and remote) before the account claim is taken: the update decides on
    the row it reads under the claim, so it refuses the compiler tier or the token as for
    any external entry, reads no remote and leaves the row as it stands."""
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.store.index import CodeRepo
    from server.core.errors import ValidationError

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="acme/api", branch="main")
    )
    store = CodeRepo()
    read_first = repo_admin._require_updatable

    async def external_before_the_claim(input: CodeRepoUpdateInput) -> Any:
        cfg = await read_first(input)
        row = await store.code_repo_row(org, added.namespace)
        assert row is not None and cfg.indexer == "local"
        assert await store.change_code_repo_fields(row, {"indexer": "external"})
        return cfg

    async def no_remote(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("an external entry's remote is never read here")

    monkeypatch.setattr(repo_admin, "_require_updatable", external_before_the_claim)
    monkeypatch.setattr(reg, "remote_has_branch", no_remote)
    with pytest.raises(ValidationError, match="takes no") as refused:
        await repo_admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=org, namespace=added.namespace, **field)
        )
    assert refused.value.to_detail()["code"] == "INDEXED_ELSEWHERE"
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["indexer"] == "external"
    assert (now["scip_producer"] or "", now["github_token_enc"] or "") == ("", "")


async def test_a_changed_typescript_project_list_is_indexed_at_the_next_pass(
    admin_of: str,
) -> None:
    """A TypeScript entry for `web`, its branch head and tier watermark both at A; the
    update to `web` and `tools` without a new commit makes the tier's next pass run, in full,
    rather than find its watermark current and leave `tools` unindexed."""
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from server.code.workers import scip_ts_delta

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=org,
            repo="team-a/web",
            branch="main",
            scip_producer="typescript",
            scip_ts_projects=["web"],
        )
    )
    store = CodeRepo()
    head = "a" * 40
    await store.set_state(org, added.namespace, "git_head", head)
    await store.set_state(org, added.namespace, scip_ts_delta.WATERMARK, head)
    out = await repo_admin.handle_code_repo_update(
        CodeRepoUpdateInput(org=org, namespace=added.namespace, scip_ts_projects=["web", "tools"])
    )
    assert out.applies_next_pass == ["scip_ts_projects"]
    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and cfg.scip_ts_projects == ("web", "tools")

    # The tier's own pass over the entry: past its watermark check, it stops at the
    # checkout (none here) instead of returning with the tier called current.
    result = scip_ts_delta.CodeScipTsDeltaResult()
    await scip_ts_delta._run_repo(store, cfg, result)
    assert result.skipped and "missing" in result.skipped[0], result.skipped
    assert await store.get_state(org, added.namespace, scip_ts_delta.WATERMARK) in ("", None)
