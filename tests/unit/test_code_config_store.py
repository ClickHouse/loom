"""An operator entry reads its chunk content from its repository's store by the data, as an
index added from the page does: with chunk rows of its own it keeps them, with none it shares.
Every decision that counts a repository's shared branches counts it."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.code.app.index import repo_registry as reg
from server.code.app.index import store_fill, store_sweep
from server.code.domain.index import content_stores, repos
from server.code.store.index import content_store
from server.core.errors import ValidationError
from server.settings import settings
from tests.unit.code_fixtures import repo_config

ORG = "acme"
REPO = "acme/api"
STORE = content_stores.store_namespace(ORG, REPO)


def _entry(ns: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": ns,
        "repo": REPO,
        "git_branch": ns.removeprefix("code-api-"),
        "git_dir": "var/code_repos/api.git",
        **kw,
    }


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A deployment whose entries are listed, whose registry is read, and whose namespaces in
    `own` hold chunk rows of their own; `settle` decides the routes."""
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "code-api")
    monkeypatch.setattr(settings, "code_repo", REPO)
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/api.git")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    state: dict[str, Any] = {"own": set(), "asked": [], "monkeypatch": monkeypatch}

    async def holds(_ch: Any, org: str, ns: str) -> bool:
        state["asked"].append(ns)
        return ns in state["own"]

    monkeypatch.setattr(content_store, "holds_own_rows", holds)

    async def configure(*entries: dict[str, Any], own: tuple[str, ...] = ()) -> dict[str, Any]:
        monkeypatch.setattr(settings, "code_repos_json", json.dumps(list(entries)))
        repos.reset_for_tests()
        repos.set_registry_repos([], frozenset())  # the registry is read
        state["own"] = set(own)
        await reg.settle_operator_routes(object())
        return {c.namespace: c for c in repos.configured_repos()}

    state["configure"] = configure
    yield state
    repos.reset_for_tests()


async def test_an_entry_with_no_chunk_rows_of_its_own_reads_the_store_and_one_with_rows_keeps_them(
    configured,
) -> None:
    entries = await configured["configure"](
        _entry("code-api-main"), _entry("code-api-dev"), own=("code-api-dev",)
    )

    assert {ns: c.content_store for ns, c in entries.items()} == {
        "code-api-main": STORE,
        "code-api-dev": "",
    }
    assert repos.content_store_of(ORG, "code-api-main") == STORE
    assert repos.content_store_of(ORG, "code-api-dev") == ""


async def test_a_restricted_entry_keeps_rows_of_its_own_and_is_not_asked(configured) -> None:
    entries = await configured["configure"](
        _entry("code-api-main", classification="restricted"),
        _entry("code-api-dev", indexer="external"),
    )

    assert {c.content_store for c in entries.values()} == {""}
    assert configured["asked"] == []


async def test_the_decision_is_made_once_per_entry(configured) -> None:
    await configured["configure"](_entry("code-api-main"))
    await reg.settle_operator_routes(object())
    await reg.settle_operator_routes(object())

    assert repos.content_store_of(ORG, "code-api-main") == STORE
    assert configured["asked"] == ["code-api-main"], "one read for the entry, whatever the calls"


async def test_an_entry_whose_read_fails_waits_alone_and_its_writer_decides_it(
    configured,
) -> None:
    """A failed read leaves only its own entry undecided: the others are decided and write. The
    undecided one is decided by its next writer (`grants.route_decided`), with rows of its own
    when its namespace holds them."""
    from server.code.app.index import grants

    down = {"code-api-dev"}

    async def holds(_ch: Any, org: str, ns: str) -> bool:
        if ns in down:
            raise RuntimeError("ClickHouse is down")
        return ns in configured["own"]

    configured["monkeypatch"].setattr(content_store, "holds_own_rows", holds)
    await configured["configure"](
        _entry("code-api-main"), _entry("code-api-dev"), own=("code-api-dev",)
    )

    assert repos.content_store_of(ORG, "code-api-main") == STORE
    assert not repos.route_undecided(ORG, "code-api-main")
    assert repos.route_undecided(ORG, "code-api-dev")
    assert not await grants.route_decided(ORG, "code-api-dev"), "still down: it waits"

    down.clear()
    assert await grants.route_decided(ORG, "code-api-dev")
    assert repos.content_store_of(ORG, "code-api-dev") == "", "it keeps rows of its own"


async def test_a_grant_to_an_end_user_waits_for_an_undecided_route(
    configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry whose route could not be decided may yet share: an outside grant is refused
    busy until it is decided, not let through as rows of its own."""
    from server.identity.app import grants

    async def down(_ch: Any, org: str, ns: str) -> bool:
        raise RuntimeError("ClickHouse is down")

    configured["monkeypatch"].setattr(content_store, "holds_own_rows", down)
    await configured["configure"](_entry("code-api-main"))

    class _NoRow:
        async def content_store_of(self, org: str, namespace: str) -> str:
            return ""

    monkeypatch.setattr("server.code.store.index.CodeRepo", _NoRow)
    with pytest.raises(ValidationError) as refused:
        await grants._refuse_outside_org_rule(ORG, "code-api-main", "user:alice")
    assert refused.value.to_detail()["code"] == "BUSY"


async def test_an_access_row_does_not_hide_the_route_of_its_entry(configured) -> None:
    await configured["configure"](_entry("code-api-main"))
    access = repo_config(
        org=ORG, namespace="code-api-main", repo=REPO, row_kind="access", classification="standard"
    )
    repos.set_registry_repos([access], frozenset())

    assert repos.content_store_of(ORG, "code-api-main") == STORE


async def test_an_entry_a_stored_access_row_restricts_keeps_rows_of_its_own(configured) -> None:
    restricted = repo_config(
        org=ORG,
        namespace="code-api-main",
        repo=REPO,
        row_kind="access",
        classification="restricted",
    )
    monkey = configured["monkeypatch"]
    monkey.setattr(settings, "code_repos_json", json.dumps([_entry("code-api-main")]))
    repos.reset_for_tests()
    repos.set_registry_repos([restricted], frozenset())
    await reg.settle_operator_routes(object())

    assert repos.content_store_of(ORG, "code-api-main") == ""
    assert configured["asked"] == [], "a restricted entry is not asked"


async def test_a_page_row_of_the_namespace_decides_over_the_entry(configured) -> None:
    await configured["configure"](_entry("code-api-main"))
    repos.set_registry_repos([], frozenset({(ORG, "code-api-main")}))  # a removed page row

    assert repos.content_store_of(ORG, "code-api-main") == ""
    assert not repos.shares_store(ORG, REPO)


async def test_an_entry_of_the_same_repo_from_another_remote_shares_the_store(configured) -> None:
    entries = await configured["configure"](
        _entry("code-api-main", git_remote="https://github.com/acme/api.git"),
        _entry(
            "code-api-fork",
            git_remote="https://example.net/me/api.git",
            git_dir="var/code_repos/api-fork.git",
        ),
    )

    assert {c.content_store for c in entries.values()} == {STORE}
    assert {c.namespace for c in repos.repo_members(ORG, REPO)} == set(entries)


async def test_an_index_with_rows_of_its_own_is_held_in_the_store_of_a_sibling_entry(
    configured,
) -> None:
    entries = await configured["configure"](
        _entry("code-api-main"), _entry("code-api-dev"), own=("code-api-dev",)
    )
    assert store_fill.store_of(entries["code-api-dev"]) == STORE

    entries = await configured["configure"](
        _entry("code-api-main"), _entry("code-api-dev"), own=("code-api-main", "code-api-dev")
    )
    assert store_fill.store_of(entries["code-api-dev"]) == "", "no shared branch: no store"


async def test_the_freeing_lets_go_of_an_operator_entry_the_configuration_restricts(
    configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    await configured["configure"](
        _entry("code-api-main"),
        _entry("code-api-dev", classification="restricted"),
        _entry("code-api-rel", classification="restricted"),
        own=("code-api-rel",),
    )

    class _Registry:
        def __init__(self, ch: Any) -> None: ...

        async def registry_rows(self) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(store_sweep, "CodeRepo", _Registry)

    assert await store_sweep._dropped(None, ORG, STORE) == ["code-api-dev", "code-api-rel"]
    assert await store_sweep._lets_go_now(None, ORG, "code-api-dev")
    assert not await store_sweep._lets_go_now(None, ORG, "code-api-main")


async def test_a_grant_to_an_end_user_of_a_shared_operator_entry_needs_a_pin(
    configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import grants

    await configured["configure"](
        _entry("code-api-main"), _entry("code-api-dev"), own=("code-api-dev",)
    )

    class _NoRow:
        async def content_store_of(self, org: str, namespace: str) -> str:
            return ""

    monkeypatch.setattr("server.code.store.index.CodeRepo", _NoRow)
    with pytest.raises(ValidationError) as refused:
        await grants._refuse_outside_org_rule(ORG, "code-api-main", "user:alice")
    assert "pin it first" in str(refused.value)
    await grants._refuse_outside_org_rule(ORG, "code-api-dev", "user:alice")  # rows of its own
