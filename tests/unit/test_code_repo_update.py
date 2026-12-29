"""Per-repository settings on the registry row: `code.repo.add` and `code.repo.add_branch` take
the fields only the operator's configuration set (forge, depends_on, further compiler tiers,
the mirror's further branches and PR heads, the trunk mark, the vector source, and
org_readable, an org admin's), a registry row reads them into its `RepoConfig`, a row
written restricted is never org-readable, and `code.repo.update` refuses what it does not
change before any write."""

from __future__ import annotations

from typing import Any

import pytest

import server.code.app.index.repo_registry as reg
import server.code.app.repo_admin as admin
from server.auth.jwt import AuthInfo
from server.code.api.models_repos import (
    CodeRepoAddBranchInput,
    CodeRepoAddInput,
    CodeRepoUpdateInput,
)
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_code_repo_self_service import (  # noqa: F401
    ORG,
    _platform_admin,
    _registered,
    _row,
    plane,
)

pytestmark = pytest.mark.asyncio

# A remote whose host is no forge Loom knows, so `forge` says where its pull requests are.
ELSEWHERE = "https://git.example/acme/widgets.git"
FIELDS: dict[str, Any] = {
    "forge": "forgejo",
    "depends_on": ["code-zlib"],
    "scip_extra_producers": ["python"],
    "scip_ts_projects": ["web"],
}


def _member() -> AuthInfo:
    return AuthInfo(
        subject="alice@x",
        org=ORG,
        namespaces=("personal",),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


def _maintainer() -> AuthInfo:
    """The entry's maintainer: admin on its namespace, the role `code.repo.update` asks
    for, which a platform admin does not hold."""
    return AuthInfo(
        subject="alice@x",
        org=ORG,
        namespaces=("code-widgets",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )


def _org_admin() -> AuthInfo:
    """An org admin of the entry's org on its own token: who decides `org_readable`."""
    return AuthInfo(
        subject="lee@x",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )


async def test_an_add_stores_what_only_the_configuration_set(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_org_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=ELSEWHERE, branch="main", org_readable=True, **FIELDS)
        )
    (row,) = _registered(plane)
    assert (row["forge"], row["depends_on"], row["org_readable"]) == ("forgejo", ["code-zlib"], 1)
    cfg = reg.row_to_config({**row, "active": True})
    assert cfg.forge == "forgejo" and cfg.depends_on == ("code-zlib",)
    assert cfg.scip_extra_producers == ("python",) and cfg.scip_ts_projects == ("web",)
    assert cfg.org_readable is True


async def test_a_restricted_row_is_never_org_readable() -> None:
    restricted = reg.row_to_config(
        _row(classification="restricted", join_policy="approval", org_readable=1)
    )
    assert restricted.org_readable is False


@pytest.mark.parametrize("caller", [_member(), _platform_admin()], ids=["member", "platform admin"])
async def test_only_an_org_admin_names_org_readable(plane: Any, caller: AuthInfo) -> None:  # noqa: F811
    """Whether every member of the org reads the index is the org's own admins' decision: a
    platform admin of the org is refused as a member is."""
    from tests.unit.principals import acting_as

    with acting_as(caller):
        with pytest.raises(AuthInsufficientError, match="org_readable: an org admin's to set"):
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", org_readable=True)
            )
    assert _registered(plane) == []


async def test_a_restricted_add_is_never_org_readable(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_org_admin()):
        with pytest.raises(ValidationError, match="never org-readable"):
            await admin.handle_code_repo_add(
                CodeRepoAddInput(
                    org=ORG,
                    repo="acme/widgets",
                    branch="main",
                    classification="restricted",
                    org_readable=True,
                )
            )
    assert _registered(plane) == []


async def test_the_other_branches_of_an_add_take_its_fields(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo=ELSEWHERE, branch="main", branches=["release/1.2"], **FIELDS
            )
        )
    _, second = _registered(plane)
    assert second["forge"] == "forgejo" and second["depends_on"] == ["code-zlib"]


async def test_a_row_written_restricted_stores_no_org_readable(plane: Any) -> None:  # noqa: F811
    """Fails when an add whose entry ends restricted by a path other than its own
    classification (a name taken back restricted) stores `org_readable`: a later widening
    by `code.repo.set_access` would then make the index org-readable unrecorded."""
    await reg.insert_entry(
        org=ORG,
        namespace="code-widgets",
        repo="acme/widgets",
        branch="main",
        classification="restricted",
        join_policy="approval",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="alice@x",
        columns={"org_readable": 1},
    )
    (row,) = _registered(plane)
    assert (row["classification"], row["org_readable"]) == ("restricted", 0)


async def test_a_branch_takes_the_fields_it_names_and_inherits_the_others(
    plane: Any,  # noqa: F811
) -> None:
    from tests.unit.principals import acting_as

    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=ELSEWHERE, branch="main", **FIELDS)
        )
        plane.ch.heads["code-widgets"] = "a" * 40
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(
                org=ORG, namespace="code-widgets", branch="release/1.2", forge="git"
            )
        )
    _, branch = _registered(plane)
    assert branch["forge"] == "git" and branch["depends_on"] == ["code-zlib"]
    assert branch["org_readable"] == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repo", "acme/other"),
        ("branch", "dev"),
        ("scip_producer", "go"),
        ("scip_extra_producers", ["python"]),
        ("scip_ts_projects", ["web", "tools"]),
        ("path_prefixes", ["src/"]),
        ("exclude", ["vendor/"]),
        ("exclude_generated", True),
        ("embed_exclude", ["tests/**"]),
        ("include_contrib", True),
        ("include_contrib_paths", ["contrib/a"]),
        ("ignore_file", ".ignore"),
    ],
)
async def test_an_update_refuses_what_decides_what_is_indexed(
    plane: Any,  # noqa: F811
    field: str,
    value: Any,
) -> None:
    with pytest.raises(ValidationError, match="remove the repository") as refused:
        await admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=ORG, namespace="code-widgets", forge="git", **{field: value})
        )
    assert refused.value.to_detail()["code"] == "REMOVE_AND_ADD"
    assert _registered(plane) == []


_SETTINGS: list[dict[str, Any]] = [
    {"org_readable": True},
    {"git_extra_branches": "release/*"},
    {"git_fetch_pr_heads": False},
    {"trunk": True},
]


@pytest.fixture
def behind(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """A fleet with a live process that runs none of the migrations asked about, which are
    kept."""
    from server.auth import machines

    asked: list[int] = []

    async def _behind(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(machines, "fleet_at", _behind)
    return asked


@pytest.mark.parametrize("setting", _SETTINGS, ids=lambda s: next(iter(s)))
async def test_an_add_stores_a_setting_only_once_the_whole_fleet_has_its_column(
    plane: Any,  # noqa: F811
    behind: list[int],
    setting: dict[str, Any],
) -> None:
    """Fails where a value is stored that an older process's add over the removed entry
    would hand to another repository; the same add without it goes through."""
    from server.code.domain.index.repos import CODE_REPO_SETTINGS_MIGRATION
    from tests.unit.principals import acting_as

    with acting_as(_org_admin()):
        with pytest.raises(OverloadedError) as refused:
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", **setting)
            )
        assert refused.value.to_detail()["reason"] == "rollout_incomplete"
        assert behind == [CODE_REPO_SETTINGS_MIGRATION]
        assert _registered(plane) == [] and plane.grants == []
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=ELSEWHERE, branch="main", forge="git")
        )
    assert len(_registered(plane)) == 1 and len(behind) == 1  # a plain add asks nothing


@pytest.mark.parametrize(
    "setting",
    [s for s in _SETTINGS if s.keys() <= CodeRepoAddBranchInput.model_fields.keys()],
    ids=lambda s: next(iter(s)),
)
async def test_a_branch_add_stores_a_setting_only_once_the_whole_fleet_has_its_column(
    plane: Any,  # noqa: F811
    behind: list[int],
    setting: dict[str, Any],
) -> None:
    from tests.unit.principals import acting_as

    with acting_as(_org_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")
        )
        plane.ch.heads["code-widgets"] = "a" * 40
        call = {"org": ORG, "namespace": "code-widgets", "branch": "dev"}
        with pytest.raises(OverloadedError) as refused:
            await admin.handle_code_repo_add_branch(CodeRepoAddBranchInput(**call, **setting))
        assert refused.value.to_detail()["reason"] == "rollout_incomplete"
        assert len(_registered(plane)) == 1 and len(behind) == 1
        await admin.handle_code_repo_add_branch(CodeRepoAddBranchInput(**call))
    assert len(_registered(plane)) == 2 and len(behind) == 1


@pytest.mark.parametrize("changed", [False, True], ids=["the same entry", "another identity"])
async def test_a_rotated_token_is_checked_before_the_claim_and_its_entry_compared_under_it(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    """The remote may take longer than the claim lasts. Fails where it is asked while the
    claim is held, or where a token checked under one git proxy identity is stored on an
    entry that holds another by then."""
    from contextlib import asynccontextmanager

    from server.code.store.index import CodeRepo
    from server.core.errors import GrantBusyError
    from tests.unit.principals import acting_as

    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    stored = dict(_registered(plane)[0])
    held: list[bool] = []
    asked: list[bool] = []
    written: list[Any] = []

    @asynccontextmanager
    async def _claim(_org: str, _ns: str) -> Any:
        held.append(True)
        yield
        held.pop()

    async def _live(_cfg: Any, _ch: Any) -> dict[str, Any]:
        return stored | ({"git_proxy_identity": "other"} if changed and held else {})

    async def _probe(*_a: Any, **_k: Any) -> str:
        asked.append(bool(held))
        return "a" * 40

    async def _write(_self: Any, row: Any, changes: Any) -> bool:
        written.append(changes)
        return True

    monkeypatch.setattr(admin, "account_change", _claim)
    monkeypatch.setattr(reg, "live_row", _live)
    monkeypatch.setattr(reg, "remote_has_branch", _probe)
    monkeypatch.setattr(CodeRepo, "change_code_repo_fields", _write)
    call = CodeRepoUpdateInput(org=ORG, namespace="code-widgets", access_token="second")
    with acting_as(_maintainer()):
        if changed:
            with pytest.raises(GrantBusyError):
                await admin.handle_code_repo_update(call)
        else:
            await admin.handle_code_repo_update(call)
    assert asked == [False] and len(written) == (0 if changed else 1)


async def test_an_update_names_something_to_change(plane: Any) -> None:  # noqa: F811
    with pytest.raises(ValidationError, match="send at least one"):
        await admin.handle_code_repo_update(CodeRepoUpdateInput(org=ORG, namespace="code-widgets"))


async def test_an_update_leaves_an_operators_entry_to_the_configuration(
    plane: Any,  # noqa: F811
    scalar_code_repo: Any,
) -> None:
    from tests.unit.principals import acting_as

    with acting_as(_platform_admin(org="clickhouse")):
        with pytest.raises(ValidationError, match="changes there") as refused:
            await admin.handle_code_repo_update(
                CodeRepoUpdateInput(org="clickhouse", namespace="code-clickhouse", forge="git")
            )
    assert refused.value.to_detail()["code"] == "REPO_FROM_CONFIG"
    assert _registered(plane) == []


async def test_only_an_org_admin_updates_org_readable(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_maintainer()):
        with pytest.raises(AuthInsufficientError, match="org_readable: an org admin's to set"):
            await admin.handle_code_repo_update(
                CodeRepoUpdateInput(org=ORG, namespace="code-widgets", org_readable=True)
            )
    assert _registered(plane) == []


async def test_an_update_of_an_unknown_namespace_is_refused(plane: Any) -> None:  # noqa: F811
    with pytest.raises(ValidationError, match="not a repository index"):
        await admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=ORG, namespace="code-nowhere", forge="git")
        )


@pytest.mark.parametrize(
    "repo", ["local/0123456789/widgets", "acme/widgets"], ids=["added by path", "an operator's"]
)
async def test_an_entry_read_at_a_path_takes_no_token(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    repo: str,
) -> None:
    """git reads no token for a path, so an update would store one nothing uses. Fails where
    the path is read with it, or the row is written, for an entry added by path and for a
    branch of an operator's entry over one."""
    from server.code.store.index import CodeRepo

    row = _row(repo=repo, git_remote="/srv/src/widgets")
    cfg = reg.row_to_config(row)
    asked: list[str] = []
    written: list[Any] = []

    async def _maintainer(*_a: Any, **_k: Any) -> None:
        return None

    async def _write(_self: Any, _row: Any, changes: Any) -> bool:
        written.append(changes)
        return True

    async def _entry(_input: Any) -> Any:
        return cfg

    async def _live(_cfg: Any, _ch: Any) -> dict[str, Any]:
        return row

    async def _probe(*_a: Any, **_k: Any) -> str:
        asked.append("read")
        return "a" * 40

    monkeypatch.setattr(admin.authz, "check_authorized", _maintainer)
    monkeypatch.setattr(CodeRepo, "change_code_repo_fields", _write)
    monkeypatch.setattr(admin, "_require_updatable", _entry)
    monkeypatch.setattr(reg, "live_row", _live)
    monkeypatch.setattr(reg, "remote_has_branch", _probe)
    with pytest.raises(ValidationError, match="takes no access_token") as refused:
        await admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=ORG, namespace=cfg.namespace, access_token="unused")
        )
    assert refused.value.to_detail()["code"] == "BAD_REPO"
    assert asked == [] and written == []


async def test_a_rotated_token_the_remote_refuses_answers_with_its_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the refusal names the exception's kind in place of the sentence a
    maintainer can act on, which an add with the same token answers."""

    async def _refused(*_a: Any, **_k: Any) -> str:
        raise ValueError("acme/widgets has no branch named 'main'")

    monkeypatch.setattr(reg, "remote_has_branch", _refused)
    with pytest.raises(ValidationError, match="has no branch named 'main'") as refused:
        await admin._check_token(reg.row_to_config(_row()), "second-token")
    assert refused.value.to_detail()["code"] == "REMOTE_REFUSED"


async def test_a_rotated_token_is_read_against_the_remote_through_the_real_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rotation check calls `remote_has_branch` other than by its signature
    (a missing keyword-only `by_path` crashed every rotation): only the `git ls-remote`
    under it is replaced, with that function's own keyword-only arguments."""
    seen: dict[str, Any] = {}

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
        seen.update(repo=repo, token=token, refs=refs, by_path=by_path)
        return f"{'a' * 40}\trefs/heads/main\n"

    monkeypatch.setattr(reg, "_ls_remote", ls_remote)
    cfg = reg.row_to_config(_row())
    await admin._check_token(cfg, "new-token")
    assert seen == {
        "repo": "acme/acme",
        "token": "new-token",
        "refs": ("refs/heads/main",),
        "by_path": False,
    }


# -- what an operator's entry declares, on an add and a branch --------------------------


async def test_an_add_and_a_branch_carry_the_mirrors_branches_trunk_and_reuse(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails where an add drops `git_extra_branches`, `git_fetch_pr_heads`, `trunk` or
    `embed_reuse_from`, or a branch takes the trunk mark or loses the mirror's fields."""
    from tests.unit.principals import acting_as

    read: list[str] = []
    check = admin.authz.check_authorized

    async def readable(auth: Any, *a: Any, **k: Any) -> None:
        if k.get("namespace") != "code-zlib":
            return await check(auth, *a, **k)
        read.append(k["namespace"])

    monkeypatch.setattr(admin.authz, "check_authorized", readable)
    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG,
                repo="acme/widgets",
                branch="develop",
                git_extra_branches=" release/*, ,hotfix/*",
                git_fetch_pr_heads=False,
                trunk=True,
                embed_reuse_from="code-zlib",
            )
        )
        plane.ch.heads["code-widgets-develop"] = "a" * 40
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets-develop", branch="main")
        )
    first, branch = _registered(plane)
    assert read == ["code-zlib"]
    assert (first["git_extra_branches"], first["git_fetch_pr_heads"]) == ("release/*,hotfix/*", 0)
    assert (first["trunk"], first["base_namespace"]) == (1, "code-zlib")
    cfg = reg.row_to_config({**first, "active": True})
    assert (cfg.git_extra_branches, cfg.git_fetch_pr_heads, cfg.trunk) == (
        "release/*,hotfix/*",
        False,
        True,
    )
    assert cfg.embed_reuse_from == "code-zlib"
    assert (branch["git_extra_branches"], branch["git_fetch_pr_heads"]) == ("release/*,hotfix/*", 0)
    assert (branch["trunk"], branch["base_namespace"]) == (0, "code-widgets-develop")


async def test_embed_reuse_from_is_refused_where_the_caller_reads_no_namespace(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails where an add copies the vectors of a namespace its caller cannot read: the
    read check refuses it as any read is refused, and nothing is stored."""
    from tests.unit.principals import acting_as

    check = admin.authz.check_authorized

    async def unreadable(auth: Any, *a: Any, **k: Any) -> None:
        if k.get("namespace") != "code-secret":
            return await check(auth, *a, **k)
        raise AuthInsufficientError("no read on code-secret")

    monkeypatch.setattr(admin.authz, "check_authorized", unreadable)
    with acting_as(_platform_admin()):
        with pytest.raises(AuthInsufficientError, match="code-secret"):
            await admin.handle_code_repo_add(
                CodeRepoAddInput(
                    org=ORG, repo="acme/widgets", branch="main", embed_reuse_from="code-secret"
                )
            )
    assert _registered(plane) == []


@pytest.mark.parametrize("at", [1, 2, 3], ids=["before main", "with main", "after main"])
async def test_a_registry_trunk_mark_goes_before_main_and_never_over_an_operators(at: int) -> None:
    """Fails where a page entry's `trunk` mark displaces an operator's trunk, or where the
    readers' trunk or the mirror's is `main`, or none, beside it: one rule for both, whatever
    the order the two were registered in."""
    from datetime import datetime

    from server.code.domain.index.repos import RepoConfig, _indexed, trunk_entry

    def entry(ns: str, branch: str, source: str, day: int, *, trunk: bool = False) -> Any:
        return RepoConfig(
            org=ORG,
            namespace=ns,
            repo="acme/widgets",
            git_dir="/srv/widgets.git",
            git_remote="",
            git_branch=branch,
            path_prefixes=("",),
            github_token="",
            source=source,
            trunk=trunk,
            created_at=None if source == "config" else datetime(2026, 1, day),
        )

    develop = entry("code-widgets-develop", "develop", "registry", at, trunk=True)
    main = entry("code-widgets", "main", "registry", 2)
    release = entry("code-widgets-1-0", "1.0", "registry", 4)
    page = [main, develop, release]
    assert _indexed(page).entries[ORG, release.namespace][1] is develop
    assert trunk_entry(release, page) is develop
    operator = entry("code-widgets-op", "main", "config", 0)
    assert _indexed([operator, *page]).entries[ORG, release.namespace][1] is operator
    assert trunk_entry(release, [operator, *page]) is operator


async def test_a_marked_trunk_added_with_main_in_one_call_is_the_trunk(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer's repro: `develop` marked and `main` chosen at the same add, stored in one
    second. Fails where the repository has no trunk, or another."""
    import datetime as clock

    from server.identity.app.directory import access_trunk

    class _Clock(clock.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> _Clock:
            return cls(2026, 12, 26, 15, 0, 0, tzinfo=tz)

    monkeypatch.setattr(clock, "datetime", _Clock)
    call = {"org": ORG, "repo": "acme/widgets"}
    await admin.handle_code_repo_add(
        CodeRepoAddInput(**call, branch="develop", trunk=True, branches=["main", "1.0"])
    )
    await reg.refresh_db_repos(force=True)
    assert access_trunk(ORG, "code-widgets-1-0") == "code-widgets-develop"


@pytest.mark.parametrize("branch", ["main", "master"])
async def test_a_mark_cannot_displace_a_trunk_being_registered(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    branch: str,
) -> None:
    import asyncio

    from server.auth import grant_claims
    from server.core.errors import GrantBusyError
    from tests.unit.claims_fake import MemoryClaims

    monkeypatch.setattr(grant_claims, "take", MemoryClaims().take)
    monkeypatch.setattr(grant_claims, "WAIT_S", 0)
    inserting, resume = asyncio.Event(), asyncio.Event()
    insert = reg.insert_entry

    async def pause(**kwargs: Any) -> None:
        if kwargs["branch"] == branch:
            inserting.set()
            await resume.wait()
        await insert(**kwargs)

    monkeypatch.setattr(reg, "insert_entry", pause)
    first = CodeRepoAddInput(org=ORG, repo="acme/widgets", branch=branch)
    marked = CodeRepoAddInput(org=ORG, repo=first.repo, branch="develop", trunk=True)
    pending = asyncio.create_task(admin.handle_code_repo_add(first))
    try:
        await asyncio.wait_for(inserting.wait(), 10)
        with pytest.raises(GrantBusyError):
            await admin.handle_code_repo_add(marked)
    finally:
        resume.set()
        await pending

    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(marked)
    assert refused.value.to_detail()["code"] == "TRUNK_EXISTS"
    assert [row["git_branch"] for row in _registered(plane)] == [branch]


@pytest.mark.parametrize("held", ["main", "develop", "an operator's"])
async def test_a_second_trunk_is_refused_at_the_add(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    held: str,
) -> None:
    """Fails where a mark is stored beside a trunk of the repository, whose branches would
    lose its readers, or beside an operator's entry, where it does nothing."""
    import json

    if held == "an operator's":
        entry = {"org": ORG, "namespace": "code-op", "repo": "acme/widgets", "git_branch": "1.0"}
        monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    else:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch=held, trunk=held != "main")
        )
    stored = len(_registered(plane))
    call = {"org": ORG, "repo": "acme/widgets", "branch": "next"}
    with pytest.raises(ValidationError, match="without `trunk`") as refused:
        await admin.handle_code_repo_add(CodeRepoAddInput(**call, trunk=True))
    assert refused.value.to_detail()["code"] == "TRUNK_EXISTS"
    assert len(_registered(plane)) == stored
    await admin.handle_code_repo_add(CodeRepoAddInput(**call))


@pytest.mark.parametrize(
    ("repo", "forge", "source"),
    [
        ("acme/widgets", "git", ""),
        ("acme/widgets", "forgejo", ""),
        ("https://gitlab.com/acme/widgets.git", "git", ""),
        (ELSEWHERE, "git", "git"),
        (ELSEWHERE, "forgejo", "forgejo"),
    ],
)
async def test_a_forge_the_remote_is_not_read_by_is_refused(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    repo: str,
    forge: Any,
    source: str,
) -> None:
    """The reviewer's repro: `git` on github.com was stored and changed nothing. Fails where an
    add, a branch add or an update stores a forge the entry's pull requests are not read
    from, or refuses one they are."""
    from server.code.store.index import CodeRepo
    from tests.unit.principals import acting_as

    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=repo, branch="main"))
    stored = dict(_registered(plane)[0])
    plane.ch.heads["code-widgets"] = "a" * 40
    written: list[Any] = []

    async def _live(_cfg: Any, _ch: Any = None) -> dict[str, Any]:
        return stored

    async def _write(_self: Any, row: Any, changes: Any) -> bool:
        written.append(reg.row_to_config({**row, **changes}).pr_source)
        return True

    monkeypatch.setattr(reg, "live_row", _live)
    monkeypatch.setattr(CodeRepo, "change_code_repo_fields", _write)
    calls = (
        lambda: admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=repo, branch="dev", forge=forge)
        ),
        lambda: admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="next", forge=forge)
        ),
        lambda: admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=ORG, namespace="code-widgets", forge=forge)
        ),
    )
    for actor, call in zip(
        (_platform_admin(), _platform_admin(), _maintainer()), calls, strict=True
    ):
        with acting_as(actor):
            if source:
                await call()
                continue
            with pytest.raises(ValidationError) as refused:
                await call()
            assert refused.value.to_detail()["code"] == "BAD_FORGE"
    rows = [reg.row_to_config(r).pr_source for r in _registered(plane)[1:]]
    assert (rows, written) == (([source] * 2, [source]) if source else ([], []))


async def test_an_update_whose_registry_read_fails_says_the_refresh_is_pending(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write lands and the read after it fails. Fails where the answer does not say so, or
    where the entry this process serves is replaced by what the update read, which an update
    made meanwhile may have overtaken."""
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from tests.unit.principals import acting_as

    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    stored = dict(_registered(plane)[0])

    async def _live(_cfg: Any, _ch: Any) -> dict[str, Any]:
        return stored

    async def _written(_self: Any, _row: Any, _changes: Any) -> bool:
        return True

    monkeypatch.setattr(reg, "live_row", _live)
    monkeypatch.setattr(CodeRepo, "change_code_repo_fields", _written)
    call = CodeRepoUpdateInput(org=ORG, namespace="code-widgets", depends_on=["code-lib"])
    with acting_as(_maintainer()):
        assert not (await admin.handle_code_repo_update(call)).refresh_pending
        served = repo_for_namespace(ORG, "code-widgets")

        async def _unread(_self: Any) -> list[dict[str, Any]]:
            raise TimeoutError("no answer")

        async def _lost(_self: Any, _row: Any, _changes: Any) -> bool:
            monkeypatch.setattr(CodeRepo, "registry_rows", _unread)
            return True

        monkeypatch.setattr(CodeRepo, "change_code_repo_fields", _lost)
        out = await admin.handle_code_repo_update(call)
    assert out.refresh_pending and out.changed == ["depends_on"]
    assert repo_for_namespace(ORG, "code-widgets") == served


async def test_two_marked_trunks_are_several_whenever_they_were_registered() -> None:
    """Fails where the time of registration chooses between two marks."""
    from datetime import datetime

    from server.code.domain.index.repos import RepoConfig, _repository_trunk

    def marked(branch: str, day: int) -> Any:
        return RepoConfig(
            org=ORG,
            namespace=f"code-widgets-{branch}",
            repo="acme/widgets",
            git_dir="",
            git_remote="",
            git_branch=branch,
            path_prefixes=("",),
            github_token="",
            source="registry",
            trunk=True,
            created_at=datetime(2026, 1, day),
        )

    for day in (1, 2):
        assert _repository_trunk([marked("dev", 1), marked("staging", day)]) == (None, True)


async def test_a_dependency_list_the_reader_refuses_is_refused(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A symbol's miss reads at most `fanout_cap` dependencies and answers none of a longer
    list. Fails where an add, a branch add or an update stores one, or counts a name twice."""
    from server.code.app.search_fanout import fanout_cap
    from server.code.store.index import CodeRepo
    from tests.unit.principals import acting_as

    most = [f"code-lib-{i}" for i in range(fanout_cap())]
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    stored = dict(_registered(plane)[0])
    plane.ch.heads["code-widgets"] = "a" * 40
    written: list[Any] = []

    async def _live(_cfg: Any, _ch: Any = None) -> dict[str, Any]:
        return stored

    async def _write(_self: Any, _row: Any, changes: Any) -> bool:
        written.append(changes["depends_on"])
        return True

    monkeypatch.setattr(reg, "live_row", _live)
    monkeypatch.setattr(CodeRepo, "change_code_repo_fields", _write)

    async def _each(deps: list[str]) -> None:
        for branch, call in (("dev", CodeRepoAddInput), ("next", CodeRepoAddBranchInput)):
            at = {"repo": "acme/widgets"} if branch == "dev" else {"namespace": "code-widgets"}
            await _asked(call(org=ORG, branch=branch, depends_on=deps, **at), deps)
        await _asked(CodeRepoUpdateInput(org=ORG, namespace="code-widgets", depends_on=deps), deps)

    async def _asked(input: Any, deps: list[str]) -> None:
        handler: Any = {
            CodeRepoAddInput: admin.handle_code_repo_add,
            CodeRepoAddBranchInput: admin.handle_code_repo_add_branch,
            CodeRepoUpdateInput: admin.handle_code_repo_update,
        }[type(input)]
        updates = type(input) is CodeRepoUpdateInput
        with acting_as(_maintainer() if updates else _platform_admin()):
            if len(set(deps)) <= len(most):
                await handler(input)
                return
            with pytest.raises(ValidationError, match="depends_on: .* exceed"):
                await handler(input)

    await _each([*most, "code-lib-more"])
    assert len(_registered(plane)) == 1 and written == []
    await _each([*most, *most])
    assert [r["depends_on"] for r in _registered(plane)[1:]] == [most, most] and written == [most]


async def test_a_branch_add_checks_the_dependency_list_it_inherits(
    plane: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer's repro: the deployment's cap is lowered below the list the index has.
    Fails where a branch that names none stores it all the same."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG, repo="acme/widgets", branch="main", depends_on=["code-a", "code-b"]
        )
    )
    plane.ch.heads["code-widgets"] = "a" * 40
    monkeypatch.setattr(settings, "code_search_fanout_max_namespaces", 1)
    call = {"org": ORG, "namespace": "code-widgets", "branch": "dev"}
    with pytest.raises(ValidationError, match="depends_on: 2 namespaces exceed"):
        await admin.handle_code_repo_add_branch(CodeRepoAddBranchInput(**call))
    assert len(_registered(plane)) == 1
    await admin.handle_code_repo_add_branch(CodeRepoAddBranchInput(**call, depends_on=["code-a"]))
    assert _registered(plane)[1]["depends_on"] == ["code-a"]


async def test_registry_reads_publish_in_the_order_they_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first read has its rows when a later write is read by the second. Fails where the
    first publishes after the second, so the process serves the entry from before the write."""
    import asyncio

    from server.code.domain.index.repos import registry_repos
    from server.code.store.index import CodeRepo

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    stored = {
        "org": "acme",
        "namespace": "code-widgets",
        "repo": "acme/widgets",
        "active": True,
        "row_kind": "page",
        "depends_on": ["code-a"],
    }
    copied, release = asyncio.Event(), asyncio.Event()

    async def rows(_self: Any) -> list[dict[str, Any]]:
        read = [dict(stored)]
        if not copied.is_set():
            copied.set()
            await release.wait()
        return read

    monkeypatch.setattr(CodeRepo, "registry_rows", rows)
    first = asyncio.create_task(reg.read_registry())
    await copied.wait()
    stored["depends_on"] = ["code-b"]
    second = asyncio.create_task(reg.read_registry())
    await asyncio.sleep(0.05)
    release.set()
    try:
        assert await asyncio.gather(first, second) == [True, True]
        assert [c.depends_on for c in registry_repos()] == [("code-b",)]
    finally:
        reg.reset_for_tests()
