"""Shard groups: `code_shard_group_namespaces` lists the code namespaces each group runs, a
workers pod serves the groups of `code_shard_groups` and owns an entry when the entry's
namespace is in a group it serves and it wins the rendezvous hash among that group's members,
whatever list of entries it reads. Nothing about a group is stored. With no group listed every
entry is the default group's and `test_code_entry_shards.py` holds as it is."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import mirrors, shards
from server.code.domain.index import repos
from server.settings import Settings, settings
from server.workers import leader
from tests.unit.claims_fake import FakeLeaseRows, lease_rows
from tests.unit.code_fixtures import repo_config

DEFAULT_PODS = ("loom-workers-0", "loom-workers-1")
HEAVY_PODS = ("loom-workers-heavy-0", "loom-workers-heavy-1")
GRACE_S = 600
FORMING_S = 300


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    shards._reset_for_tests()
    monkeypatch.setattr(settings, "code_shard_grace_s", GRACE_S)
    monkeypatch.setattr(settings, "code_shard_forming_s", FORMING_S)
    yield
    shards._reset_for_tests()


def _row(pod: str, group: str = "") -> str:
    return shards.member_prefix(group) + pod


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> FakeLeaseRows:
    """Two default-group pods and two pods of the group `heavy`, presence rows renewed now."""
    rows = lease_rows(monkeypatch)
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    for pod in DEFAULT_PODS:
        rows.seed(_row(pod), f"{pod}:1")
    for pod in HEAVY_PODS:
        rows.seed(_row(pod, "heavy"), f"{pod}:1")
    return rows


def _on(monkeypatch: pytest.MonkeyPatch, pod: str, groups: str = "") -> None:
    """This process is `pod`, serving the comma list `groups`."""
    monkeypatch.setattr(shards, "host", lambda: pod)
    monkeypatch.setattr(settings, "code_shard_groups", groups)


def _listed(monkeypatch: pytest.MonkeyPatch, **groups: list[str]) -> None:
    """Every process lists the same namespaces per group."""
    monkeypatch.setattr(settings, "code_shard_group_namespaces", json.dumps(groups))


def _entries(group: str, count: int = 24, prefix: str = "r") -> list[Any]:
    """Entries whose namespaces `_listed` puts in `group` (none: the default group)."""
    return [
        repo_config(
            org="o",
            namespace=f"code-{prefix}{group or 'd'}-{n}",
            git_dir=f"/repos/o__{prefix}{group or 'd'}{n}.git",
        )
        for n in range(count)
    ]


def _heavy(monkeypatch: pytest.MonkeyPatch, *sets: list[Any]) -> None:
    _listed(monkeypatch, heavy=[c.namespace for entries in sets for c in entries])


async def _until(check: Any, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


def test_the_default_group_keeps_todays_key_and_a_group_has_its_own_prefix() -> None:
    assert shards.member_prefix("") == shards.MEMBER_PREFIX == "code_shard/"
    assert shards.member_prefix("heavy") == "code_shard_group/heavy/"
    # A build that reads `code_shard/` by prefix never meets a group's row.
    assert not shards.member_prefix("heavy").startswith(shards.MEMBER_PREFIX)
    assert not shards.member_prefix("a").startswith(shards.member_prefix("ab"))
    assert not shards.member_prefix("ab").startswith(shards.member_prefix("a"))


@pytest.mark.asyncio
async def test_a_group_is_read_by_its_own_prefix_only(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _on(monkeypatch, DEFAULT_PODS[0])
    assert await shards.members() == sorted(DEFAULT_PODS)
    assert await shards.members("heavy") == sorted(HEAVY_PODS)
    assert await shards.members("other") == []
    # What a build with no groups reads: the default prefix holds no group row.


@pytest.mark.parametrize(
    "raw",
    [
        '{"heavy": ["code-a"], "other": ["code-a"]}',
        '{"Heavy Pods": ["code-a"]}',
        '{"heavy": "code-a"}',
        '{"heavy": [1]}',
        '["code-a"]',
    ],
)
def test_a_list_that_places_a_namespace_twice_or_names_a_bad_group_is_refused(raw: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(code_shard_group_namespaces=raw)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# ownership
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_pod_runs_only_its_groups_entries_and_nothing_runs_twice_or_by_nobody(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    default, heavy = _entries("", 24), _entries("heavy", 24)
    _heavy(monkeypatch, heavy)
    everything = [*default, *heavy]
    ran: dict[str, list[str]] = {}
    for pod, groups in [(p, "") for p in DEFAULT_PODS] + [(p, "heavy") for p in HEAVY_PODS]:
        _on(monkeypatch, pod, groups)
        ran[pod] = [c.namespace for c in await shards.owned(everything)]
    for pod in DEFAULT_PODS:
        assert set(ran[pod]) <= {c.namespace for c in default}
    for pod in HEAVY_PODS:
        assert set(ran[pod]) <= {c.namespace for c in heavy}
    seen = [ns for names in ran.values() for ns in names]
    assert sorted(seen) == sorted(c.namespace for c in everything), "once each, none missed"


@pytest.mark.asyncio
async def test_two_definitions_of_one_remote_run_each_on_its_own_groups_pod(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """A trunk in the default group and a release branch of the same remote in `heavy`, one
    clone: each runs where its namespace is listed, and the clone is swept from neither pod
    that keeps a definition using it."""
    kw = {"org": "o", "repo": "o/a", "git_dir": "/repos/o__a.git"}
    trunk = repo_config(namespace="code-a", git_branch="master", **kw)
    release = repo_config(namespace="code-a-26-8", git_branch="26.8", **kw)
    _listed(monkeypatch, heavy=["code-a-26-8"])
    both = [trunk, release]
    keeper = {
        "": shards.owner(shards.mirror_key(trunk), DEFAULT_PODS) or "",
        "heavy": shards.owner(shards.mirror_key(release), HEAVY_PODS) or "",
    }
    now = [1000.0]
    monkeypatch.setattr(shards, "time", SimpleNamespace(monotonic=lambda: now[0]))
    for group, expected in (("", [trunk]), ("heavy", [release])):
        _on(monkeypatch, keeper[group], group)
        assert await shards.owned(both) == expected
        shards._reset_for_tests()
        assert await shards.long_unkept(both) == []
        now[0] += GRACE_S
        assert await shards.long_unkept(both) == [], f"{keeper[group]} keeps the one clone"


@pytest.mark.asyncio
async def test_a_namespace_is_placed_by_its_group_and_an_unknown_one_by_the_default(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = [*_entries("", 24), *_entries("heavy", 24)]
    _heavy(monkeypatch, _entries("heavy", 24))
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    pairs = [(c.org, c.namespace) for c in entries] + [("o", "code-unknown")]
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    heavy = set(await shards.owned_namespaces(pairs))
    default: set[tuple[str, str]] = set()
    for pod in DEFAULT_PODS:
        _on(monkeypatch, pod)
        default |= set(await shards.owned_namespaces(pairs))
    assert heavy <= {(c.org, c.namespace) for c in entries if "heavy" in c.namespace}
    assert ("o", "code-unknown") in default and ("o", "code-unknown") not in heavy


@pytest.mark.asyncio
async def test_changing_the_list_and_restarting_moves_an_entry(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    (entry,) = _entries("", 1)
    _on(monkeypatch, shards.owner(shards.mirror_key(entry), DEFAULT_PODS) or "")
    assert await shards.owned([entry]) == [entry]
    _listed(monkeypatch, heavy=[entry.namespace])
    assert await shards.owned([entry]) == [] and not await shards.kept([entry])
    _on(monkeypatch, shards.owner(shards.mirror_key(entry), HEAVY_PODS) or "", "heavy")
    assert await shards.owned([entry]) == [entry]


@pytest.mark.asyncio
async def test_the_backport_gap_worker_places_a_trunk_by_its_namespace(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """The worker's call is `owned(trunks(), key=...)` over `(trunk, siblings)` tuples, as on
    main: the group lookup is by the entry itself, so the tuple is placed by its trunk."""
    from server.code.app.index import bootstrap
    from server.code.workers import backport_gaps

    table.seed(_row("loom-workers-heavy-solo", "heavy"), "solo:1")
    for pod in HEAVY_PODS:
        table.rows.pop(_row(pod, "heavy"), None)
    trunk = repo_config(org="o", namespace="code-t", git_dir="/repos/t.git", git_branch="master")
    plain = repo_config(org="o", namespace="code-p", git_dir="/repos/p.git", git_branch="master")
    _listed(monkeypatch, heavy=["code-t"])
    monkeypatch.setattr(backport_gaps, "trunks", lambda: [(trunk, []), (plain, [])])
    reached: list[str] = []

    async def first_index(cfg: Any, _repo: Any) -> bool:
        reached.append(cfg.namespace)
        return True

    async def refused() -> set[str]:
        return set()

    monkeypatch.setattr(bootstrap, "awaits_first_index", first_index)
    monkeypatch.setattr(backport_gaps.org_registry, "work_refused", refused)
    run = backport_gaps.BackportGapsResult()
    _on(monkeypatch, "loom-workers-heavy-solo", "heavy")
    await backport_gaps._run(run, repo=object(), code_repo=object())
    assert reached == ["code-t"]
    reached.clear()
    for pod in DEFAULT_PODS:
        _on(monkeypatch, pod)
        await backport_gaps._run(run, repo=object(), code_repo=object())
    assert reached == ["code-p"]


@pytest.mark.asyncio
async def test_the_release_branch_of_another_group_is_fetched_into_the_trunks_clone(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """`host_round` fetches every configured branch of a clone that is present, whichever pod
    indexes it: the trunk pod's clone of the one remote is brought to the tip the release
    branch's own pod published."""
    kw = {"org": "o", "repo": "o/a", "git_dir": "/repos/o__a.git"}
    trunk = repo_config(namespace="code-a", git_branch="master", **kw)
    release = repo_config(namespace="code-a-26-8", git_branch="26.8", **kw)
    _listed(monkeypatch, heavy=["code-a-26-8"])
    _on(monkeypatch, DEFAULT_PODS[0])
    monkeypatch.setattr(repos, "configured_repos", lambda: [trunk, release])
    assert list(mirrors._groups(repos.configured_repos())) == ["/repos/o__a.git"]
    tips = {"code-a": "a" * 40, "code-a-26-8": "b" * 40}

    class _Repo:
        async def get_state(self, org: str, namespace: str, key: str) -> str:
            return tips[namespace]

        async def open_pr_heads(self, org: str, namespace: str) -> dict[int, str]:
            return {}

    branches, _ = await mirrors._published_refs(
        _Repo(), mirrors._groups(repos.configured_repos())["/repos/o__a.git"]
    )
    assert branches == {"master": "a" * 40, "26.8": "b" * 40}


# ---------------------------------------------------------------------------
# mirrors, presence and forming, per group
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pod_keeps_one_row_per_group_it_serves_and_gives_both_up_aside(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    monkeypatch.setattr(shards, "_PRESENCE_CHECK_S", 0.01)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    aside = [""]
    monkeypatch.setattr(leader, "stand_aside_reason", lambda: aside[0])
    me = "loom-workers-both-2"
    _on(monkeypatch, me, "default,heavy")
    task = shards.start_presence()
    assert task is not None
    try:
        shards.warmed()
        await _until(lambda: table.live(_row(me)) and table.live(_row(me, "heavy")))
        assert me in await shards.members() and me in await shards.members("heavy")
        aside[0] = "configuration differs from the deployment's"
        await _until(
            lambda: table.holder(_row(me)) is None and table.holder(_row(me, "heavy")) is None
        )
        aside[0] = ""
        await _until(lambda: table.live(_row(me)) and table.live(_row(me, "heavy")))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_group_forms_on_its_own_members_and_runs_none_of_its_entries_meanwhile(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """The default pods have been members for longer than the forming window; a group with no
    member of its own is still a forming cell, and its wait holds back its entries alone."""
    for pod in HEAVY_PODS:
        table.age(_row(pod, "heavy"), GRACE_S + 1)
    for pod in DEFAULT_PODS:
        table.seed(_row(pod), f"{pod}:1", held_s=FORMING_S * 2)
    me = "loom-workers-both-0"
    _on(monkeypatch, me, "default,heavy")
    table.seed(_row(me), f"{me}:1", held_s=FORMING_S * 2)
    task = asyncio.create_task(shards.join_cold_cell())
    await _until(lambda: task.done() or shards._warm.is_set())
    assert not task.done(), "it waits for the group's pods"
    assert shards._forming_until - time.monotonic() == pytest.approx(FORMING_S, abs=1)
    table.seed(_row(me, "heavy"), f"{me}:2")
    heavy = _entries("heavy", 12)
    _heavy(monkeypatch, heavy)
    entries = [*_entries("", 12), *heavy]
    ran = await shards.owned(entries)
    assert ran and {shards.entry_group(c) for c in ran} == {""}, "the default group's entries run"
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    shards._reset_for_tests()
    _on(monkeypatch, DEFAULT_PODS[0])
    await shards.join_cold_cell()
    assert shards._forming_until == 0.0, "a default pod finds its own group formed"
