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


async def _ready(*_: Any) -> bool:
    return True


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A deployment whose entries are listed, whose registry is read, and whose namespaces in
    `own` hold chunk rows of their own, and in `member` member rows; `settle` decides the
    routes."""
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "code-api")
    monkeypatch.setattr(settings, "code_repo", REPO)
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/api.git")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    state: dict[str, Any] = {"own": set(), "member": set(), "asked": [], "monkeypatch": monkeypatch}

    async def holds(_ch: Any, org: str, ns: str) -> bool:
        state["asked"].append(ns)
        return ns in state["own"]

    async def holds_members(_ch: Any, org: str, ns: str) -> bool:
        return ns in state["member"]

    monkeypatch.setattr(content_store, "holds_own_rows", holds)
    monkeypatch.setattr(content_store, "holds_member_rows", holds_members, raising=False)
    monkeypatch.setattr("server.auth.machines.fleet_at", _ready)

    async def configure(
        *entries: dict[str, Any], own: tuple[str, ...] = (), member: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        monkeypatch.setattr(settings, "code_repos_json", json.dumps(list(entries)))
        repos.reset_for_tests()
        repos.set_registry_repos([], frozenset())  # the registry is read
        state["own"], state["member"] = set(own), set(member)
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


@pytest.mark.parametrize("pg_mode", [False, True], ids=["clickhouse", "postgres"])
async def test_a_cold_start_decides_the_route_after_the_rows_that_restrict_an_entry(
    configured, monkeypatch: pytest.MonkeyPatch, pg_mode: bool
) -> None:
    """On the first read, with nothing decided, an entry a stored access row restricts keeps
    rows of its own: the route is decided once the registry's rows are in the snapshot."""
    restricted = repo_config(
        org=ORG,
        namespace="code-api-main",
        repo=REPO,
        row_kind="access",
        classification="restricted",
    )
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([_entry("code-api-main")]))
    repos.reset_for_tests()
    monkeypatch.setattr(reg.pg, "enabled", lambda: pg_mode)

    async def read_changes(**_: Any) -> None:
        repos.set_registry_repos([restricted], frozenset())

    class _Rows:
        def __init__(self, _ch: Any = None) -> None:
            pass

        async def registry_rows(self) -> list[Any]:
            return []

    monkeypatch.setattr(reg, "_read_changes", read_changes)
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Rows)
    monkeypatch.setattr(reg, "_snapshot", lambda _rows: ([restricted], frozenset()))

    assert await reg.read_registry(object())
    assert repos.content_store_of(ORG, "code-api-main") == ""
    assert not repos.route_undecided(ORG, "code-api-main")
    assert configured["asked"] == [], "a restricted entry is not asked"


async def test_a_new_entry_shares_only_once_every_live_server_reads_the_shared_form(
    configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a server of an older build in the fleet, an entry with no rows of its own is not
    decided, so it writes nothing an older reader would miss; once the fleet is through, the
    next read decides it shares. An entry with rows of its own is decided at once."""
    behind = {"fleet": False}

    async def fleet_at(*_: Any) -> bool:
        return not behind["fleet"]

    behind["fleet"] = True
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet_at)
    await configured["configure"](
        _entry("code-api-main"), _entry("code-api-dev"), own=("code-api-dev",)
    )
    assert repos.route_undecided(ORG, "code-api-main")
    assert repos.content_store_of(ORG, "code-api-dev") == ""

    behind["fleet"] = False
    await reg.settle_operator_routes(object())
    assert repos.content_store_of(ORG, "code-api-main") == STORE


async def test_an_entry_whose_embedding_exclusions_differ_from_the_store_is_refused(
    configured,
) -> None:
    """A repository's branches share one set of settings: two new entries that leave other
    chunks unembedded are each held against the other, so neither is given rows of its own
    or the store; both are refused and wait. With the same exclusions both share it."""
    await configured["configure"](
        _entry("code-api-main"), _entry("code-api-dev", embed_exclude=["test_*.py"])
    )

    assert repos.route_undecided(ORG, "code-api-main")
    assert repos.route_undecided(ORG, "code-api-dev")

    await configured["configure"](
        _entry("code-api-main", embed_exclude=["test_*.py"]),
        _entry("code-api-dev", embed_exclude=["test_*.py"]),
    )
    assert repos.content_store_of(ORG, "code-api-main") == STORE
    assert repos.content_store_of(ORG, "code-api-dev") == STORE


async def test_the_stores_first_branch_keeps_it_whatever_the_order_of_the_entries(
    configured,
) -> None:
    """`main` holds member rows; `dev`, listed before it, has other exclusions and nothing
    written yet. `main` reads the store and `dev` is refused, also when `main`'s read failed
    first: `dev` is held against `main` whether `main` was read or not."""
    from server.code.app.index import grants

    dev, main = _entry("code-api-dev", embed_exclude=["test_*.py"]), _entry("code-api-main")
    await configured["configure"](dev, main, member=("code-api-main",))
    assert repos.content_store_of(ORG, "code-api-main") == STORE
    assert repos.route_undecided(ORG, "code-api-dev")

    down = {"code-api-main"}

    async def holds(_ch: Any, org: str, ns: str) -> bool:
        if ns in down:
            raise RuntimeError("ClickHouse is down")
        return False

    configured["monkeypatch"].setattr(content_store, "holds_own_rows", holds)
    await configured["configure"](dev, main, member=("code-api-main",))
    assert repos.route_undecided(ORG, "code-api-main")
    assert repos.route_undecided(ORG, "code-api-dev"), "it waits for the entry not read"

    down.clear()
    assert await grants.route_decided(ORG, "code-api-main")
    assert repos.content_store_of(ORG, "code-api-main") == STORE
    assert repos.route_undecided(ORG, "code-api-dev")


async def test_a_branch_added_with_other_embedding_exclusions_is_refused(
    configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import repo_admin

    sibling = repo_config(
        org=ORG,
        namespace="code-api-x",
        repo=REPO,
        source="registry",
        content_store=STORE,
        embed_exclude=("test_*.py",),
    )
    monkeypatch.setattr(settings, "code_repo", "")  # the sibling is the repository's one branch
    repos.set_registry_repos([sibling], frozenset())
    monkeypatch.setattr(repo_admin.machines, "require_fleet", _nothing)

    with pytest.raises(ValidationError) as refused:
        await repo_admin._content_store(ORG, REPO, shared=True, embed_exclude=[])
    assert refused.value.to_detail()["code"] == "STORE_SETTINGS_DIFFER"
    # The refusal names the setting with the repository's values and the requested ones, and
    # the way to add the branch with these settings anyway.
    said = str(refused.value)
    assert "embed_exclude: repository ['test_*.py'] / requested []" in said
    assert "under a new repository name, which starts a separate repository" in said
    assert (
        await repo_admin._content_store(ORG, REPO, shared=True, embed_exclude=["test_*.py"])
        == STORE
    )


async def _nothing(*_: Any, **__: Any) -> None:
    return None


async def test_a_pin_of_a_configuration_entry_is_refused_whatever_rows_it_has(
    configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configuration entry's route is read from its data, not from a row a pin could write:
    pin refuses it, an access row of it included, before anything is copied or marked."""
    from unittest.mock import AsyncMock

    from server.code.api.models_repos import CodeRepoPinInput
    from server.code.app import repo_admin
    from server.code.app.index import store_pin

    await configured["configure"](_entry("code-api-main"))
    access = repo_config(org=ORG, namespace="code-api-main", repo=REPO, row_kind="access")
    pin = AsyncMock(return_value=0)
    monkeypatch.setattr(store_pin, "pin", pin)
    monkeypatch.setattr(reg, "refresh_db_repos", _nothing)
    monkeypatch.setattr(repo_admin, "require_code_intel", lambda: None)
    monkeypatch.setattr(repo_admin, "_require_self_service", lambda: None)
    monkeypatch.setattr(repo_admin, "_require_same_org", lambda _org: None)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda *_: access)

    with pytest.raises(ValidationError) as refused:
        await repo_admin.handle_code_repo_pin(CodeRepoPinInput(org=ORG, namespace="code-api-main"))
    assert refused.value.to_detail()["code"] == "NOT_A_REPO"
    pin.assert_not_awaited()
