"""The store control on a real Keeper: two writers racing on one store's key resolve by
compare-and-set (the generic layer's own races are in `test_control_state_live_ch.py`).

The keys are KeeperMap keys of `loom.control_state` (each store's control document), so a write
that read an older value than the key holds changes nothing (`keeper_map_strict_mode = 1`, the
version check of the same statement). These tests run the statements and the state machine
against a private ClickHouse with a Keeper, and race writers for real: no lost update, one
write lands first and the other decides again from what it left.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.code.app.index.store_control import code_store_control
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import state
from server.code.domain.index import stores
from server.code.store.index import CodeRepo
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration._store_registry import registry_rows, seed_registry

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["keeper", "postgres"])
async def repo(
    request: pytest.FixtureRequest, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[CodeRepo]:
    """The store control over the control-state backend of each storage authority: its keys
    in KeeperMap, or in Postgres (a database of its own) with the content still ClickHouse's."""
    from server.core import pg
    from server.core.ch import get_client

    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    await get_client().connect()
    try:
        if request.param == "postgres":
            async with own_database() as dsn:
                monkeypatch.setattr(settings, "pg_dsn", dsn)
                monkeypatch.setattr(settings, "storage_authority", "postgres")
                try:
                    yield CodeRepo()
                finally:
                    await pg.close_pool()
        else:
            yield CodeRepo()
    finally:
        stores.reset_for_tests()


async def _registered(repo: CodeRepo, n: int = 2) -> tuple[str, str, list[str]]:
    org, store = unique_org("keeper"), "crs-" + os.urandom(12).hex()
    members = [f"code-{os.urandom(3).hex()}-{i}" for i in range(n)]
    head = {
        "org": org,
        "namespace": store,
        "row_kind": "repository",
        "store": store,
        "active": True,
    }
    await seed_registry(
        repo,
        [{**head, "repository": store, "trunk_namespace": members[0], "id_seed": members[0]}]
        + [{**head, "namespace": ns, "row_kind": "member", "repository": store} for ns in members],
    )
    return org, store, members


async def test_the_forgets_of_a_stores_last_two_members_race_and_the_store_is_purged_once(
    repo: CodeRepo,
) -> None:
    org, store, members = await _registered(repo, 2)
    purged: list[str] = []
    real = CodeRepo.drop_store_content

    async def counting(self: CodeRepo, o: str, s: str) -> dict[str, int]:
        purged.append(s)
        return await real(self, o, s)

    CodeRepo.drop_store_content = counting  # type: ignore[method-assign]
    try:
        control = code_store_control(repo)
        await asyncio.gather(*(control.forget_member(org, ns) for ns in members))
    finally:
        CodeRepo.drop_store_content = real  # type: ignore[method-assign]
    rows = {r["namespace"]: r for r in await registry_rows(repo) if r["org"] == org}
    assert [r["active"] for r in rows.values()] == [False, False, False]
    assert purged == [store], "the content went once, with the last member"
    assert rows[store]["retiring"] is False and rows[store]["trunk_namespace"] == ""


async def test_a_join_racing_the_last_forget_either_joins_before_it_or_finds_the_store_retired(
    repo: CodeRepo,
) -> None:
    org, store, members = await _registered(repo, 1)
    newcomer = f"code-{os.urandom(3).hex()}-new"
    control = code_store_control(repo)

    async def admits(_org: str, _head: Any) -> bool:
        return True

    joined, _ = await asyncio.gather(
        control.join_member(
            org, members[0], newcomer, org_readable=True, pinned=False, admits=admits
        ),
        control.forget_member(org, members[0]),
        return_exceptions=True,
    )
    rows = {r["namespace"]: r for r in await registry_rows(repo) if r["org"] == org}
    live = [ns for ns, r in rows.items() if r["row_kind"] == "member" and r["active"]]
    if joined is None:
        assert live == [] and rows[store]["active"] is False, "the store retired with no member"
    else:
        # the join landed first: the forget then was not the last, and the store lives
        assert live == [newcomer] and rows[store]["active"] is True
        assert joined == store


async def test_two_creations_of_one_repository_meet_on_one_key(repo: CodeRepo) -> None:
    from server.core.errors import ValidationError

    org = unique_org("keeper")
    tag = os.urandom(3).hex()

    def creation(ns: str) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": ns,
            "repo": f"acme/{tag}",
            "git_remote": f"https://github.com/acme/{tag}.git",
            "branch": ns,
            "classification": "standard",
            "join_policy": "open",
            "path_prefixes": [],
            "exclude": [],
            "exclude_generated": True,
        }

    control = code_store_control(repo)
    out = await asyncio.gather(
        control.create_store(**creation(f"code-{tag}-a")),
        control.create_store(**creation(f"code-{tag}-b")),
        return_exceptions=True,
    )
    made = [o for o in out if isinstance(o, str)]
    refused = [o for o in out if isinstance(o, ValidationError)]
    assert len(made) == 1 and len(refused) == 1, "one store: the other creation joins it"
    assert refused[0].extra.get("code") == "REPO_EXISTS"
    keys = [k for k in await repo.store_keys() if k.body["org"] == org]
    assert len(keys) == 1


async def test_a_forget_that_stopped_after_its_first_write_is_finished_by_the_sweep(
    repo: CodeRepo,
) -> None:
    org, store, members = await _registered(repo, 1)
    control = code_store_control(repo)
    real = CodeRepo.drop_store_content
    calls = 0

    async def dies_once(self: CodeRepo, o: str, s: str) -> dict[str, int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("the process stopped in the purge")
        return await real(self, o, s)

    CodeRepo.drop_store_content = dies_once  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError):
            await control.forget_member(org, members[0])
        key = next(k for k in await repo.store_keys() if k.body["org"] == org)
        assert key.body["repository"]["retiring"] is True, "the key names the unfinished step"
        assert state.live_members(key.body) == []
        rows = [r for r in await control.read_rows() if r["org"] == org]
        assert await control.reap_memberless(rows) == [(org, store)]
    finally:
        CodeRepo.drop_store_content = real  # type: ignore[method-assign]
    key = next(k for k in await repo.store_keys() if k.body["org"] == org)
    assert key.body["repository"]["active"] is False
    assert key.body["repository"]["retiring"] is False
