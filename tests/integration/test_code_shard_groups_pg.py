"""Shard groups on the Postgres store: real presence rows in `loom.leases` place one entry
per group among the pods of that group; a pod whose row is older than the grace leaves
its entries to its group's survivor; a group an entry names with no live pod surfaces in
the groups' gaps and the health problem. Every test uses a database of its own
(LOOM_PG_DSN)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from server.code.app.index import shard_groups, shards
from server.code.domain.index import repos
from server.core import pg
from server.observability.problems import HealthState, collect_problems
from server.settings import settings
from server.workers import leader
from tests.integration._pg_database import own_database
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "code_shard_grace_s", 600)
        monkeypatch.setattr(settings, "code_shard_forming_s", 0)
        shards._reset_for_tests()
        shard_groups.reset_for_tests()
        try:
            yield target
        finally:
            shards._reset_for_tests()
            shard_groups.reset_for_tests()
            await pg.close_pool()


async def _seed(
    name: str, holder: str, *, idle_s: float = 0, ttl_s: float = 60, held_s: float = 0
) -> None:
    """A presence row of `holder`, last renewed `idle_s` seconds ago on the Postgres clock."""
    await pg.execute(
        "INSERT INTO loom.leases (name, holder, nonce, token, acquired_at, renewed_at, ttl_s) "
        "VALUES ($1, $2, gen_random_uuid(), nextval('loom.lease_tokens'), "
        "now() - make_interval(secs => GREATEST($3::float8, $5::float8)), "
        "now() - make_interval(secs => $3), $4) "
        "ON CONFLICT (name) DO UPDATE SET holder = excluded.holder, nonce = excluded.nonce, "
        "token = excluded.token, acquired_at = excluded.acquired_at, "
        "renewed_at = excluded.renewed_at, ttl_s = excluded.ttl_s",
        name,
        holder,
        float(idle_s),
        float(ttl_s),
        float(held_s),
    )


def _entry(namespace: str, group: str):
    return repo_config(
        org="o",
        namespace=namespace,
        repo=f"o/{namespace}",
        git_dir=f"/repos/{namespace}.git",
        git_remote=f"github.com/o/{namespace}",
        git_branch="master",
        shard_group=group,
    )


def _on(monkeypatch: pytest.MonkeyPatch, host: str, groups: str) -> None:
    monkeypatch.setattr(shards, "host", lambda: host)
    monkeypatch.setattr(settings, "code_shard_groups", groups)


async def test_three_groups_place_one_entry_each_and_a_killed_pods_entry_moves(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    await _seed("code_shard/loom-workers-0", "default:1")
    await _seed("code_shard_group/heavy/loom-workers-heavy-0", "heavy-0:1")
    await _seed("code_shard_group/heavy/loom-workers-heavy-1", "heavy-1:1")
    await _seed("code_shard_group/vllm/loom-workers-vllm-0", "vllm-0:1")
    entries = [_entry("code-d", ""), _entry("code-h", "heavy"), _entry("code-v", "vllm")]
    keys = [shards.mirror_key(c) for c in entries]

    assert await shards.members() == ["loom-workers-0"]
    assert await shards.members("heavy") == ["loom-workers-heavy-0", "loom-workers-heavy-1"]
    assert await shards.members("vllm") == ["loom-workers-vllm-0"]
    pods = {
        "loom-workers-0": "",
        "loom-workers-heavy-0": "heavy",
        "loom-workers-heavy-1": "heavy",
        "loom-workers-vllm-0": "vllm",
    }
    owned: dict[str, list[str]] = {}
    for host, served in pods.items():
        _on(monkeypatch, host, served)
        owned[host] = [shards.mirror_key(c) for c in await shards.owned(entries)]
    assert owned["loom-workers-0"] == [keys[0]]
    assert owned["loom-workers-vllm-0"] == [keys[2]]
    winner = shards.owner(keys[1], ["loom-workers-heavy-0", "loom-workers-heavy-1"])
    loser = "loom-workers-heavy-1" if winner == "loom-workers-heavy-0" else "loom-workers-heavy-0"
    assert owned[winner] == [keys[1]] and owned[loser] == []
    assert sorted(k for keys_ in owned.values() for k in keys_) == sorted(keys)

    # The winner is killed: its row is older than the grace, so the group's one survivor
    # takes the entry and the killed pod owns nothing.
    await _seed(f"code_shard_group/heavy/{winner}", "dead:1", idle_s=601)
    assert await shards.members("heavy") == [loser]
    _on(monkeypatch, loser, "heavy")
    assert await shards.owned(entries) == [entries[1]]
    _on(monkeypatch, winner, "heavy")
    assert await shards.owned(entries) == []


async def test_a_group_with_no_pod_surfaces_in_gaps_and_health(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    entries = [_entry("code-d", ""), _entry("code-h", "heavy"), _entry("code-v", "vllm")]
    monkeypatch.setattr(repos, "local_repos", lambda: entries)
    monkeypatch.setattr(repos, "registry_unread", lambda: False)
    await _seed("code_shard/loom-workers-0", "default:1")
    await _seed("code_shard_group/heavy/loom-workers-heavy-0", "heavy:1")
    _on(monkeypatch, "loom-workers-0", "")

    await shard_groups.refresh()
    assert shard_groups.gaps() == ("vllm",)
    assert shard_groups.empty_group("vllm")
    assert not shard_groups.empty_group("heavy") and not shard_groups.empty_group("")
    (problem,) = [
        p
        for p in collect_problems(settings, HealthState(code_shard_gaps=shard_groups.gaps()))
        if p.code == "code_shard_group_empty"
    ]
    assert problem.severity == "error" and problem.source == "workers"
    assert "1 code shard group has no live workers pod" in problem.message
    assert "vllm" not in problem.message

    # A pod of `vllm` arrives: the entry is served and nothing is reported.
    await _seed("code_shard_group/vllm/loom-workers-vllm-0", "vllm:1")
    await shard_groups.refresh()
    assert shard_groups.gaps() == () and not shard_groups.empty_group("vllm")
