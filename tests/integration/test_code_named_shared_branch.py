"""A repository added with a name and its shared branch work together: both rows keep the
name's stem and the repository's store route, read back from the authority in use and in the
registry snapshot. Against the live ClickHouse or Postgres; skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

import server.code.app.repo_admin as admin
from server.code.app.index import repo_registry as reg
from server.code.domain.index import content_stores, repos
from server.code.store.index import CodeRepo
from server.core.repo_base import _default_client
from server.settings import settings
from tests.integration._resources import unique_org

REPO = "team-b/api"


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    name = unique_org("named-shared")
    try:
        yield name
    finally:
        await CodeRepo().deactivate_code_repo(name, "code-api-b")
        await CodeRepo().deactivate_code_repo(name, "code-api-b-dev")
        reg.set_registry_repos([], frozenset())
        await client.disconnect()


async def _add(org: str, branch: str, stem: str, store: str) -> str:
    namespace = reg.namespace_for(REPO, branch, stem)
    await reg.insert_entry(
        org=org,
        namespace=namespace,
        repo=REPO,
        branch=branch,
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="member",
        name_stem=stem,
        columns={"content_store": store, "pinned": 0},
    )
    return namespace


async def test_a_named_repository_and_its_shared_branch_keep_name_and_store(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # no replica heartbeats in this database: the rollout check has its own tests
    monkeypatch.setattr(admin.machines, "require_fleet", AsyncMock())
    store = await admin._content_store(org, REPO, shared=True)
    assert store == content_stores.store_namespace(org, REPO)
    first = await _add(org, "main", "api-b", store)
    second = await _add(org, "dev", "api-b", store)
    assert (first, second) == ("code-api-b", "code-api-b-dev")
    for namespace in (first, second):
        row = await CodeRepo().code_repo_row(org, namespace)
        assert row is not None
        assert (row["name_stem"], row["content_store"], row["pinned"]) == ("api-b", store, 0)
    assert await reg.read_registry()
    configured = {c.namespace: c for c in repos.registry_repos() if c.org == org}
    assert {n: (c.name_stem, c.content_store, c.pinned) for n, c in configured.items()} == {
        first: ("api-b", store, False),
        second: ("api-b", store, False),
    }
