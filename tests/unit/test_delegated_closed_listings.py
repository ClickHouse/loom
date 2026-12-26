"""A closed namespace is listed, past its members, only to a flat admin (the adopt path):
`namespace.browse` with `include_closed` and `code.repos`. A delegated token's flat role is
a ceiling its creator's grants cap, so it counts as a flat admin there only where its
creator holds `admin` in the org (`authz.lists_as_flat_admin`), the cap an op with no
namespace takes. A person's own coding agent token minted with `*` carries the sign-in's
`writer`, so it lists none.

A defect these fail on: a token made from another listing the org's closed namespaces by
its own flat `admin` while its creator administers nothing there."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import pytest

from server.auth import authz, delegation
from server.auth.jwt import AuthInfo
from server.operations.base import Role
from tests.unit.principals import acting_as

ORG = "acme"


def _token(role: Role, *, creator: str = "ada") -> AuthInfo:
    """A token `creator` made with `*` at `role`: a personal agent token from a writer's
    sign-in carries `writer`; one an org admin's sign-in or an admin mint made carries
    `admin`. No creator: the person's own flat token."""
    now = int(time.time())
    if not creator:
        return AuthInfo(
            subject="root", org=ORG, namespaces=("*",), roles=(role,), is_service_account=False
        )
    return AuthInfo(
        subject="sa:laptop",
        org=ORG,
        namespaces=("*",),
        roles=(role,),
        is_service_account=True,
        token_id="jti-laptop",
        issued_at=now,
        creator=creator,
        parents=("login-1",),
        parent_subjects=(creator,),
        parent_iats=(now,),
        reads_as_creator=True,
        live_accounts=True,
    )


@pytest.fixture
def best(monkeypatch: pytest.MonkeyPatch) -> dict[str, Role | None]:
    """The best grant each creator holds in the org, as `creator_best_grant` reads it."""
    held: dict[str, Role | None] = {"ada": Role.WRITER}

    async def creator_best_grant(org: str, creator: str) -> Role | None:
        assert org == ORG
        return held.get(creator)

    monkeypatch.setattr(delegation, "creator_best_grant", creator_best_grant)
    return held


def _row(namespace: str, visibility: str, join_policy: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "description": "",
        "kind": "memory",
        "owner_email": "",
        "member_count": 2,
        "requires_approval": False,
        "created_at": datetime(2026, 9, 18),
        "visibility": visibility,
        "join_policy": join_policy,
    }


async def test_browse_lists_closed_rows_to_a_delegated_token_only_where_its_creator_would(
    monkeypatch: pytest.MonkeyPatch, best: dict[str, Role | None]
) -> None:
    import server.identity.app.namespace as registry
    from server.auth.directory import directory
    from server.identity.api.models import NamespaceBrowseInput
    from server.identity.store import namespace_guides

    rows = [_row("wiki", "public", "open"), _row("billing", "private", "closed")]

    async def _standing(org: str, subject: str) -> dict[str, tuple[str, str]]:
        return {}  # no grant or request: only a flat admin is shown `billing`

    async def _browse(f: Any) -> list[dict[str, Any]]:
        shown = f.closed_shown
        return [
            r
            for r in rows
            if r["join_policy"] != "closed" or shown is None or r["namespace"] in shown
        ]

    async def _nothing(*_a: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(registry, "_my_standing", _standing)
    monkeypatch.setattr(registry, "_clickhouse_browse", _browse)
    monkeypatch.setattr(registry, "_restricted_names", _nothing)
    monkeypatch.setattr(namespace_guides, "summaries", _nothing)
    monkeypatch.setattr(directory(), "restricted_code_namespaces", lambda org: set())

    async def listed(auth: AuthInfo) -> list[str]:
        with acting_as(auth):
            out = await registry.handle_namespace_browse(
                NamespaceBrowseInput(org=ORG, include_closed=True)
            )
        return [r.namespace for r in out.rows]

    assert await listed(_token(Role.WRITER)) == ["wiki"]
    assert await listed(_token(Role.ADMIN)) == ["wiki"]
    best["ada"] = Role.ADMIN
    assert await listed(_token(Role.ADMIN)) == ["wiki", "billing"]
    # Its creator's admin does not lift a writer token.
    assert await listed(_token(Role.WRITER)) == ["wiki"]
    assert await listed(_token(Role.ADMIN, creator="")) == ["wiki", "billing"]


async def test_the_repository_listing_hides_a_closed_one_from_a_delegated_token_by_its_creator(
    monkeypatch: pytest.MonkeyPatch, best: dict[str, Role | None]
) -> None:
    import server.code.domain.index.repos as index_repos
    import server.core.ch as ch
    from server.code.app import repos
    from server.identity.app import namespace_classification
    from tests.unit.code_fixtures import repo_config

    policies = {"code-open": "open", "code-closed": "closed"}
    entries = {ns: repo_config(org=ORG, namespace=ns, repo=f"acme/{ns}") for ns in policies}

    async def _policies(_ch: Any, keys: Any) -> list[dict[str, Any]]:
        return [
            {
                "org": ORG,
                "namespace": ns,
                "visibility": "private",
                "requires_approval": 0,
                "kind": "code",
                "join_policy": policy,
                "classification": "standard",
            }
            for ns, policy in policies.items()
        ]

    async def _maintained(_ch: Any, keys: Any) -> set[tuple[str, str]]:
        return set(keys)

    async def _grants(_ch: Any, subs: Any, keys: Any) -> list[dict[str, Any]]:
        return []  # no grant or request on either

    async def _refused(*_a: Any, **_k: Any) -> None:
        raise PermissionError("no grant")

    monkeypatch.setattr(ch, "get_client", lambda: object())
    monkeypatch.setattr(index_repos, "configured_repos", lambda: list(entries.values()))
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda o, n: False)
    monkeypatch.setattr(repos, "_policy_rows", _policies)
    monkeypatch.setattr(repos, "_maintained_entries", _maintained)
    monkeypatch.setattr(repos, "_keyed_grants", _grants)

    # Refused at the gate, so the listing decides whether the entry is shown at all.
    monkeypatch.setattr(authz, "check_authorized", _refused)

    async def gate(auth: AuthInfo) -> bool | None:
        with acting_as(auth):
            state = await repos._repo_directory_state(auth)
            return await repos._listing_gate(auth, entries["code-closed"], state)

    assert await gate(_token(Role.WRITER)) is None
    assert await gate(_token(Role.ADMIN)) is None
    best["ada"] = Role.ADMIN
    assert await gate(_token(Role.ADMIN)) is False  # listed request-only: the adopt path
    assert await gate(_token(Role.WRITER)) is None
    assert await gate(_token(Role.ADMIN, creator="")) is False
