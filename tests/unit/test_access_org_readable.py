"""A self-service entry's access derives whether it may share content through a code store
(`repo_registry.access_org_readable`, read as `share_open`); it never derives a right to
read. A registry row's `org_readable` stays False, so an upgrade does not widen who reads
an index an earlier build kept to its grants (`row_to_config`, the authorization gate)."""

from __future__ import annotations

import pytest

import server.auth.authz as authz
from server.code.app.index import repo_registry as reg
from server.code.domain.index import repos
from server.identity.app.directory import IdentityDirectory


def _row(**extra: object) -> dict[str, object]:
    return {
        "org": "acme",
        "namespace": "code-widgets",
        "repo": "acme/widgets",
        "row_kind": "page",
        "active": True,
        **extra,
    }


@pytest.mark.parametrize(
    ("classification", "policy", "shares"),
    [
        ("standard", "open", True),
        ("standard", "approval", False),
        ("standard", "closed", False),
        ("restricted", "approval", False),
        ("restricted", "open", False),
    ],
)
def test_an_access_derives_the_store_eligibility_never_a_right_to_read(
    classification: str, policy: str, shares: bool
) -> None:
    assert reg.access_org_readable(classification, policy) is shares
    cfg = reg.row_to_config(_row(classification=classification, join_policy=policy))
    assert cfg.org_readable is False
    assert cfg.share_open is shares
    assert cfg.store_eligible is shares


def test_a_row_naming_no_join_policy_reads_as_its_classification_defaults() -> None:
    standard = reg.row_to_config({"org": "acme", "namespace": "n", "repo": "acme/w"})
    restricted = reg.row_to_config(
        {"org": "acme", "namespace": "n", "repo": "acme/w", "classification": "restricted"}
    )
    assert (standard.org_readable, standard.store_eligible) == (False, True)
    assert (restricted.org_readable, restricted.store_eligible) == (False, False)


@pytest.mark.asyncio
async def test_a_refresh_leaves_an_open_standard_index_unreadable_without_a_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier build read such a row as `org_readable=False`: a same-org principal needed a
    grant. The refresh of an upgraded process must not make it readable by the org."""
    monkeypatch.setattr(repos, "registry_repos", lambda: [reg.row_to_config(_row())])
    monkeypatch.setattr(repos, "_registry_loaded", True)
    monkeypatch.setattr(authz, "directory", lambda: IdentityDirectory())
    assert await authz.is_org_readable_code_namespace("acme", "code-widgets") is False
    assert await authz.is_store_share_open("acme", "code-widgets") is True


@pytest.mark.asyncio
async def test_an_operator_entry_keeps_its_own_org_readable_flag_for_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = repos.RepoConfig(
        org="acme",
        namespace="code-ops",
        repo="acme/ops",
        git_dir="d",
        git_remote="r",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        org_readable=True,
    )
    assert entry.store_eligible is True
    assert repos.RepoConfig(**{**entry.__dict__, "org_readable": False}).store_eligible is False
