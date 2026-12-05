"""`learnings.quality` scopes its rollup as every org-wide read does.

With no namespace an org admin's rollup leaves out the restricted namespaces
and the collections (end users' personal ones included) it cannot read
(`resolve_org_scope`); a named namespace is the transport gate's. CH-free.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import context
from server.auth.jwt import AuthInfo
from server.memory.api.models_learnings import LearningsQualityInput
from server.operations.base import Role

_ADMIN = AuthInfo(
    subject="ops", org="acme", namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
)


class _CH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.calls.append((sql, dict(params or {})))
        return []


@pytest.fixture()
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    import server.auth.sharing as sharing

    async def hidden(org: str) -> list[str]:
        return ["secret-ns"]

    async def no_collections(auth: AuthInfo, org: str) -> list[str]:
        return []

    fake = _CH()
    monkeypatch.setattr(context, "current_auth", lambda: _ADMIN)
    monkeypatch.setattr(context, "restricted_namespaces_hidden_from", hidden)
    monkeypatch.setattr(sharing, "readable", no_collections)
    monkeypatch.setattr("server.core.ch.get_client", lambda: fake)
    return fake


@pytest.mark.asyncio
async def test_an_org_admins_rollup_leaves_out_what_it_cannot_read(ch: _CH) -> None:
    from server.memory.app.learnings import handle_learnings_quality

    await handle_learnings_quality(LearningsQualityInput(org="acme"))
    [(sql, params)] = ch.calls
    assert "namespace NOT IN {ns_hidden:Array(String)}" in sql
    assert params["ns_hidden"] == ["secret-ns"]
    assert "startsWith(namespace, {col_prefix:String})" in sql
    assert params["col_prefix"] == "col-" and params["col_readable"] == []


@pytest.mark.asyncio
async def test_an_org_admin_whose_claim_lists_namespaces_gets_the_member_rollup(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.learnings import handle_learnings_quality

    listed = AuthInfo(
        subject="ops",
        org="acme",
        namespaces=("own-ns",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )

    async def mine(org: str, subject: str | None = None) -> list[str]:
        return ["own-ns"]

    monkeypatch.setattr(context, "current_auth", lambda: listed)
    monkeypatch.setattr(context, "resolve_my_namespaces", mine)
    await handle_learnings_quality(LearningsQualityInput(org="acme"))
    [(sql, params)] = ch.calls
    assert "namespace IN {ns_list:Array(String)}" in sql and params["ns_list"] == ["own-ns"]


@pytest.mark.asyncio
async def test_a_platform_admins_rollup_reads_the_registry_once(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import repo_registry
    from server.identity.app import namespace_classification
    from server.memory.app import learnings

    platform = AuthInfo(
        subject="ops",
        org="acme",
        namespaces=("personal",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    names = ["ns-a", "ns-b", "ns-c"]
    reads: list[str] = []
    checked: list[str] = []

    async def registered_namespaces(org: str) -> set[str]:
        reads.append(org)
        return set()

    async def private_names(where: str, params: dict[str, Any]) -> list[str]:
        return list(names)

    async def point_read(org: str, namespace: str) -> bool:
        raise AssertionError("the rollup reads the registry once, not per namespace")

    async def no_restricted(org: str) -> frozenset[str]:
        return frozenset()

    real_visible = learnings.private_candidates_visible

    async def counted_visible(org: str, namespace: str) -> bool:
        checked.append(namespace)
        return await real_visible(org, namespace)

    monkeypatch.setattr(context, "current_auth", lambda: platform)
    monkeypatch.setattr(repo_registry, "registered_namespaces", registered_namespaces)
    monkeypatch.setattr(repo_registry, "registered", point_read)
    monkeypatch.setattr(namespace_classification, "restricted_set", no_restricted)
    monkeypatch.setattr(learnings.learnings_repo, "private_candidate_namespaces", private_names)
    monkeypatch.setattr(learnings, "private_candidates_visible", counted_visible)

    await learnings.handle_learnings_quality(LearningsQualityInput(org="acme", source_kind=None))

    assert checked == names
    assert reads == ["acme"]
