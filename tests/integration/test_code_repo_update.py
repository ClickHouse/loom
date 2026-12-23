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


def _ts_pass_runs_without_tools(
    monkeypatch: pytest.MonkeyPatch, target: str, during: Any = None
) -> list[tuple[str, tuple[str, ...]]]:
    """The TypeScript tier's `_run_repo` with its checkout, dependencies and harness
    stood in for: the harness records (base, projects), runs `during` (a write made while
    the pass runs) and writes no delta, the window with no TypeScript change."""
    from pathlib import Path
    from unittest.mock import AsyncMock

    from server.code.workers import scip_ts_delta as w

    runs: list[tuple[str, tuple[str, ...]]] = []

    async def harness(checkout, base, head, delta_path, projects, *, paths, cfg):
        runs.append((base, tuple(projects)))
        if during is not None:
            await during()

    monkeypatch.setattr(w, "compiler_target", AsyncMock(return_value=target))
    monkeypatch.setattr(w, "_resolve_paths", lambda cfg: (Path("/nonexistent"), Path("/x"), None))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_lockfile_changed", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "_harness_env", lambda *a: {})
    monkeypatch.setattr(w, "prepare_dependencies", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    return runs


async def _typescript_entry(org: str) -> tuple[Any, Any]:
    """A TypeScript entry for `web`, its tier watermark at A, the branch at B."""
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from server.code.workers import scip_ts_delta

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
    await store.set_state(org, added.namespace, "git_head", "b" * 40)
    await store.set_state(org, added.namespace, scip_ts_delta.WATERMARK, "a" * 40)
    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and cfg.scip_ts_projects == ("web",)
    return store, cfg


async def _next_pass_indexes_tools(store: Any, cfg: Any, runs: list[Any]) -> None:
    """The watermark the late pass left is empty, and the next pass, its snapshot
    current, indexes `web` and `tools` in full."""
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.workers import scip_ts_delta

    assert await store.get_state(cfg.org, cfg.namespace, scip_ts_delta.WATERMARK) in ("", None)
    await reg.refresh_db_repos(force=True)
    now = repo_for_namespace(cfg.org, cfg.namespace)
    assert now is not None
    await scip_ts_delta._run_repo(store, now, scip_ts_delta.CodeScipTsDeltaResult())
    assert runs[-1] == ("--full", ("web", "tools"))
    assert await store.get_state(cfg.org, cfg.namespace, scip_ts_delta.WATERMARK) == "b" * 40


async def test_a_project_list_changed_while_a_typescript_pass_runs_is_indexed_next(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass indexing `web` from A to B; while it runs, the update to `web` and `tools`
    clears the watermark. The pass's own watermark write does not stand for the new list:
    the next pass indexes `tools`."""
    from server.code.api.models_repos import CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.workers import scip_ts_delta

    store, cfg = await _typescript_entry(admin_of)

    async def update() -> None:
        await repo_admin.handle_code_repo_update(
            CodeRepoUpdateInput(
                org=cfg.org, namespace=cfg.namespace, scip_ts_projects=["web", "tools"]
            )
        )

    runs = _ts_pass_runs_without_tools(monkeypatch, "b" * 40, during=update)
    await scip_ts_delta._run_repo(store, cfg, scip_ts_delta.CodeScipTsDeltaResult())
    assert runs == [("a" * 40, ("web",))]
    await _next_pass_indexes_tools(store, cfg, runs)


async def test_a_pass_on_a_snapshot_older_than_the_update_leaves_the_new_list_due(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The update to `web` and `tools` lands first; a pass whose registry snapshot still
    names `web` alone runs in full on that list. Its watermark write does not stand for
    the new list: the next pass indexes `tools`."""
    from server.code.api.models_repos import CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.workers import scip_ts_delta

    store, cfg = await _typescript_entry(admin_of)
    await repo_admin.handle_code_repo_update(
        CodeRepoUpdateInput(org=cfg.org, namespace=cfg.namespace, scip_ts_projects=["web", "tools"])
    )
    runs = _ts_pass_runs_without_tools(monkeypatch, "b" * 40)
    await scip_ts_delta._run_repo(store, cfg, scip_ts_delta.CodeScipTsDeltaResult())
    assert runs == [("--full", ("web",))]
    await _next_pass_indexes_tools(store, cfg, runs)
