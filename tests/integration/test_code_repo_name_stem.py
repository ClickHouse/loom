"""Two repositories whose paths end alike sit side by side when the second is added under a
name, and a branch added later follows that name, on the live registry of the authority the
run is configured for (ClickHouse, or the Postgres head under LOOM_STORAGE_AUTHORITY)."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


def _behind_on_the_name_stem() -> AsyncMock:
    """A fleet that lacks this change's migration and runs every other: a branch that shares its
    repository's store waits for its own migration (see test_code_shared_branch), not for this one."""
    from server.code.domain.index import repos as code_repos

    return AsyncMock(side_effect=lambda _ch, n: n != code_repos.CODE_REPO_NAME_STEM_MIGRATION)


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    from server.auth import machines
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
    # Every serving build runs this change's migration, unless a test says otherwise.
    monkeypatch.setattr(machines, "fleet_state", AsyncMock(return_value=True))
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


def _pause_register_of(
    monkeypatch: pytest.MonkeyPatch, namespace: str
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the add that registers `namespace` just before `_register`, after its own checks
    passed; the first event returned is set once it waits, and setting the second lets it go on."""
    from server.code.app import repo_admin

    real = repo_admin._register
    reached, go = asyncio.Event(), asyncio.Event()

    async def paused(**kw: Any) -> Any:
        if kw["namespace"] == namespace:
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
    reached, go = _pause_register_of(monkeypatch, "code-left")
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
    reached, go = _pause_register_of(monkeypatch, "code-left-feat")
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
    reached, go = _pause_register_of(monkeypatch, "code-left")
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


async def test_a_custom_name_waits_for_every_serving_build_to_take_the_branch_claim(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older build takes only the namespace claim, so while one serves, a named add here
    and a plain add there could register one branch twice: the named add is refused."""
    from server.auth import machines
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.core.errors import OverloadedError

    org = as_platform_admin
    # The older handler: no name, past its duplicate check, paused before it registers.
    reached, go = _pause_register_of(monkeypatch, "code-api")
    older = asyncio.create_task(
        repo_admin.handle_code_repo_add(CodeRepoAddInput(org=org, repo="team-a/api", branch="main"))
    )
    await asyncio.wait_for(reached.wait(), 30)
    monkeypatch.setattr(machines, "fleet_state", _behind_on_the_name_stem())
    with pytest.raises(OverloadedError) as refused:
        await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="right")
        )
    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    go.set()
    assert (await older).namespace == "code-api"
    assert await reg.active_count(org) == 1
    # An add without a name works as before during the rollout.
    other = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-b/web", branch="main")
    )
    assert other.namespace == "code-web"
    # With every build at this version the named add is let through.
    monkeypatch.setattr(machines, "fleet_state", AsyncMock(return_value=True))
    named = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-b/api", branch="main", name="api-b")
    )
    assert named.namespace == "code-api-b"


async def test_a_rollback_during_the_remote_probe_stops_the_named_add(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.core.errors import OverloadedError

    org = as_platform_admin
    reached, go = _pause_register_of(monkeypatch, "code-api")
    probing, resume = asyncio.Event(), asyncio.Event()

    async def probe(*_a: Any, **_k: Any) -> str:
        if not probing.is_set():
            probing.set()
            await resume.wait()
        return "0" * 40

    monkeypatch.setattr(reg, "remote_has_branch", probe)
    plain = CodeRepoAddInput(org=org, repo="team-a/api", branch="main")

    async def add_named() -> None:
        with pytest.raises(OverloadedError) as refused:
            await repo_admin.handle_code_repo_add(plain.model_copy(update={"name": "right"}))
        assert refused.value.to_detail()["reason"] == "rollout_incomplete"

    async with asyncio.TaskGroup() as group:
        named = group.create_task(add_named())
        await asyncio.wait_for(probing.wait(), 30)
        monkeypatch.setattr(machines, "fleet_state", _behind_on_the_name_stem())
        older = group.create_task(repo_admin.handle_code_repo_add(plain))
        await asyncio.wait_for(reached.wait(), 30)
        resume.set()
        await named
        assert await reg.active_count(org) == 0
        go.set()
    assert older.result().namespace == "code-api"
    assert await reg.active_count(org) == 1


async def test_a_rollback_during_an_extra_branch_keeps_only_the_primary(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg

    async def probe(_repo: str, branch: str, *_a: Any, **_k: Any) -> str:
        if branch == "dev":
            monkeypatch.setattr(machines, "fleet_state", _behind_on_the_name_stem())
        return "0" * 40

    monkeypatch.setattr(reg, "remote_has_branch", probe)
    org = as_platform_admin
    out = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="right", branches=["dev"])
    )
    assert out.namespace == "code-right" and not out.also
    assert out.skipped == [{"branch": "dev", "reason": machines.ROLLOUT_INCOMPLETE}]
    assert await reg.active_count(org) == 1


async def test_an_older_add_after_the_named_add_drains_sees_the_branch(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.core.errors import ValidationError

    org = as_platform_admin
    await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="right")
    )
    # The returning build checks the registry before it claims the default namespace.
    monkeypatch.setattr(machines, "fleet_state", _behind_on_the_name_stem())
    with pytest.raises(ValidationError) as refused:
        await repo_admin._require_unindexed(org, "team-a/api", reg.remote_for("team-a/api"), "main")
    assert refused.value.to_detail()["code"] == "REPO_EXISTS"
    assert await reg.active_count(org) == 1


async def test_a_stem_a_branch_inherits_waits_for_the_fleet_too(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines
    from server.code.api.models_repos import CodeRepoAddBranchInput, CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.store.index import CodeRepo
    from server.core.errors import OverloadedError

    org = as_platform_admin
    plain = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main")
    )
    named = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-b/api", branch="main", name="api-b")
    )
    for ns in (plain.namespace, named.namespace):
        await CodeRepo().set_state(org, ns, "git_head", "b" * 40)
    monkeypatch.setattr(machines, "fleet_state", _behind_on_the_name_stem())
    with pytest.raises(OverloadedError) as refused:
        await repo_admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=org, namespace=named.namespace, branch="dev")
        )
    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    # An entry without a stem adds its branches as before.
    ok = await repo_admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=org, namespace=plain.namespace, branch="dev")
    )
    assert ok.namespace == "code-api-dev"
    monkeypatch.setattr(machines, "fleet_state", AsyncMock(return_value=True))
    with monkeypatch.context() as rollback:

        async def probe(*_a: Any, **_k: Any) -> str:
            rollback.setattr(machines, "fleet_state", _behind_on_the_name_stem())
            return "0" * 40

        rollback.setattr(repo_admin.reg, "remote_has_branch", probe)
        with pytest.raises(OverloadedError) as interrupted:
            await repo_admin.handle_code_repo_add_branch(
                CodeRepoAddBranchInput(org=org, namespace=named.namespace, branch="dev")
            )
        assert interrupted.value.to_detail()["reason"] == "rollout_incomplete"
    later = await repo_admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=org, namespace=named.namespace, branch="dev")
    )
    assert later.namespace == "code-api-b-dev"


@pytest.mark.parametrize(
    "cut",
    [
        {"limit": 1},
        {"max_execution_time": 0.000001, "timeout_overflow_mode": "break"},
    ],
    ids=["row_limit", "timeout_break"],
)
async def test_a_cut_registry_read_does_not_pass_a_duplicate_add(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch, cut: dict[str, Any]
) -> None:
    """A ClickHouse `limit`, or a timeout whose overflow mode is `break`, cuts a read short
    with no error: the duplicate check under the claim must read every row or fail. Under
    the Postgres authority the registry is read from Postgres, which those settings do not
    reach."""
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.core import ch
    from server.core.errors import GrantBusyError, ValidationError

    org = as_platform_admin
    await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="other/aaa", branch="main", name="aaa")
    )
    right = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="right")
    )
    assert right.namespace == "code-right"
    real = ch.statement_settings

    def limited(sql: str, extra: Any = None, cls: Any = None) -> Any:
        out = real(sql, extra, cls)
        if "FROM loom.code_repos FINAL" in sql and "ORDER BY org, namespace" in sql:
            out.update(cut)
        return out

    monkeypatch.setattr(ch, "statement_settings", limited)
    with pytest.raises((GrantBusyError, ValidationError)) as refused:
        await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=org, repo="team-a/api", branch="main", name="left")
        )
    if isinstance(refused.value, ValidationError):  # a read that fails keeps the snapshot
        assert refused.value.to_detail()["code"] == "REPO_EXISTS"
    monkeypatch.setattr(ch, "statement_settings", real)
    assert await reg.active_count(org) == 2


async def test_a_stem_a_retired_row_left_is_not_inherited_by_a_branch(
    as_platform_admin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous build's upsert names no `name_stem` column, so it keeps the stem of the
    retired row it writes over: the new entry's namespace is not the one that stem gives,
    and a branch added to it takes the entry's own name."""
    from server.code.api.models_repos import CodeRepoAddBranchInput, CodeRepoAddInput
    from server.code.app import repo_admin
    from server.code.app.index import repo_registry as reg
    from server.code.store.index import CodeRepo
    from server.core import pg, pg_code_repos

    if not pg.enabled():
        pytest.skip("only the Postgres upsert keeps a column the writing build does not name")
    org = as_platform_admin
    first = await repo_admin.handle_code_repo_add(
        CodeRepoAddInput(org=org, repo="team-a/widgets", branch="dev", name="api")
    )
    assert first.namespace == "code-api-dev"
    assert await CodeRepo().deactivate_code_repo(org, "code-api-dev")
    with monkeypatch.context() as older:
        older.setattr(
            pg_code_repos, "NAMES", tuple(c for c in pg_code_repos.NAMES if c != "name_stem")
        )
        await reg.insert_entry(
            org=org,
            namespace="code-api-dev",
            repo="team-b/api-dev",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="ops@x",
        )
    row = await CodeRepo().code_repo_row(org, "code-api-dev")
    assert row is not None and row["name_stem"] == "api"  # the retired row's, kept
    await CodeRepo().set_state(org, "code-api-dev", "git_head", "b" * 40)
    await reg.refresh_db_repos(force=True)
    out = await repo_admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=org, namespace="code-api-dev", branch="test")
    )
    assert out.namespace == "code-api-dev-test"
