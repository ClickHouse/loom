"""Per-repository settings on the registry row: `code.repo.add` and `code.repo.add_branch` take
the fields only the operator's configuration set (forge, depends_on, further compiler tiers,
org_readable and the two directories, the last three a platform admin's), a registry row reads
them into its `RepoConfig`, and `code.repo.update` refuses what it does not change before any
write."""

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
from server.core.errors import AuthInsufficientError, ValidationError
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

ROOT = "/srv/loom/repos"
FIELDS: dict[str, Any] = {
    "forge": "forgejo",
    "depends_on": ["code-zlib"],
    "scip_extra_producers": ["python"],
    "scip_ts_projects": ["web"],
}


@pytest.fixture(autouse=True)
def _root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_repos_root", ROOT)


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

    mirror, checkout = f"{ROOT}/mine.git", f"{ROOT}/mine-checkout"
    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG,
                repo="acme/widgets",
                branch="main",
                org_readable=True,
                git_dir=mirror,
                scip_checkout_dir=checkout,
                **FIELDS,
            )
        )
    (row,) = _registered(plane)
    assert (row["forge"], row["depends_on"], row["org_readable"]) == ("forgejo", ["code-zlib"], 1)
    cfg = reg.row_to_config({**row, "active": True})
    assert cfg.forge == "forgejo" and cfg.depends_on == ("code-zlib",)
    assert cfg.scip_extra_producers == ("python",) and cfg.scip_ts_projects == ("web",)
    assert cfg.org_readable is True
    assert (cfg.git_dir, cfg.scip_checkout_dir) == (mirror, checkout)


async def test_a_restricted_row_is_never_org_readable_and_a_plain_row_derives_its_paths() -> None:
    restricted = reg.row_to_config(
        _row(classification="restricted", join_policy="approval", org_readable=1)
    )
    assert restricted.org_readable is False
    plain = reg.row_to_config(_row())
    assert plain.git_dir == reg.git_dir_for(ORG, "acme/acme", plain.git_remote)
    assert plain.scip_checkout_dir == reg.checkout_dir_for(ORG, plain.namespace)


@pytest.mark.parametrize("field", ["org_readable", "git_dir", "scip_checkout_dir"])
async def test_only_a_platform_admin_names_the_reach_and_the_directories(
    plane: Any,  # noqa: F811
    field: str,
) -> None:
    from tests.unit.principals import acting_as

    value: Any = True if field == "org_readable" else f"{ROOT}/x"
    with acting_as(_member()):
        with pytest.raises(AuthInsufficientError, match=field):
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", **{field: value})
            )
    assert _registered(plane) == []


@pytest.mark.parametrize("path", ["relative/dir", "/elsewhere/mirror", f"{ROOT}/../out", ROOT])
async def test_a_directory_outside_the_repositories_root_is_refused(
    plane: Any,  # noqa: F811
    path: str,
) -> None:
    from tests.unit.principals import acting_as

    with acting_as(_platform_admin()):
        with pytest.raises(ValidationError, match="repositories root"):
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", git_dir=path)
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


async def test_the_other_branches_of_an_add_take_no_checkout_of_the_first(
    plane: Any,  # noqa: F811
) -> None:
    from tests.unit.principals import acting_as

    checkout = f"{ROOT}/mine-checkout"
    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG,
                repo="acme/widgets",
                branch="main",
                scip_checkout_dir=checkout,
                branches=["release/1.2"],
                **FIELDS,
            )
        )
    first, second = _registered(plane)
    assert (first["scip_checkout_dir"], second["scip_checkout_dir"]) == (checkout, "")
    assert second["forge"] == "forgejo" and second["depends_on"] == ["code-zlib"]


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
    assert branch["org_readable"] == 0 and branch["git_dir"] == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repo", "acme/other"),
        ("branch", "dev"),
        ("git_dir", f"{ROOT}/x"),
        ("scip_checkout_dir", f"{ROOT}/x"),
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
