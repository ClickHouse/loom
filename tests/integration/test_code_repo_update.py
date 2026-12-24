"""Per-repository settings on the live registry of the authority the run is configured for
(ClickHouse, or the Postgres head under LOOM_STORAGE_AUTHORITY): an add stores the fields
only the configuration set (the operator entry's directories, further branches, PR-heads
switch, trunk mark and vector source among them), `code.repo.update` changes them in place
and reseals a rotated token, refuses what the compiler tiers index, and a write over a row
that changed since it was read writes nothing."""

from __future__ import annotations

import asyncio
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
        )
    )
    assert out.changed == ["forge", "depends_on", "org_readable", "access_token"]
    assert out.applies_at_once == ["depends_on", "org_readable"]
    assert "access_token" in out.applies_next_pass
    await reg.refresh_db_repos(force=True)  # read back from the registry, as a restart does
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and not cfg.org_readable
    assert (cfg.forge, cfg.depends_on, cfg.github_token) == ("git", (), "second-token")
    assert (cfg.scip_extra_producers, cfg.scip_ts_projects) == (("python",), ("web",))


async def test_an_update_turns_org_readable_on_only_once_the_whole_fleet_has_the_column(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails where an entry is made org-readable while a process of the previous build is
    live: its add over the entry, once removed, would leave the next repository so. A
    change of another field, and turning it off, ask nothing of the fleet."""
    from unittest.mock import AsyncMock

    from server.auth import machines
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.core.errors import OverloadedError

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    call = {"org": org, "namespace": added.namespace}
    with monkeypatch.context() as rollout:
        rollout.setattr(machines, "fleet_state", AsyncMock(return_value=False))
        with pytest.raises(OverloadedError) as refused:
            await repo_admin.handle_code_repo_update(
                CodeRepoUpdateInput(**call, forge="git", org_readable=True)
            )
        assert refused.value.to_detail()["reason"] == "rollout_incomplete"
        row = await CodeRepo().code_repo_row(org, added.namespace)
        assert row is not None and not row["org_readable"] and (row["forge"] or "") == ""
        await repo_admin.handle_code_repo_update(
            CodeRepoUpdateInput(**call, forge="git", org_readable=False)
        )
    out = await repo_admin.handle_code_repo_update(CodeRepoUpdateInput(**call, org_readable=True))
    assert out.changed == ["org_readable"]


async def test_an_update_is_listed_at_once_past_a_lagging_replica(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's repro: a replica answers ordinary registry reads with the row before
    the write. Fails when an update that says `depends_on` applies at once leaves this
    process listing the old value (the Postgres head has no lagging read)."""
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from server.core.ch import sequential_reads_active

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    before = await CodeRepo().registry_rows()
    real = CodeRepo.registry_rows

    async def lagging(self: Any, *a: Any, **k: Any) -> Any:
        return await real(self, *a, **k) if sequential_reads_active() else before

    monkeypatch.setattr(CodeRepo, "registry_rows", lagging)
    out = await repo_admin.handle_code_repo_update(
        CodeRepoUpdateInput(org=org, namespace=added.namespace, depends_on=["code-lib"])
    )
    assert out.applies_at_once == ["depends_on"]
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None and cfg.depends_on == ("code-lib",)


async def test_a_write_over_a_row_that_changed_since_it_was_read_writes_nothing(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's repro: the writer's clock one below the version read, and the row
    read used twice. The second write finds a version other than the one it read, so it
    answers False and the first change stands, rather than being credited with it."""
    from types import SimpleNamespace

    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.code.store.index import code_repos as store_module

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    store = CodeRepo()
    read = await store.code_repo_row(org, added.namespace)
    assert read is not None
    seen = int(read["version"])
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time_ns=lambda: seen - 1))
    assert await store.change_code_repo_fields(read, {"forge": "git"})
    assert not await store.change_code_repo_fields(read, {"forge": "forgejo"})  # `read` is stale
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["forge"] == "git" and int(now["version"]) > seen


async def test_an_update_keeps_the_time_the_registrar_orders_the_row_by(admin_of: str) -> None:
    """`updated_at` orders the registry row against the directory row: the registrar takes
    the access of a registry row newer than it. A change of `forge` sets no access, so a
    row an hour old stays an hour old. Fails when the write stores its own time."""
    from datetime import timedelta

    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.core import pg

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    store = CodeRepo()
    stored = await store.code_repo_row(org, added.namespace)
    assert stored is not None
    if pg.enabled():
        async with pg.transaction() as conn:
            await conn.execute(
                "UPDATE loom.code_repos SET updated_at = updated_at - interval '1 hour' "
                "WHERE org = $1",
                org,
            )
    else:
        hour_back = stored["updated_at"] - timedelta(hours=1)
        await store.insert_code_repo_row(
            {**stored, "updated_at": hour_back, "version": int(stored["version"]) + 1}
        )
    before = await store.code_repo_row(org, added.namespace)
    assert before is not None and before["updated_at"] < stored["updated_at"]
    assert await store.change_code_repo_fields(before, {"forge": "git"})
    after = await store.code_repo_row(org, added.namespace)
    assert after is not None and after["forge"] == "git"
    assert after["updated_at"] == before["updated_at"]


async def test_a_write_that_lands_nothing_answers_false(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row moves on between the read and the write: the write lands no row, and it
    answers so, as the Postgres UPDATE that matches nothing does, so no change is reported
    or journaled for it."""
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.core import pg, pg_code_repos

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    store = CodeRepo()
    read = await store.code_repo_row(org, added.namespace)
    assert read is not None
    seen = int(read["version"])
    if pg.enabled():
        change = pg_code_repos.change_fields

        async def moved_first(o: str, ns: str, changes: Any, *, version: int) -> bool:
            assert await change(o, ns, {"forge": "gitlab"}, version=version)
            return await change(o, ns, changes, version=version)

        monkeypatch.setattr(pg_code_repos, "change_fields", moved_first)
    else:
        execute = store._ch.execute
        moved = {"org": org, "ns": added.namespace, "seen": seen, "v": seen + 1_000_000}

        async def moved_first(sql: str, params: Any = None, **kw: Any) -> int:
            if sql.lstrip().startswith("INSERT INTO loom.code_repos"):
                await execute(
                    """
                    INSERT INTO loom.code_repos
                    SELECT * REPLACE ('gitlab' AS forge, toUInt64({v:UInt64}) AS version)
                    FROM (
                        SELECT * FROM loom.code_repos FINAL
                        WHERE org = {org:String} AND namespace = {ns:String}
                          AND version = {seen:UInt64}
                    )
                    """,
                    moved,
                    dedup=False,
                )
            return await execute(sql, params, **kw)

        monkeypatch.setattr(store._ch, "execute", moved_first)
    assert not await store.change_code_repo_fields(read, {"forge": "git"})
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["forge"] == "gitlab"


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


async def test_an_update_refuses_a_replacement_fetched_from_another_remote_into_its_mirror(
    admin_of: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The reviewer's repro: the alias acme/api at main with the named mirror `api.git`,
    whose remote moves from team-a/api to team-b/api before the account claim is taken.
    Name, branch and mirror read as before; the remote does not, so the update writes
    nothing and the replacement stays as it stands."""
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.store.index import CodeRepo
    from server.core.errors import ValidationError
    from server.settings import settings

    org, root = admin_of, str(tmp_path)
    monkeypatch.setattr(settings, "code_repos_root", root)
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=org,
            repo="team-a/api",
            repo_name="acme/api",
            branch="main",
            git_dir=f"{root}/api.git",
        )
    )
    store = CodeRepo()
    read_first = repo_admin._require_updatable
    other = reg.remote_for("team-b/api")

    async def replaced_before_the_claim(input: CodeRepoUpdateInput) -> Any:
        cfg = await read_first(input)
        row = await store.code_repo_row(org, added.namespace)
        assert row is not None and cfg.git_remote != other
        assert await store.change_code_repo_fields(row, {"git_remote": other})
        return cfg

    monkeypatch.setattr(repo_admin, "_require_updatable", replaced_before_the_claim)
    with pytest.raises(ValidationError, match="from the remote this update read") as refused:
        await repo_admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=org, namespace=added.namespace, forge="git")
        )
    assert refused.value.to_detail()["code"] == "NOT_A_REPO"
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None
    assert (now["repo"], now["git_dir"], now["git_remote"]) == (
        "acme/api",
        f"{root}/api.git",
        other,
    )
    assert (now["forge"] or "") == ""


async def test_an_update_checks_the_entry_its_claim_reads_not_the_one_read_before_it(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """acme/api at main, indexed here when the update reads it, and turned external (same
    repository, branch and remote) before the account claim is taken: the update decides on
    the row it reads under the claim, so it refuses the token as for any external entry,
    reads no remote and leaves the row as it stands."""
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
            CodeRepoUpdateInput(org=org, namespace=added.namespace, access_token="second-token")
        )
    assert refused.value.to_detail()["code"] == "INDEXED_ELSEWHERE"
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["indexer"] == "external"
    assert (now["github_token_enc"] or "") == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scip_producer", "go"),
        ("scip_extra_producers", ["python"]),
        ("scip_ts_projects", ["web", "tools"]),
    ],
)
async def test_an_update_refuses_what_the_compiler_tiers_index(
    admin_of: str, field: str, value: Any
) -> None:
    """A TypeScript entry for `web`, its tier watermark at A: the compiler tiers and their
    projects decide what is indexed, so an update naming one is refused as remove and add,
    and the row and the watermark stay as the add and the tier left them."""
    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoUpdateInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.code.workers import scip_ts_delta
    from server.core.errors import ValidationError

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
    await store.set_state(org, added.namespace, scip_ts_delta.WATERMARK, "a" * 40)
    with pytest.raises(ValidationError, match="remove the repository") as refused:
        await repo_admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=org, namespace=added.namespace, **{field: value})
        )
    assert refused.value.to_detail()["code"] == "REMOVE_AND_ADD"
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["scip_producer"] == "typescript"
    assert (list(now["scip_extra_producers"]), list(now["scip_ts_projects"])) == ([], ["web"])
    assert await store.get_state(org, added.namespace, scip_ts_delta.WATERMARK) == "a" * 40


async def test_an_add_and_a_branch_store_what_an_operator_entry_declares(
    admin_of: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Fails where `code.repo.add` or `code.repo.add_branch` drops what an operator's entry
    declares: the mirror and checkout a platform admin names (stored resolved), the further
    branches, the pull-request heads switch, the trunk mark and the namespace whose vectors
    the first index copies, each read back from the registry of the run's authority."""
    from server.code.api.models_repos import CodeRepoAddBranchInput, CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import (
        configured_repos,
        repo_for_namespace,
        repository_trunk,
    )
    from server.code.store.index import CodeRepo
    from server.settings import settings

    org, root = admin_of, str(tmp_path)
    monkeypatch.setattr(settings, "code_repos_root", root)
    lib = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/lib", branch="main")
    )
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=org,
            repo="team-a/api",
            branch="develop",
            git_dir=f"{root}/sub/../api.git/",
            scip_checkout_dir=f"{root}/checkout-api",
            git_extra_branches=" release/*, hotfix/* ",
            git_fetch_pr_heads=False,
            trunk=True,
            embed_reuse_from=lib.namespace,
        )
    )
    await CodeRepo().set_state(org, added.namespace, "git_head", "b" * 40)
    # Rows store their time to the second, and two trunks registered in one second leave
    # the repository with none.
    await asyncio.sleep(1.1)
    branch = await repo_admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=org,
            namespace=added.namespace,
            branch="main",
            scip_checkout_dir=f"{root}/checkout-api-main",
            embed_reuse_from="",
        )
    )
    await reg.refresh_db_repos(force=True)  # read back from the registry, as a restart does
    cfg = repo_for_namespace(org, added.namespace)
    assert cfg is not None
    assert (cfg.git_dir, cfg.scip_checkout_dir) == (f"{root}/api.git", f"{root}/checkout-api")
    assert (cfg.git_extra_branches, cfg.git_fetch_pr_heads) == ("release/*,hotfix/*", False)
    assert (cfg.trunk, cfg.embed_reuse_from) == (True, lib.namespace)
    main = repo_for_namespace(org, branch.namespace)
    assert main is not None
    # The branch shares the named mirror, keeps its own checkout and takes no trunk mark.
    assert (main.git_dir, main.scip_checkout_dir) == (
        f"{root}/api.git",
        f"{root}/checkout-api-main",
    )
    assert (main.git_extra_branches, main.git_fetch_pr_heads) == ("release/*,hotfix/*", False)
    assert (main.trunk, main.embed_reuse_from) == (False, "")
    # The marked entry, registered first, is the trunk, not the later one on `main`.
    trunk = repository_trunk(main, configured_repos())
    assert trunk is not None and trunk.namespace == added.namespace


async def test_a_writer_whose_clock_trails_the_row_still_changes_it(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's repro: a writer whose clock reads one below the version it read. Its
    new version is above the one read, so the change survives a final read rather than
    answering True over a version the stored one outranks."""
    from types import SimpleNamespace

    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.code.store.index import code_repos as store_module

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    store = CodeRepo()
    read = await store.code_repo_row(org, added.namespace)
    assert read is not None and (read["forge"] or "") == ""
    seen = int(read["version"])
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time_ns=lambda: seen - 1))
    assert await store.change_code_repo_fields(read, {"forge": "git"})
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["forge"] == "git" and int(now["version"]) > seen


async def test_a_change_postgres_cannot_store_records_nothing_in_the_journal(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's repro: with the journal on, `org_readable` true to false beside a
    dependency name holding a NUL. The change is refused before `governed_write`, so the
    journal holds no restriction for an update that never commits."""
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.core import governance_journal, pg
    from server.core.errors import ValidationError

    if not pg.enabled():
        pytest.skip("only the Postgres head refuses text with a NUL")
    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main", org_readable=True)
    )
    recorded: list[Any] = []

    async def record(changes: Any, **_: Any) -> None:
        recorded.extend(changes)

    monkeypatch.setattr(governance_journal, "outbox_store", lambda: object())
    monkeypatch.setattr(governance_journal, "record", record)
    store = CodeRepo()
    read = await store.code_repo_row(org, added.namespace)
    assert read is not None and read["org_readable"]
    with pytest.raises(ValidationError):
        await store.change_code_repo_fields(
            read, {"org_readable": 0, "depends_on": ["code-z\x00lib"]}
        )
    assert recorded == []
    now = await store.code_repo_row(org, added.namespace)
    assert now is not None and now["org_readable"] and int(now["version"]) == int(read["version"])


async def test_an_add_over_a_removed_entry_keeps_none_of_its_settings(admin_of: str) -> None:
    """A removed row keeps its columns under Postgres; the add that reuses its namespace
    writes the row whole, so every setting it does not give reads as its default (the
    leak the review names needs a previous build's upsert, which names fewer columns)."""
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.store.index import CodeRepo

    org = admin_of
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=org,
            repo="team-a/api",
            branch="main",
            org_readable=True,
            git_extra_branches="release/*",
            git_fetch_pr_heads=False,
            trunk=True,
        )
    )
    store = CodeRepo()
    assert await store.change_code_repo_fields(
        await store.code_repo_row(org, added.namespace) or {},
        {"git_dir": "/x/api.git", "scip_checkout_dir": "/x/checkout-api"},
    )
    assert await store.deactivate_code_repo(org, added.namespace)
    await reg.insert_entry(
        org=org,
        namespace=added.namespace,
        repo="team-b/api",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="ops@x",
    )
    row = await store.code_repo_row(org, added.namespace)
    assert row is not None and row["active"] and row["repo"] == "team-b/api"
    assert (row["org_readable"], row["git_dir"], row["scip_checkout_dir"]) == (0, "", "")
    assert (row["git_extra_branches"], row["git_fetch_pr_heads"], row["trunk"]) == ("", 1, 0)


async def test_a_branch_from_another_remote_reads_back_as_an_operator_entry_of_that_remote(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails where `code.repo.add_branch` cannot add a branch fetched from another remote:
    as an operator's entry with its own `git_remote` under the same `repo`, the branch
    joins acme/api, is read and fetched from fork/api with its own token, takes the
    `forge` and namespace stem it names and a mirror of its own."""
    from server.code.api.models_repos import CodeRepoAddBranchInput, CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo

    org = admin_of
    read: list[tuple[str, str, str]] = []

    async def remote_ok(repo: str, branch: str, token: str, **kw: Any) -> str:
        read.append((str(kw.get("git_remote") or ""), branch, token))
        return "0" * 40

    monkeypatch.setattr(reg, "remote_has_branch", remote_ok)
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="acme/api", branch="main", access_token="acme-token")
    )
    await CodeRepo().set_state(org, added.namespace, "git_head", "b" * 40)
    fork = reg.remote_for("fork/api")
    branch = await repo_admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=org,
            namespace=added.namespace,
            branch="main",
            git_remote="fork/api",
            access_token="fork-token",
            forge="git",
            name="api-fork",
        )
    )
    assert branch.namespace == "code-api-fork"
    assert read[-1] == (fork, "main", "fork-token")
    await reg.refresh_db_repos(force=True)
    source = repo_for_namespace(org, added.namespace)
    cfg = repo_for_namespace(org, branch.namespace)
    assert source is not None and cfg is not None
    assert (cfg.repo, cfg.git_remote, cfg.github_token) == ("acme/api", fork, "fork-token")
    assert (cfg.forge, cfg.name_stem, cfg.git_proxy_identity) == ("git", "api-fork", "")
    assert cfg.git_dir == reg.git_dir_for(org, "acme/api", fork) != source.git_dir
    assert source.github_token == "acme-token"


async def test_a_branch_from_another_remote_never_takes_the_index_token(
    admin_of: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails where a branch from another remote that names no token is read or stored with
    the index's: none given is none sent and none stored. Its `main` beside the index's
    needs a name, as its namespace would be the index's."""
    from server.code.api.models_repos import CodeRepoAddBranchInput, CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from server.core.errors import ValidationError

    org = admin_of
    read: list[str] = []

    async def remote_ok(repo: str, branch: str, token: str, **kw: Any) -> str:
        read.append(token)
        return "0" * 40

    monkeypatch.setattr(reg, "remote_has_branch", remote_ok)
    added = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="acme/api", branch="main", access_token="acme-token")
    )
    await CodeRepo().set_state(org, added.namespace, "git_head", "b" * 40)
    with pytest.raises(ValidationError) as taken:
        await repo_admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(
                org=org, namespace=added.namespace, branch="main", git_remote="fork/api"
            )
        )
    assert taken.value.to_detail()["code"] == "REPO_EXISTS"
    branch = await repo_admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=org, namespace=added.namespace, branch="dev", git_remote="fork/api"
        )
    )
    assert read[-1] == ""
    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(org, branch.namespace)
    assert cfg is not None and cfg.github_token == ""
    assert cfg.git_remote == reg.remote_for("fork/api")
