"""Per-repository settings on the registry row: `code.repo.add` and `code.repo.add_branch` take
the fields only the operator's configuration set (forge, depends_on, further compiler tiers,
the mirror's further branches and PR heads, the trunk mark, the vector source, and
org_readable, a platform admin's), a registry row reads them into its `RepoConfig`, a row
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


async def test_an_add_stores_what_only_the_configuration_set(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="acme/widgets", branch="main", org_readable=True, **FIELDS
            )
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


async def test_only_a_platform_admin_names_org_readable(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_member()):
        with pytest.raises(AuthInsufficientError, match="org_readable"):
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", org_readable=True)
            )
    assert _registered(plane) == []


async def test_a_restricted_add_is_never_org_readable(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_platform_admin()):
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
                org=ORG, repo="acme/widgets", branch="main", branches=["release/1.2"], **FIELDS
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
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", **FIELDS)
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

    with acting_as(_platform_admin()):
        with pytest.raises(OverloadedError) as refused:
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", **setting)
            )
        assert refused.value.to_detail()["reason"] == "rollout_incomplete"
        assert behind == [CODE_REPO_SETTINGS_MIGRATION]
        assert _registered(plane) == [] and plane.grants == []
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", forge="git")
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

    with acting_as(_platform_admin()):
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


@pytest.mark.parametrize("by_add", [False, True], ids=["a branch add", "an add by repo_name"])
async def test_a_second_remote_joins_a_name_only_once_the_whole_fleet_has_its_owner_rule(
    plane: Any,  # noqa: F811
    behind: list[int],
    monkeypatch: pytest.MonkeyPatch,
    by_add: bool,
) -> None:
    """An older process keeps the documents of a `repo` name at the namespace that sorts
    first, so a fork named `a-fork` would have it retire the original's. Fails where the
    fork is registered beside such a process; a branch of the original's remote asks nothing."""
    from server.auth import machines
    from server.code.domain.index.repos import CODE_REPO_NAME_STEM_MIGRATION as STEM
    from server.code.domain.index.repos import CODE_REPO_SETTINGS_MIGRATION

    async def _previous_build(_ch: Any, migration: int) -> bool:
        behind.append(migration)
        return migration <= STEM

    monkeypatch.setattr(machines, "fleet_at", _previous_build)
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/handbook", branch="main"))
    plane.ch.heads["code-handbook"] = "a" * 40

    async def fork() -> Any:
        if by_add:
            return await admin.handle_code_repo_add(
                CodeRepoAddInput(
                    org=ORG,
                    repo="fork/handbook",
                    repo_name="acme/handbook",
                    branch="main",
                    name="a-fork",
                )
            )
        return await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(
                org=ORG,
                namespace="code-handbook",
                branch="main",
                git_remote="fork/handbook",
                name="a-fork",
            )
        )

    grants = len(plane.grants)
    with pytest.raises(OverloadedError) as refused:
        await fork()
    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    assert behind[-1] == CODE_REPO_SETTINGS_MIGRATION
    assert len(_registered(plane)) == 1 and len(plane.grants) == grants
    behind.clear()
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-handbook", branch="dev")
    )
    assert CODE_REPO_SETTINGS_MIGRATION not in behind

    async def _upgraded(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", _upgraded)
    assert (await fork()).namespace == "code-a-fork"


@pytest.mark.parametrize("own_first", [True, False], ids=["the name last", "the remote's own last"])
async def test_a_second_name_of_a_remote_waits_for_the_whole_fleet_in_both_orders(
    plane: Any,  # noqa: F811
    behind: list[int],
    monkeypatch: pytest.MonkeyPatch,
    own_first: bool,
) -> None:
    """The reviewer's repro: an older process puts both names' documents in one collection.
    Fails where acme/handbook-lite is stored beside such a process, or acme/handbook beside
    an operator's entry of that name."""
    import json

    if own_first:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/handbook", branch="main")
        )
        assert behind == []
    else:
        entry = {"org": ORG, "namespace": "code-lite", "repo": "acme/handbook-lite"}
        remote = {"git_remote": "https://github.com/acme/handbook.git", "git_dir": "/srv/h.git"}
        monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry | remote]))
    name = "acme/handbook-lite" if own_first else "acme/handbook"
    held = len(_registered(plane))
    with pytest.raises(OverloadedError) as refused:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="acme/handbook", branch="dev", repo_name=name, confirm=name
            )
        )
    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    assert len(_registered(plane)) == held


async def test_a_fork_under_the_originals_name_waits_for_the_whole_fleet_when_it_is_first(
    plane: Any,  # noqa: F811
    behind: list[int],
) -> None:
    """The reviewer's reverse order: fork/handbook@release first as acme/handbook, after
    which an older process would add acme/handbook@main and pick a trunk by its own order."""
    with pytest.raises(OverloadedError) as refused:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="fork/handbook", repo_name="acme/handbook", branch="release"
            )
        )
    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    assert _registered(plane) == []


async def test_another_spelling_of_a_name_is_no_second_name(plane: Any) -> None:  # noqa: F811
    """`Acme/Handbook` and `acme/handbook` are each the name their remote gives, with one
    document address. Fails where both are registered as repositories of their own; the
    spelling the refusal names is taken."""
    call = {"org": ORG, "repo": "Acme/Handbook", "branch": "dev"}
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/handbook", branch="main"))
    with pytest.raises(ValidationError, match="'acme/handbook'") as refused:
        await admin.handle_code_repo_add(CodeRepoAddInput(**call, confirm="Acme/Handbook"))
    assert refused.value.to_detail()["code"] == "BAD_REPO"
    out = await admin.handle_code_repo_add(CodeRepoAddInput(**call, repo_name="acme/handbook"))
    assert out.repo == "acme/handbook" and len(_registered(plane)) == 2


@pytest.mark.parametrize("remote", ["acme/widgets", "acme/widgets-lite"])
async def test_another_spelling_of_a_name_given_here_is_refused(
    plane: Any,  # noqa: F811
    remote: str,
) -> None:
    """The reviewer's repro: `acme/widgets-lite` over acme/widgets, then
    `Acme/Widgets-Lite` over it, or over the repository the remote calls so. Fails where
    both are registered, since a lookup by either name answers the first."""
    first = {"org": ORG, "repo": "acme/widgets", "repo_name": "acme/widgets-lite"}
    await admin.handle_code_repo_add(CodeRepoAddInput(**first, branch="main"))
    call = {"org": ORG, "repo": remote, "branch": "dev"}
    name = "Acme/Widgets-Lite"
    with pytest.raises(ValidationError, match="'acme/widgets-lite'") as refused:
        await admin.handle_code_repo_add(CodeRepoAddInput(**call, repo_name=name, confirm=name))
    assert refused.value.to_detail()["code"] == "BAD_REPO"
    out = await admin.handle_code_repo_add(CodeRepoAddInput(**call, repo_name="acme/widgets-lite"))
    assert out.repo == "acme/widgets-lite" and len(_registered(plane)) == 2


async def test_the_refusal_carries_the_name_to_confirm_with_its_host(
    plane: Any,  # noqa: F811
) -> None:
    """The dashboard shows `detail.repo_name`. Fails where it is not the name `confirm`
    is compared with, for a remote whose name holds its host."""
    call = {"org": ORG, "repo": "https://git.example.com/acme/widgets.git"}
    await admin.handle_code_repo_add(
        CodeRepoAddInput(**call, branch="main", repo_name="acme/widgets-lite")
    )
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(CodeRepoAddInput(**call, branch="dev"))
    name = refused.value.to_detail()["repo_name"]
    assert name == "git.example.com/acme/widgets"
    out = await admin.handle_code_repo_add(CodeRepoAddInput(**call, branch="dev", confirm=name))
    assert out.repo == name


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
    with acting_as(_platform_admin()):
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


async def test_only_a_platform_admin_updates_org_readable(plane: Any) -> None:  # noqa: F811
    from tests.unit.principals import acting_as

    with acting_as(_member()):
        with pytest.raises(AuthInsufficientError, match="org_readable"):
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


async def test_a_registry_trunk_mark_counts_as_main_does_and_never_over_an_operators() -> None:
    """Fails where a page entry's `trunk` mark displaces an operator's trunk, or does not
    make the page entry registered first the trunk of a repository with no operator
    entry."""
    from datetime import datetime

    from server.code.domain.index.repos import RepoConfig, _repository_trunk

    def entry(ns: str, branch: str, source: str, at: int, *, trunk: bool = False) -> Any:
        return RepoConfig(
            org=ORG,
            namespace=ns,
            repo="acme/widgets",
            git_dir="",
            git_remote="",
            git_branch=branch,
            path_prefixes=("",),
            github_token="",
            source=source,
            trunk=trunk,
            created_at=None if source == "config" else datetime(2026, 1, at),
        )

    develop = entry("code-widgets-develop", "develop", "registry", 1, trunk=True)
    main = entry("code-widgets", "main", "registry", 2)
    assert _repository_trunk([main, develop]) == (develop, False)
    operator = entry("code-widgets-op", "main", "config", 0)
    assert _repository_trunk([operator, develop]) == (operator, False)
