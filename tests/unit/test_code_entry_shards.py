"""In Postgres mode every workers pod runs the code ingest pass and the compiler tiers over
the code entries it owns: the rendezvous winner of an entry's mirror among the pods whose
presence row was renewed within `code_shard_grace_s`. A pod that does not lead starts only
those workers, which run while it does not stand aside, whatever the workers lease says.
A pod keeps only its shard's mirrors. ClickHouse-only runs every entry on the leader and
sends no statement for it (server/code/app/index/shards.py)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.index import compiler_tier, mirrors, shards
from server.code.app.index import ingest_pass as ingest_worker
from server.code.workers.scip_py_delta import CodeScipPyDeltaResult
from server.core import leases, pg
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import leader, pass_context, status_store
from server.workers import supervisor as sup
from server.workers.registry import WorkerSpec
from tests.unit.claims_fake import FakeLeaseRows, install_lease_rows, lease_rows
from tests.unit.code_fixtures import repo_config
from tests.unit.test_code_ingest_pass_budget import _cfg, _Clock, _wire_run
from tests.unit.test_code_tier_round_robin import _ingest_plans, _StateRepo

PODS = ("loom-workers-0", "loom-workers-1", "loom-workers-2")
GRACE_S = 600


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    shards._reset_for_tests()
    monkeypatch.setattr(settings, "code_shard_grace_s", GRACE_S)
    yield
    shards._reset_for_tests()


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> FakeLeaseRows:
    """A workers pod in Postgres mode, with the three pods' presence rows renewed now."""
    rows = lease_rows(monkeypatch)
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    for pod in PODS:
        rows.seed(shards.MEMBER_PREFIX + pod, f"{pod}:1")
    return rows


def _on(monkeypatch: pytest.MonkeyPatch, pod: str) -> None:
    monkeypatch.setattr(shards, "host", lambda: pod)


def _repos(count: int = 12, branches: int = 2) -> list[Any]:
    """`count` repositories of `branches` branches each; a repository's branches share
    its mirror."""
    return [
        repo_config(org="o", namespace=f"code-r{r}-b{b}", git_dir=f"/repos/o__r{r}.git")
        for r in range(count)
        for b in range(branches)
    ]


async def _owners(monkeypatch: pytest.MonkeyPatch, entries: list[Any]) -> dict[str, list[str]]:
    """Each pod's `owned` view of `entries`."""
    out = {}
    for pod in (*PODS, "loom-workers-3"):
        _on(monkeypatch, pod)
        out[pod] = [c.namespace for c in await shards.owned(entries)]
    return out


# ---------------------------------------------------------------------------
# ownership
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_with_three_ready_pods_each_entry_has_one_owner_and_branches_share_it(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = _repos()
    owners = await _owners(monkeypatch, entries)
    held = [ns for pod in PODS for ns in owners[pod]]
    assert sorted(held) == sorted(c.namespace for c in entries), "one owner each"
    assert all(owners[pod] for pod in PODS), "every pod owns some"
    assert owners["loom-workers-3"] == [], "a pod with no presence row owns nothing"
    for pod in PODS:
        repos = {ns.split("-b")[0] for ns in owners[pod]}
        assert len(owners[pod]) == 2 * len(repos), "a repository's branches stay together"


@pytest.mark.asyncio
async def test_a_pod_past_the_grace_owns_nothing_and_only_its_entries_move(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = _repos()
    before = await _owners(monkeypatch, entries)
    table.age(shards.MEMBER_PREFIX + PODS[2], GRACE_S + 1)
    after = await _owners(monkeypatch, entries)
    assert after[PODS[2]] == []
    for pod in PODS[:2]:
        assert set(before[pod]) <= set(after[pod]), "the others keep what they had"
    assert sorted(after[PODS[0]] + after[PODS[1]]) == sorted(c.namespace for c in entries)


@pytest.mark.asyncio
async def test_a_restart_within_the_grace_moves_no_entry(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = _repos()
    before = await _owners(monkeypatch, entries)
    name = shards.MEMBER_PREFIX + PODS[1]
    # Its process stopped five minutes ago: the row is past its TTL, inside the grace.
    table.age(name, 300)
    assert not table.live(name)
    assert await _owners(monkeypatch, entries) == before
    # The restarted process takes the row back once its warm-up is done.
    assert await leases.take(name, ttl_s=60, holder=f"{PODS[1]}:2") is not None
    assert await _owners(monkeypatch, entries) == before


@pytest.mark.asyncio
async def test_clickhouse_only_owns_every_entry_and_sends_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = install_lease_rows(monkeypatch)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _workers_pod(monkeypatch)
    entries = _repos(3)
    assert not leader.runs_shards()
    assert await shards.owned(entries) == entries
    assert await shards.kept(entries) == entries
    assert await shards.long_unkept(entries) == []
    assert await shards.heirs(entries) is None
    assert shards.start_presence() is None
    assert rows.sent == []


def _workers_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "serves_traffic", False)
    monkeypatch.setattr(settings, "deployment", True)
    monkeypatch.setattr(settings, "background_workers", "auto")
    monkeypatch.setattr(settings, "workers_process", "inline")


def test_only_a_postgres_workers_pod_runs_shards(monkeypatch: pytest.MonkeyPatch) -> None:
    _workers_pod(monkeypatch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert leader.runs_shards()
    for name, value in (
        ("serves_traffic", True),
        ("workers_process", "child"),
        ("background_workers", "on"),
    ):
        with monkeypatch.context() as m:
            m.setattr(settings, name, value)
            assert not leader.runs_shards(), name
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert not leader.runs_shards()


# ---------------------------------------------------------------------------
# the passes run their shard
# ---------------------------------------------------------------------------


def _mine(monkeypatch: pytest.MonkeyPatch, *namespaces: str) -> None:
    """This pod owns `namespaces` alone."""

    async def owned(entries: list[Any]) -> list[Any]:
        return [c for c in entries if c.namespace in namespaces]

    monkeypatch.setattr(shards, "owned", owned)


@pytest.mark.asyncio
async def test_a_tier_pass_runs_only_its_shards_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    _mine(monkeypatch, "code-b")
    monkeypatch.setattr(compiler_tier, "pg", SimpleNamespace(enabled=lambda: False))
    ran: list[str] = []

    async def run_repo(repo: Any, cfg: Any, result: Any) -> None:
        ran.append(cfg.namespace)

    entries = [repo_config(org="o", namespace=n) for n in ("code-a", "code-b", "code-c")]
    pass_context.begin("code_scip_py_delta")
    try:
        with (
            patch("server.code.store.index.CodeRepo", return_value=_StateRepo()),
            patch("server.code.domain.index.repos.configured_repos", return_value=entries),
            patch.object(compiler_tier, "worker_owns", AsyncMock(return_value=True)),
        ):
            await compiler_tier.run_tier(
                "code_scip_py_delta",
                "python",
                "scip_commit_py",
                CodeScipPyDeltaResult(),
                run_repo,
            )
    finally:
        pass_context.clear()
    assert ran == ["code-b"]


def test_an_ingest_pass_runs_only_its_shards_entries_and_a_refresh_any(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = _cfg("code-a"), _cfg("code-b")
    order = _wire_run(monkeypatch, [a, b], _ingest_plans(a, b), _Clock())
    monkeypatch.setattr(
        ingest_worker,
        "selected_repos",
        lambda org="", namespace="": [c for c in (a, b) if namespace in ("", c.namespace)],
    )
    monkeypatch.setattr(ingest_worker, "pg", SimpleNamespace(enabled=lambda: False))
    _mine(monkeypatch, "code-b")
    asyncio.run(ingest_worker.run_pass())
    assert [step for step in order if step.startswith("commits:")] == ["commits:code-b"]
    order.clear()
    asyncio.run(ingest_worker.run_pass("o", "code-a"))
    assert [step for step in order if step.startswith("commits:")] == ["commits:code-a"]


# ---------------------------------------------------------------------------
# the supervisor on a workers pod
# ---------------------------------------------------------------------------


async def _until(check: Callable[[], bool], timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


class _StaleLease:
    """A workers lease this process does not hold."""

    held, reason, error, given_up = False, "held by another process", "", ""

    def remaining_s(self) -> float:
        return 0.0

    def fresh(self) -> bool:
        return False


@pytest.fixture
def pod(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[bool]]:
    """A workers pod that does not lead, with one sharded and one leader-only worker; each
    pass records whether a stop was requested."""
    passes: dict[str, list[bool]] = {"code": [], "other": []}

    def _pass(name: str) -> Callable[[], Any]:
        async def run() -> None:
            passes[name].append(pass_context.stop_requested())

        return run

    async def _no_stagger(_spec: Any) -> Any:
        return 0.0, sup.LoopState()

    async def _drained() -> None:
        return None

    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    monkeypatch.setattr(leader, "_CURRENT", _StaleLease())
    monkeypatch.setattr(leader, "stand_aside_reason", lambda: "")
    monkeypatch.setattr(sup, "_begin_loop", _no_stagger)
    monkeypatch.setattr(sup, "_STALE_LEASE_RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(status_store, "drain", _drained)
    monkeypatch.setattr(sup, "_record_status_row", lambda *a, **k: None)
    monkeypatch.setattr(
        sup,
        "enabled_workers",
        lambda: [
            WorkerSpec("code", 0.01, _pass("code"), sharded=True),
            WorkerSpec("other", 0.01, _pass("other")),
        ],
    )
    return passes


@pytest.mark.asyncio
async def test_a_workers_pod_that_does_not_lead_runs_only_the_sharded_workers(
    pod: dict[str, list[bool]],
) -> None:
    s = sup.WorkerSupervisor()
    s.start_all(sharded_only=True)
    await _until(lambda: len(pod["code"]) >= 2)
    assert [t.get_name() for t in s._tasks] == ["loom-worker:code"]
    assert pod["other"] == []
    assert not any(pod["code"]), "a stale workers lease stops no sharded pass"
    await s.stop_all(drain_timeout_s=1)


@pytest.mark.asyncio
async def test_a_lost_lease_stops_the_leaders_workers_and_keeps_the_sharded_ones(
    monkeypatch: pytest.MonkeyPatch, pod: dict[str, list[bool]]
) -> None:
    monkeypatch.setattr(leader, "_CURRENT", None)  # the lease is held: every worker runs
    s = sup.WorkerSupervisor()
    s.start_all()
    await _until(lambda: bool(pod["code"]) and bool(pod["other"]))
    code_task = next(t for t in s._tasks if t.get_name() == "loom-worker:code")
    await s.stop_all(drain_timeout_s=1, keep_sharded=True)
    assert not code_task.done()
    ran = len(pod["code"])
    await _until(lambda: len(pod["code"]) > ran)
    # The lease again: the sharded worker is not started twice.
    s.start_all()
    assert [t.get_name() for t in s._tasks].count("loom-worker:code") == 1
    assert next(t for t in s._tasks if t.get_name() == "loom-worker:code") is code_task
    await s.stop_all(drain_timeout_s=1)
    assert code_task.done()


@pytest.mark.asyncio
async def test_a_sharded_pass_stops_when_the_pod_stands_aside(
    monkeypatch: pytest.MonkeyPatch, pod: dict[str, list[bool]]
) -> None:
    aside = [""]
    monkeypatch.setattr(leader, "stand_aside_reason", lambda: aside[0])
    spec = WorkerSpec("code", 1, AsyncMock(), sharded=True)
    assert sup._lease_fresh(spec)
    assert not sup._lease_fresh(WorkerSpec("other", 1, AsyncMock()))
    pass_context.begin("code", sharded=True)
    try:
        assert not pass_context.stop_requested()
        aside[0] = "configuration differs from the deployment's"
        assert pass_context.stop_requested()
        assert not sup._lease_fresh(spec)
    finally:
        pass_context.clear()


def test_clickhouse_only_a_sharded_worker_follows_the_workers_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(leader, "_CURRENT", _StaleLease())
    assert not sup._lease_fresh(WorkerSpec("code_ingest", 1, AsyncMock(), sharded=True))


# ---------------------------------------------------------------------------
# presence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pod_joins_after_its_warm_up_keeps_its_row_through_a_drain_and_leaves_aside(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    from server.core import readiness

    monkeypatch.setattr(shards, "_PRESENCE_CHECK_S", 0.01)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    me = "loom-workers-3"
    _on(monkeypatch, me)
    name = shards.MEMBER_PREFIX + me
    aside, draining = [""], [False]
    monkeypatch.setattr(leader, "stand_aside_reason", lambda: aside[0])
    monkeypatch.setattr(readiness, "draining", lambda: draining[0])
    task = shards.start_presence()
    assert task is not None
    try:
        await asyncio.sleep(0.05)
        assert table.holder(name) is None, "not before the warm-up"
        shards.warmed()
        await _until(lambda: table.live(name))
        assert me in await shards.members()
        draining[0], aside[0] = True, "this process is draining"
        await asyncio.sleep(0.05)
        assert table.live(name), "a drain is a restart: the row stays"
        draining[0], aside[0] = False, "configuration differs from the deployment's"
        await _until(lambda: table.holder(name) is None)
        assert me not in await shards.members()
        aside[0] = ""
        await _until(lambda: table.live(name))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# mirrors follow the shard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_mirror_not_kept_for_the_grace_is_dropped_and_one_kept_again_is_not(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = _repos(6, 1)
    _on(monkeypatch, PODS[0])
    mine = {c.namespace for c in await shards.kept(entries)}
    others = [c for c in entries if c.namespace not in mine]
    assert mine and others
    now = [1000.0]
    monkeypatch.setattr(shards, "time", SimpleNamespace(monotonic=lambda: now[0]))
    assert await shards.long_unkept(entries) == []
    now[0] += GRACE_S - 1
    assert await shards.long_unkept(entries) == []
    now[0] += 1
    assert await shards.long_unkept(entries) == others
    # Pod 1 leaves: pod 0 keeps some of its mirrors again, and their clock starts over.
    table.age(shards.MEMBER_PREFIX + PODS[1], GRACE_S + 1)
    regained = {c.namespace for c in await shards.kept(entries)} - mine
    assert regained
    assert {c.namespace for c in await shards.long_unkept(entries)} == {
        c.namespace for c in others
    } - regained


@pytest.mark.asyncio
async def test_the_sweep_removes_the_mirror_and_checkouts_of_an_entry_not_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from server.code.domain.index import repos
    from server.code.store import index as store

    root = tmp_path / "repos"
    monkeypatch.setattr(settings, "code_repos_root", str(root))
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    kept, gone = (
        repo_config(
            org="o",
            namespace=f"code-{n}",
            git_dir=str(root / f"o__{n}.git"),
            scip_checkout_dir=str(root / f"checkout-code-{n}"),
        )
        for n in ("kept", "gone")
    )
    for path in (kept.git_dir, gone.git_dir, kept.scip_checkout_dir, gone.scip_checkout_dir):
        os.makedirs(path)
        os.utime(path, (time.time() - 3600, time.time() - 3600))
    os.makedirs(gone.scip_checkout_dir + ".python")
    os.utime(gone.scip_checkout_dir + ".python", (time.time() - 3600, time.time() - 3600))

    class _Repo:
        async def registry_rows(self) -> list[dict[str, Any]]:
            return [{"org": "o", "namespace": "code-gone", "repo": "o/gone", "active": True}]

    async def long_unkept(entries: list[Any]) -> list[Any]:
        return [c for c in entries if c.namespace == "code-gone"]

    monkeypatch.setattr(store, "CodeRepo", _Repo)
    monkeypatch.setattr(repos, "configured_repos", lambda: [kept, gone])
    monkeypatch.setattr(repos, "config_error_count", lambda: 0)
    monkeypatch.setattr(shards, "long_unkept", long_unkept)
    removed = {os.path.basename(p) for p in await mirrors.sweep()}
    assert removed == {"o__gone.git", "checkout-code-gone", "checkout-code-gone.python"}


@pytest.mark.asyncio
async def test_the_warm_up_clones_only_the_shards_mirrors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.index import repos
    from server.code.store import index as store

    entries = [
        repo_config(
            org="o",
            namespace=f"code-{n}",
            git_dir=f"/nowhere/o__{n}.git",
            git_remote=f"https://github.com/o/{n}.git",
        )
        for n in ("a", "b")
    ]

    class _Repo:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            return "h" * 40

    async def kept(cfgs: list[Any]) -> list[Any]:
        return [c for c in cfgs if c.namespace == "code-b"]

    async def nothing() -> None:
        return None

    monkeypatch.setattr(store, "CodeRepo", _Repo)
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(mirrors.repo_registry, "refresh_db_repos", nothing)
    monkeypatch.setattr(settings, "code_history_clone_on_read", True)
    monkeypatch.setattr(shards, "kept", kept)
    assert [c.namespace for c in await mirrors._clone_candidates()] == ["code-b"]


def _write_packs(git_dirs: Any, size: int) -> None:
    """One pack of `size` bytes in each mirror."""
    for git_dir in git_dirs:
        os.makedirs(os.path.join(git_dir, "objects", "pack"))
        with open(os.path.join(git_dir, "objects", "pack", "p.pack"), "wb") as f:
            f.write(b"x" * size)


@pytest.mark.asyncio
async def test_the_mirror_gauge_counts_pack_bytes_by_heir(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows, tmp_path: Any
) -> None:
    monkeypatch.setattr(metrics_gauges, "_code_mirror_bytes", {})
    monkeypatch.setattr(metrics_gauges, "_code_mirror_disk", [])
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path))
    entries = [
        repo_config(org="o", namespace=f"code-r{r}", git_dir=str(tmp_path / f"o__r{r}.git"))
        for r in range(8)
    ]
    _on(monkeypatch, PODS[0])
    heirs = await shards.heirs(entries)
    assert heirs and set(heirs.values()) <= set(PODS[1:])
    _write_packs(heirs, 100)
    await mirrors._publish_mirror_bytes(entries)
    by_heir, disk = metrics_gauges.code_mirror_bytes()
    assert by_heir["all"] == 100 * len(heirs)
    assert sum(v for k, v in by_heir.items() if k != "all") == 100 * len(heirs)
    assert disk and disk[0] > 0
