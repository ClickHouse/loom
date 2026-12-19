"""Shard groups: an entry runs in the one group it names (`RepoConfig.shard_group`, "" the
default group), a workers pod serves the groups of `code_shard_groups` and owns an entry
when the entry's group is one of its own and it wins the rendezvous hash among that group's
members, whatever list of entries it reads. A group an entry names that no pod serves
surfaces as a health problem and on the entry's row. With no group named anywhere every
entry is the default group's and `test_code_entry_shards.py` holds as it is."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import mirrors, repo_registry, shard_groups, shards
from server.code.domain.index import repos
from server.core import leases
from server.observability.problems import HealthState, collect_problems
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
    shard_groups.reset_for_tests()
    monkeypatch.setattr(settings, "code_shard_grace_s", GRACE_S)
    monkeypatch.setattr(settings, "code_shard_forming_s", FORMING_S)
    yield
    shards._reset_for_tests()
    shard_groups.reset_for_tests()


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


def _entries(group: str, count: int = 24, prefix: str = "r") -> list[Any]:
    return [
        repo_config(
            org="o",
            namespace=f"code-{prefix}{group or 'd'}-{n}",
            git_dir=f"/repos/o__{prefix}{group or 'd'}{n}.git",
            shard_group=group,
        )
        for n in range(count)
    ]


def _everything() -> list[Any]:
    """The whole set of entries, as every pod reads it: both groups, operator or registry."""
    registry = [dataclasses.replace(c, source="registry") for c in _entries("heavy", 6, "s")]
    return [*_entries(""), *_entries("heavy"), *registry, *_entries("", 6, "s")]


async def _until(check: Any, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# names, keys and membership
# ---------------------------------------------------------------------------


def test_the_default_group_keeps_todays_key_and_a_group_has_its_own_prefix() -> None:
    assert shards.member_prefix("") == shards.MEMBER_PREFIX == "code_shard/"
    assert shards.member_prefix("heavy") == "code_shard_group/heavy/"
    # A build that reads `code_shard/` by prefix never meets a group's row.
    assert not shards.member_prefix("heavy").startswith(shards.MEMBER_PREFIX)
    assert not shards.member_prefix("a").startswith(shards.member_prefix("ab"))
    assert not shards.member_prefix("ab").startswith(shards.member_prefix("a"))


@pytest.mark.parametrize(
    ("raw", "groups"),
    [
        ("", ("",)),
        ("heavy", ("heavy",)),
        ("default", ("",)),
        ("default,heavy", ("", "heavy")),
        ("heavy,default,heavy", ("heavy", "")),
        ("a.b,c_d,e-f", ("a.b", "c_d", "e-f")),
    ],
)
def test_a_pods_groups_are_the_names_of_its_list_and_the_default_when_it_is_empty(
    monkeypatch: pytest.MonkeyPatch, raw: str, groups: tuple[str, ...]
) -> None:
    monkeypatch.setattr(settings, "code_shard_groups", raw)
    assert shards.groups() == groups


@pytest.mark.parametrize("raw", ["Heavy", "a/b", "-x", "x" * 33, "a b", "a,,b", ",a", "é"])
def test_a_list_outside_the_pattern_is_refused(raw: str) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(code_shard_groups=raw)  # type: ignore[call-arg]


@pytest.mark.parametrize("raw", ["", "heavy", "vllm.b70", "g_1,a-b", "9", "default,heavy"])
def test_a_list_inside_the_pattern_is_taken(raw: str) -> None:
    assert Settings(code_shard_groups=raw).code_shard_groups == raw  # type: ignore[call-arg]


def test_a_presence_row_names_its_group() -> None:
    assert shard_groups.group_of_row("code_shard/pod-0") == ""
    assert shard_groups.group_of_row("code_shard_group/heavy/pod-0") == "heavy"
    for name in ("code_shard/", "code_shard/a/b", "code_shard_group/heavy", "code_shard_group//x"):
        assert shard_groups.group_of_row(name) is None
    assert shard_groups.group_of_row("code_ingest:o/ns") is None


@pytest.mark.asyncio
async def test_a_group_is_read_by_its_own_prefix_only(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _on(monkeypatch, DEFAULT_PODS[0])
    assert await shards.members() == sorted(DEFAULT_PODS)
    assert await shards.members("heavy") == sorted(HEAVY_PODS)
    assert await shards.members("other") == []
    # What a build with no groups reads: the default prefix holds no group row.
    old = await leases.rows_renewed_within(shards.MEMBER_PREFIX, GRACE_S)
    assert sorted(old) == sorted(_row(p) for p in DEFAULT_PODS)


# ---------------------------------------------------------------------------
# an operator entry's group, a registry row's group
# ---------------------------------------------------------------------------


def _operator_list(
    monkeypatch: pytest.MonkeyPatch, entries: list[dict[str, Any]], groups: str
) -> Any:
    import json

    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    monkeypatch.setattr(settings, "code_shard_groups", groups)
    errors: dict[str, str] = {}
    return repos._configured_from_env(settings, errors), errors


def test_an_operator_entry_without_a_group_is_the_default_groups_on_every_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = [
        {"org": "o", "namespace": "code-a", "repo": "o/a"},
        {"org": "o", "namespace": "code-b", "repo": "o/b", "shard_group": "vllm"},
        {"org": "o", "namespace": "code-c", "repo": "o/c", "shard_group": "default"},
        {"org": "o", "namespace": "code-d", "repo": "o/d", "shard_group": ""},
    ]
    for pod_groups in ("heavy,vllm", "", "default,heavy"):
        got, errors = _operator_list(monkeypatch, listed, pod_groups)
        assert errors == {}
        assert {c.namespace: c.shard_group for c in got} == {
            "code-a": "",
            "code-b": "vllm",
            "code-c": "",
            "code-d": "",
        }, f"read by a pod serving {pod_groups!r}"


@pytest.mark.asyncio
async def test_an_unnamed_operator_entry_is_not_owned_by_a_named_group_pod(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """One identical list on every pod: the unnamed entries stay the default group's."""
    listed = [{"org": "o", "namespace": f"code-{n}", "repo": f"o/r{n}"} for n in range(12)]
    got, _ = _operator_list(monkeypatch, listed, "heavy")
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    assert await shards.owned(got) == [] and await shards.kept(got) == []
    placed = [shards.owner(shards.mirror_key(c), DEFAULT_PODS) for c in got]
    pod = DEFAULT_PODS[0]
    _on(monkeypatch, pod)
    assert await shards.owned(got) == [c for c, p in zip(got, placed, strict=True) if p == pod]


def test_the_entries_of_one_repository_name_one_group(monkeypatch: pytest.MonkeyPatch) -> None:
    same = {"org": "o", "repo": "o/a", "git_dir": "/repos/a.git"}
    listed = [
        {**same, "namespace": "code-a", "shard_group": "heavy"},
        {**same, "namespace": "code-a-26-8", "git_branch": "26.8", "shard_group": "heavy"},
        {**same, "namespace": "code-a-26-7", "git_branch": "26.7"},
        {"org": "o", "namespace": "code-b", "repo": "o/b"},
    ]
    got, errors = _operator_list(monkeypatch, listed, "")
    assert [c.namespace for c in got] == ["code-a", "code-a-26-8", "code-b"]
    assert "one group" in errors["shard_group:code-a-26-7"]
    assert "shard group 'heavy'" in errors["shard_group:code-a-26-7"]


def test_an_operator_entry_naming_a_bad_group_is_skipped_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = [
        {"org": "o", "namespace": "code-a", "repo": "o/a", "shard_group": "Heavy Pods"},
        {"org": "o", "namespace": "code-b", "repo": "o/b"},
    ]
    got, errors = _operator_list(monkeypatch, listed, "")
    assert [c.namespace for c in got] == ["code-b"]
    assert "shard group 'Heavy Pods'" in errors["shard_group:code-a"]


def test_the_scalar_entry_is_the_default_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_repo", "o/a")
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "code-a")
    monkeypatch.setattr(settings, "code_shard_groups", "heavy")
    (entry,) = repos._configured_from_env(settings, {})
    assert entry.shard_group == ""


def test_a_registry_row_carries_its_group_and_a_branch_inherits_it() -> None:
    cfg = repo_registry.row_to_config(
        {"org": "o", "namespace": "code-a", "repo": "o/a", "shard_group": "vllm"}
    )
    assert cfg.shard_group == "vllm" and cfg.source == "registry"
    assert repo_registry.indexing_columns(cfg)["shard_group"] == "vllm"
    # A row from before the column, and a name the pattern refuses, read as the default.
    assert (
        repo_registry.row_to_config({"org": "o", "namespace": "n", "repo": "o/a"}).shard_group == ""
    )
    bad = repo_registry.row_to_config(
        {"org": "o", "namespace": "n", "repo": "o/a", "shard_group": "A/B"}
    )
    assert bad.shard_group == ""


# ---------------------------------------------------------------------------
# ownership
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_pod_reads_every_entry_and_owns_those_of_its_groups_it_wins(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = _everything()
    ran: dict[str, set[str]] = {}
    for pod, groups in [(p, "") for p in DEFAULT_PODS] + [(p, "heavy") for p in HEAVY_PODS]:
        _on(monkeypatch, pod, groups)
        ran[pod] = {c.namespace for c in await shards.owned(entries)}
    everyone = [ns for owned in ran.values() for ns in owned]
    assert sorted(everyone) == sorted(c.namespace for c in entries), "one owner each"
    assert all(ran.values()), "the hash balances inside each group"
    for pod in HEAVY_PODS:
        assert {c.shard_group for c in entries if c.namespace in ran[pod]} == {"heavy"}
    for pod in DEFAULT_PODS:
        assert {c.shard_group for c in entries if c.namespace in ran[pod]} == {""}
    # Registry or operator, an entry of the group `heavy` is the group's.
    registry = {c.namespace for c in entries if c.source == "registry"}
    assert registry & (ran[HEAVY_PODS[0]] | ran[HEAVY_PODS[1]]) == registry


@pytest.mark.asyncio
async def test_a_pod_not_serving_an_entrys_group_owns_none_of_them(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _on(monkeypatch, "loom-workers-other-0", "other")
    assert await shards.owned(_everything()) == []
    # A group alone in its pod: that pod owns every entry of the group.
    table.seed(_row("loom-workers-other-0", "other"), "x:1")
    assert await shards.owned(_entries("other", 5)) == _entries("other", 5)


@pytest.mark.asyncio
async def test_a_pod_serving_two_groups_owns_each_among_that_groups_members(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    both = "loom-workers-both-0"
    table.seed(_row(both), f"{both}:1")
    table.seed(_row(both, "heavy"), f"{both}:1")
    entries = [*_entries("", 40), *_entries("heavy", 40)]
    _on(monkeypatch, both, "default,heavy")
    mine = await shards.owned(entries)
    by_group = {g: [c for c in mine if c.shard_group == g] for g in ("", "heavy")}
    assert by_group[""] and by_group["heavy"]
    for g, members in (("", {*DEFAULT_PODS, both}), ("heavy", {*HEAVY_PODS, both})):
        expected = [
            c
            for c in entries
            if c.shard_group == g and shards.owner(shards.mirror_key(c), members) == both
        ]
        assert by_group[g] == expected


@pytest.mark.asyncio
async def test_with_no_group_named_anywhere_placement_is_todays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = lease_rows(monkeypatch)
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    for pod in DEFAULT_PODS:
        rows.seed(shards.MEMBER_PREFIX + pod, f"{pod}:1")
    entries = [*_entries("", 10), *_entries("", 10, "s")]
    placed = []
    for pod in DEFAULT_PODS:
        _on(monkeypatch, pod)
        placed += [c.namespace for c in await shards.owned(entries)]
    assert sorted(placed) == sorted(c.namespace for c in entries)
    for c in entries:  # the rendezvous winner among all members
        _on(monkeypatch, shards.owner(shards.mirror_key(c), DEFAULT_PODS) or "")
        assert c in await shards.owned([c])


@pytest.mark.asyncio
async def test_a_namespace_is_placed_by_its_entrys_group_and_a_nameless_one_by_the_default(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = _everything()
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    pairs = [(c.org, c.namespace) for c in entries] + [("o", "code-unknown")]
    ran: dict[str, set[tuple[str, str]]] = {}
    for pod, groups in [*[(p, "heavy") for p in HEAVY_PODS], *[(p, "") for p in DEFAULT_PODS]]:
        _on(monkeypatch, pod, groups)
        ran[pod] = set(await shards.owned_namespaces(pairs))
    heavy = ran[HEAVY_PODS[0]] | ran[HEAVY_PODS[1]]
    default = ran[DEFAULT_PODS[0]] | ran[DEFAULT_PODS[1]]
    assert heavy == {(c.org, c.namespace) for c in entries if c.shard_group == "heavy"}
    assert ("o", "code-unknown") in default and ("o", "code-unknown") not in heavy
    assert not heavy & default


@pytest.mark.asyncio
async def test_a_move_to_another_group_moves_the_owner_on_the_next_read(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    (entry,) = _entries("", 1)
    moved = dataclasses.replace(entry, shard_group="heavy")
    _on(monkeypatch, DEFAULT_PODS[0])
    _on(monkeypatch, shards.owner(shards.mirror_key(entry), DEFAULT_PODS) or "")
    assert await shards.owned([entry]) == [entry] and await shards.owned([moved]) == []
    assert not await shards.kept([moved]), "its mirror leaves with it"
    _on(monkeypatch, shards.owner(shards.mirror_key(moved), HEAVY_PODS) or "", "heavy")
    assert await shards.owned([moved]) == [moved] and await shards.owned([entry]) == []


@pytest.mark.asyncio
async def test_items_wrapping_an_entry_are_filtered_by_the_entrys_group(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    trunks = [(c, []) for c in [*_entries("", 4), *_entries("heavy", 4)]]
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    assert [t[0].shard_group for t in shards.of_group(trunks, lambda t: t[0])] == ["heavy"] * 4
    _on(monkeypatch, DEFAULT_PODS[0], "default,heavy")
    assert shards.of_group(trunks, lambda t: t[0]) == trunks
    monkeypatch.setattr(leader, "runs_shards", lambda: False)
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    assert shards.of_group(trunks, lambda t: t[0]) == trunks, "outside a workers pod, all"


@pytest.mark.asyncio
async def test_the_backport_gap_worker_places_a_trunk_in_its_own_group(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    """The worker's call is `owned(trunks(), ...)` over `(trunk, siblings)` tuples: the
    only pod of `heavy` owns its trunk, and a default pod owns none of the heavy ones."""
    from server.code.app.index import bootstrap
    from server.code.workers import backport_gaps

    table.seed(_row("loom-workers-heavy-solo", "heavy"), "solo:1")
    for pod in HEAVY_PODS:
        table.rows.pop(_row(pod, "heavy"), None)
    trunk = repo_config(
        org="o",
        namespace="code-t",
        git_dir="/repos/t.git",
        git_branch="master",
        shard_group="heavy",
    )
    plain = repo_config(org="o", namespace="code-p", git_dir="/repos/p.git", git_branch="master")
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
    for pod in DEFAULT_PODS:  # the default group's pods own the plain trunk among them
        _on(monkeypatch, pod)
        await backport_gaps._run(run, repo=object(), code_repo=object())
    assert reached == ["code-p"], "one default pod wins it; the heavy trunk is no default pod's"


# ---------------------------------------------------------------------------
# mirrors follow the group
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pod_keeps_the_mirrors_of_its_groups_and_sweeps_the_others(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = [*_entries("", 8), *_entries("heavy", 8)]
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    kept = await shards.kept(entries)
    assert kept and {c.shard_group for c in kept} == {"heavy"}
    now = [1000.0]
    monkeypatch.setattr(shards, "time", SimpleNamespace(monotonic=lambda: now[0]))
    assert await shards.long_unkept(entries) == []
    now[0] += GRACE_S
    gone = await shards.long_unkept(entries)
    assert {c.namespace for c in gone} >= {c.namespace for c in entries if not c.shard_group}
    assert not {c.namespace for c in gone} & {c.namespace for c in kept}


@pytest.mark.asyncio
async def test_the_mirror_gauge_heirs_are_the_entrys_groups_other_members(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    entries = [*_entries("", 24), *_entries("heavy", 24)]
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    heirs = await shards.heirs(entries)
    assert heirs is not None and set(heirs.values()) == {HEAVY_PODS[1]}
    assert set(heirs) <= {shards.mirror_key(c) for c in entries if c.shard_group}


@pytest.mark.asyncio
async def test_the_warm_up_clones_the_mirrors_of_the_pods_groups_only(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    class _Repo:
        async def get_state(self, org: str, namespace: str, key: str) -> str:
            return "a" * 40

    entries = [*_entries("", 8), *_entries("heavy", 8)]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(mirrors.repo_registry, "refresh_db_repos", AsyncMock())
    monkeypatch.setattr(mirrors.code_store, "CodeRepo", _Repo)
    monkeypatch.setattr(mirrors, "_absent_reason", lambda cfg: "")
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    cloned = await mirrors._clone_candidates()
    assert cloned and {c.shard_group for c in cloned} == {"heavy"}
    _on(monkeypatch, DEFAULT_PODS[0])
    assert {c.shard_group for c in await mirrors._clone_candidates()} == {""}


# ---------------------------------------------------------------------------
# presence and forming, per group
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
    entries = [*_entries("", 12), *_entries("heavy", 12)]
    ran = await shards.owned(entries)
    assert ran and {c.shard_group for c in ran} == {""}, "the default group's entries run"
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    shards._reset_for_tests()
    _on(monkeypatch, DEFAULT_PODS[0])
    await shards.join_cold_cell()
    assert shards._forming_until == 0.0, "a default pod finds its own group formed"


# ---------------------------------------------------------------------------
# a group no pod serves
# ---------------------------------------------------------------------------


def test_a_group_needs_a_pod_when_an_entry_names_it_or_it_was_seen() -> None:
    empty = shard_groups.empty
    assert empty({"": 2, "heavy": 2}, {"", "heavy"}, {"heavy"}) == set()
    assert empty({"": 2}, {"", "heavy"}, {"heavy"}) == {"heavy"}
    assert empty({"heavy": 2}, {"", "heavy"}, {"heavy"}) == {""}
    assert empty({"heavy": 2}, {"heavy"}, {"heavy"}) == set(), "no entry needs the default"
    assert empty({"": 2}, set(), {"heavy"}) == {"heavy"}, "a group that was running"
    assert empty({}, {""}, set()) == set(), "no group in use: nothing to report"
    assert empty({}, set(), set()) == set()


def _deployment(monkeypatch: pytest.MonkeyPatch, entries: list[Any]) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(repos, "local_repos", lambda: entries)
    monkeypatch.setattr(repos, "registry_unread", lambda: False)


@pytest.mark.asyncio
async def test_no_group_anywhere_reports_nothing_even_with_no_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_rows(monkeypatch)
    _deployment(monkeypatch, _entries("", 3))
    monkeypatch.setattr(settings, "code_shard_forming_s", 0)
    _on(monkeypatch, DEFAULT_PODS[0])
    await shard_groups.refresh()
    assert shard_groups.gaps() == ()
    assert not shard_groups.empty_group("")


@pytest.mark.asyncio
async def test_an_entry_naming_a_group_no_pod_serves_is_reported_after_the_hold_and_marked(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows, caplog: pytest.LogCaptureFixture
) -> None:
    entries = [*_entries("", 2), *_entries("vllm", 2)]
    _deployment(monkeypatch, entries)
    _on(monkeypatch, DEFAULT_PODS[0])
    clock = [1000.0]
    monkeypatch.setattr(shard_groups, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    with caplog.at_level("WARNING", logger="loom.code_index.shard_groups"):
        await shard_groups.refresh()
        assert shard_groups.gaps() == (), "a starting group joins within the forming window"
        assert shard_groups.empty_group("vllm") and not shard_groups.empty_group("")
        assert "vllm" in shard_groups.no_pod_warning("vllm")
        clock[0] += FORMING_S
        await shard_groups.refresh()
    assert shard_groups.gaps() == ("vllm",)
    assert "vllm" in caplog.text
    table.seed(_row("loom-workers-vllm-0", "vllm"), "x:1")
    await shard_groups.refresh()
    assert shard_groups.gaps() == () and shard_groups.no_pod_warning("vllm") == ""


@pytest.mark.asyncio
async def test_the_default_group_with_no_pod_is_reported_once_a_group_is_in_use(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    registry = [dataclasses.replace(c, source="registry") for c in _entries("", 3, "s")]
    _deployment(monkeypatch, [*registry, *_entries("heavy", 2)])
    monkeypatch.setattr(settings, "code_shard_forming_s", 0)
    for pod in DEFAULT_PODS:
        table.age(_row(pod), GRACE_S + 1)
    _on(monkeypatch, HEAVY_PODS[0], "heavy")
    await shard_groups.refresh()
    assert shard_groups.gaps() == ("default",)


@pytest.mark.asyncio
async def test_a_group_seen_and_now_without_a_pod_is_reported_with_no_entry_naming_it(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _deployment(monkeypatch, _entries("", 2))
    monkeypatch.setattr(settings, "code_shard_forming_s", 0)
    _on(monkeypatch, DEFAULT_PODS[0])
    await shard_groups.refresh()
    assert shard_groups.gaps() == ()
    for pod in HEAVY_PODS:
        table.age(_row(pod, "heavy"), GRACE_S + 1)
    await shard_groups.refresh()
    assert shard_groups.gaps() == ("heavy",), "its rows are recent: the group was running"


@pytest.mark.asyncio
async def test_a_group_whose_pods_are_gone_past_the_sweep_delay_stops_being_reported(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _deployment(monkeypatch, _entries("", 2))
    monkeypatch.setattr(settings, "code_shard_forming_s", 0)
    _on(monkeypatch, DEFAULT_PODS[0])
    await shard_groups.refresh()
    for pod in HEAVY_PODS:
        table.age(_row(pod, "heavy"), GRACE_S + 1)
    await shard_groups.refresh()
    assert shard_groups.gaps() == ("heavy",)
    for pod in HEAVY_PODS:
        table.age(_row(pod, "heavy"), 3600.0 + GRACE_S + 1)
    await shard_groups.refresh()
    assert shard_groups.gaps() == () and not shard_groups.empty_group("heavy")


@pytest.mark.asyncio
async def test_a_failed_presence_read_keeps_the_last_reading(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _deployment(monkeypatch, _entries("vllm", 2))
    monkeypatch.setattr(settings, "code_shard_forming_s", 0)
    _on(monkeypatch, DEFAULT_PODS[0])
    await shard_groups.refresh()
    assert shard_groups.gaps() == ("vllm",)

    async def broken(prefix: str, within_s: float) -> dict[str, float]:
        raise leases.LeaseUnavailable("store unreachable")

    monkeypatch.setattr(leases, "rows_renewed_within", broken)
    await shard_groups.refresh()
    assert shard_groups.gaps() == ("vllm",)


def test_the_health_problem_counts_the_empty_groups_and_names_none() -> None:
    assert not [p for p in collect_problems(settings, HealthState()) if "shard" in p.code]
    assert not [
        p for p in collect_problems(settings, HealthState(code_shard_gaps=())) if "shard" in p.code
    ]
    problems = collect_problems(settings, HealthState(code_shard_gaps=("heavy", "default")))
    (one,) = [p for p in problems if p.code == "code_shard_group_empty"]
    assert one.severity == "error" and one.source == "workers"
    assert "2 code shard groups have no live workers pod" in one.message
    assert "heavy" not in one.message, "/v1/health answers anyone"
    (single,) = [
        p
        for p in collect_problems(settings, HealthState(code_shard_gaps=("heavy",)))
        if p.code == "code_shard_group_empty"
    ]
    assert "1 code shard group has no live workers pod" in single.message


def test_two_entries_of_one_remote_in_other_clones_are_one_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    same = {"org": "o", "repo": "o/a"}
    listed = [
        {**same, "namespace": "code-a", "git_dir": "/repos/a1.git", "shard_group": "heavy"},
        {**same, "namespace": "code-a-26-8", "git_dir": "/repos/a2.git", "git_branch": "26.8"},
        {"org": "p", "namespace": "code-p", "repo": "o/a", "git_dir": "/repos/a3.git"},
    ]
    got, errors = _operator_list(monkeypatch, listed, "")
    assert [c.namespace for c in got] == ["code-a", "code-p"], "another org's is its own"
    assert "shard group 'heavy'" in errors["shard_group:code-a-26-8"]


def _page(ns: str, group: str, second: int, repo: str = "o/a", **fields: Any) -> dict[str, Any]:
    from datetime import datetime

    return {
        "org": "o",
        "namespace": ns,
        "repo": repo,
        "row_kind": "page",
        "active": True,
        "shard_group": group,
        "created_at": datetime(2026, 12, 1, 12, 0, second),
        **fields,
    }


def _resolved(rows: list[dict[str, Any]]) -> dict[str, str]:
    entries, _ = repo_registry._snapshot(rows)
    return {c.namespace: c.shard_group for c in entries}


def test_a_repository_runs_in_the_group_of_its_oldest_row_whatever_the_others_store() -> None:
    """A trunk moved to heavy, a release added later under the old group (a delayed or a
    concurrent add), a second one under a third, an N-1 writer's row that names none, and
    another repository: every entry of the repository resolves to the trunk's group, in
    whichever order the rows are read."""
    rows = [
        _page("code-a", "heavy", 1),
        _page("code-a-26-8", "", 2),
        _page("code-a-26-7", "light", 3),
        {k: v for k, v in _page("code-a-26-6", "", 4).items() if k != "shard_group"},
        _page("code-b", "", 0, repo="o/b"),
        _page("code-b-r", "vllm", 5, repo="o/b"),
    ]
    want = {
        "code-a": "heavy",
        "code-a-26-8": "heavy",
        "code-a-26-7": "heavy",
        "code-a-26-6": "heavy",
        "code-b": "",
        "code-b-r": "",
    }
    assert _resolved(rows) == want
    assert _resolved(rows[::-1]) == want


def test_rows_of_one_instant_are_led_by_the_smaller_namespace_and_only_page_rows_lead() -> None:
    rows = [
        _page("code-a-b", "heavy", 1),
        _page("code-a-a", "light", 1),
        _page("code-a-access", "vllm", 0, row_kind="access"),
    ]
    got = _resolved(rows)
    assert got["code-a-b"] == got["code-a-a"] == "light"
    assert got["code-a-access"] == "vllm", "an access row places nothing and is placed by none"


def test_removing_the_lead_row_makes_the_next_oldest_the_lead() -> None:
    rows = [_page("code-a", "heavy", 1), _page("code-a-26-8", "light", 2)]
    assert set(_resolved(rows).values()) == {"heavy"}
    assert set(_resolved([dict(rows[0], active=False), rows[1]]).values()) == {"light"}


# ---------------------------------------------------------------------------
# code.repo.set_shard_group and the group on code.repo.add
# ---------------------------------------------------------------------------


class _Wired:
    """The handler's collaborators, each recorded."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        cfg: Any,
        *,
        admin: bool,
        siblings: Any = (),
        lead: str = "",
    ) -> None:
        import contextlib

        from server.code.app import repo_admin

        self.set: list[tuple[str, str]] = []
        self.moved: list[str] = []
        self.gone: set[str] = set()
        self.refreshed = 0
        # The repository resolves to the group its lead row (the oldest) stores.
        self.group = cfg.shard_group if cfg is not None else ""

        async def refresh(**_: Any) -> None:
            self.refreshed += 1

        async def set_group(c: Any, group: str) -> bool:
            if c.namespace in self.gone:
                return False
            self.set.append((group, c.namespace))
            self.moved.append(c.namespace)
            if c.namespace == (lead or cfg.namespace):
                self.group = group
            return True

        monkeypatch.setattr(repo_admin, "require_code_intel", lambda: None)
        monkeypatch.setattr(repo_admin, "_require_same_org", lambda org: None)
        monkeypatch.setattr(repo_admin, "_is_platform_admin", lambda auth: admin)
        monkeypatch.setattr(repo_admin, "current_auth", lambda: None)
        monkeypatch.setattr(repo_admin, "account_change", lambda *a: contextlib.nullcontext())
        monkeypatch.setattr(repo_admin.reg, "refresh_db_repos", refresh)
        monkeypatch.setattr(repo_admin.reg, "set_shard_group", set_group)
        monkeypatch.setattr(
            repos,
            "repo_for_namespace",
            lambda org, ns: (
                None if cfg is None else dataclasses.replace(cfg, shard_group=self.group)
            ),
        )
        monkeypatch.setattr(
            repos, "configured_repos", lambda: [cfg, *siblings] if cfg is not None else []
        )


@pytest.mark.asyncio
async def test_the_add_answers_with_the_group_it_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import repo_admin
    from server.code.app.index import bootstrap

    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("ann", None))
    monkeypatch.setattr(repo_admin, "_namespace_taken", AsyncMock(return_value=False))
    monkeypatch.setattr(
        "server.identity.app.registration.namespace_row", AsyncMock(return_value=None)
    )
    inserted = AsyncMock()
    monkeypatch.setattr(repo_admin.reg, "insert_entry", inserted)
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", AsyncMock())
    monkeypatch.setattr(repo_admin.reg, "refresh_db_repos", AsyncMock())
    monkeypatch.setattr(repo_admin, "registry_repos", lambda: [])
    monkeypatch.setattr(bootstrap, "set_stage", AsyncMock())
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", AsyncMock())
    out = await repo_admin._register(
        org="o",
        namespace="code-a",
        repo="o/a",
        git_remote="https://github.com/o/a",
        provider="github",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        remote_head="abc",
        columns={"shard_group": "heavy"},
    )
    assert inserted.await_args.kwargs["columns"] == {"shard_group": "heavy"}
    assert out.shard_group == "heavy"


@pytest.mark.asyncio
async def test_the_first_named_group_with_no_pod_is_warned_of_though_no_group_was_in_use(
    monkeypatch: pytest.MonkeyPatch, table: FakeLeaseRows
) -> None:
    _deployment(monkeypatch, _entries("", 2))
    _on(monkeypatch, DEFAULT_PODS[0])
    for pod in HEAVY_PODS:
        table.age(_row(pod, "heavy"), 3600.0 + GRACE_S + 1)
    await shard_groups.refresh()
    assert not shard_groups._IN_USE, "the snapshot holds default entries only"
    assert "heavy" in shard_groups.no_pod_warning("heavy")
    assert shard_groups.no_pod_warning("") == "", "the default group has pods"
    shard_groups.reset_for_tests()
    assert shard_groups.no_pod_warning("heavy") == "", "nothing read yet: nothing known"


def test_a_registry_branch_follows_the_group_of_the_operator_trunk_it_shares_a_mirror_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def registry(ns: str, repo: str, git_dir: str, **fields: Any) -> Any:
        return dataclasses.replace(
            repo_config(org="o", namespace=ns, repo=repo, git_dir=git_dir, **fields),
            source="registry",
            row_kind="page",
        )

    trunk = repo_config(
        org="o", namespace="code-a", repo="o/a", git_dir="/repos/o__a.git", shard_group="heavy"
    )
    release = registry("code-a-26-8", "o/a", "/repos/o__a.git", git_branch="26.8")
    same_remote = registry("code-a-x", "o/a", "/repos/other.git")
    other = registry("code-b", "o/b", "/repos/o__b.git")
    monkeypatch.setattr(repos, "registry_repos", lambda: [release, same_remote, other])
    monkeypatch.setattr(repos, "registry_unread", lambda: False)
    monkeypatch.setattr(repos, "page_namespaces", lambda: frozenset())
    merged = repos._with_registry([trunk])
    assert {c.namespace: c.shard_group for c in merged} == {
        "code-a": "heavy",
        "code-a-26-8": "heavy",
        "code-a-x": "heavy",
        "code-b": "",
    }
    assert len({shards.entry_group(c) for c in merged if c.repo == "o/a"}) == 1


def _registry_row(group: str = "") -> Any:
    return repo_registry.row_to_config(
        {"org": "o", "namespace": "code-a", "repo": "o/a", "row_kind": "page", "shard_group": group}
    )


@pytest.mark.asyncio
async def test_a_platform_admin_moves_a_registry_entry_and_is_told_when_no_pod_serves_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_repos import CodeRepoSetShardGroupInput
    from server.code.app import repo_admin

    wired = _Wired(monkeypatch, _registry_row("heavy"), admin=True)
    monkeypatch.setattr(shard_groups, "_LIVE", {"": 2})
    monkeypatch.setattr(shard_groups, "_IN_USE", True)
    out = await repo_admin.handle_code_repo_set_shard_group(
        CodeRepoSetShardGroupInput(org="o", namespace="code-a", shard_group="vllm")
    )
    assert wired.set == [("vllm", "code-a")]
    assert (out.shard_group, out.previous_shard_group) == ("vllm", "heavy")
    assert "vllm" in out.warning and wired.refreshed == 2
    out = await repo_admin.handle_code_repo_set_shard_group(
        CodeRepoSetShardGroupInput(org="o", namespace="code-a", shard_group="default")
    )
    assert out.shard_group == "" and out.warning == "", "the default group has pods"


@pytest.mark.asyncio
async def test_set_shard_group_moves_every_entry_of_the_repository_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_repos import CodeRepoSetShardGroupInput
    from server.code.app import repo_admin

    def row(ns: str, repo: str, branch: str) -> Any:
        return repo_registry.row_to_config(
            {"org": "o", "namespace": ns, "repo": repo, "git_branch": branch, "row_kind": "page"}
        )

    trunk, release = row("code-a", "o/a", "master"), row("code-a-26-8", "o/a", "26.8")
    other = row("code-b", "o/b", "master")
    wired = _Wired(monkeypatch, release, admin=True, siblings=[trunk, other], lead="code-a")
    out = await repo_admin.handle_code_repo_set_shard_group(
        CodeRepoSetShardGroupInput(org="o", namespace="code-a-26-8", shard_group="heavy")
    )
    assert sorted(wired.moved) == ["code-a", "code-a-26-8"], "another repository stays"
    assert out.namespaces == ["code-a", "code-a-26-8"] and out.shard_group == "heavy"


@pytest.mark.asyncio
async def test_a_move_that_did_not_write_the_lead_row_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The oldest row places the repository: with it gone or replaced the other rows are
    written, the repository does not resolve to the group asked, and the call says so."""
    from server.code.api.models_repos import CodeRepoSetShardGroupInput
    from server.code.app import repo_admin
    from server.core.errors import ValidationError

    def row(ns: str, branch: str) -> Any:
        return repo_registry.row_to_config(
            {"org": "o", "namespace": ns, "repo": "o/a", "git_branch": branch, "row_kind": "page"}
        )

    a, b = row("code-a", "a"), row("code-b", "b")
    wired = _Wired(monkeypatch, a, admin=True, siblings=[b])
    wired.gone = {"code-a"}
    with pytest.raises(ValidationError) as refused:
        await repo_admin.handle_code_repo_set_shard_group(
            CodeRepoSetShardGroupInput(org="o", namespace="code-a", shard_group="heavy")
        )
    assert refused.value.extra["code"] == "NOT_A_REPO"
    assert wired.moved == ["code-b"] and wired.group == ""


@pytest.mark.asyncio
async def test_set_shard_group_refuses_a_repository_with_an_operator_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_repos import CodeRepoSetShardGroupInput
    from server.code.app import repo_admin
    from server.core.errors import ValidationError

    page = repo_registry.row_to_config(
        {"org": "o", "namespace": "code-a", "repo": "o/a", "row_kind": "page"}
    )
    operator = repo_config(org="o", namespace="code-a-26-8", repo="o/a")
    wired = _Wired(monkeypatch, page, admin=True, siblings=[operator])
    with pytest.raises(ValidationError) as refused:
        await repo_admin.handle_code_repo_set_shard_group(
            CodeRepoSetShardGroupInput(org="o", namespace="code-a", shard_group="heavy")
        )
    assert refused.value.extra["code"] == "REPO_FROM_CONFIG" and wired.moved == []


def test_a_branch_added_to_another_group_than_its_repository_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import repo_admin
    from server.core.errors import ValidationError

    trunk = repo_config(org="o", namespace="code-a", repo="o/a", shard_group="heavy")
    monkeypatch.setattr(repos, "configured_repos", lambda: [trunk])
    repo_admin._require_one_group("o", "o/a", "", "heavy")
    repo_admin._require_one_group("o", "o/other", "", "")
    repo_admin._require_one_group("p", "o/a", "", "")  # another org's entry is its own
    for group in ("", "vllm"):
        with pytest.raises(ValidationError) as split:
            repo_admin._require_one_group("o", "o/a", "", group)
        assert split.value.extra["code"] == "SHARD_GROUP_SPLIT"
        assert "'heavy'" in split.value.message


@pytest.mark.asyncio
async def test_only_a_platform_admin_moves_an_entry_and_an_operator_entry_is_not_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_repos import CodeRepoSetShardGroupInput
    from server.code.app import repo_admin
    from server.core.errors import AuthInsufficientError, ValidationError

    call = CodeRepoSetShardGroupInput(org="o", namespace="code-a", shard_group="vllm")
    wired = _Wired(monkeypatch, _registry_row(), admin=False)
    monkeypatch.setattr(repo_admin.authz, "unwielded_note", lambda text, *a: text)
    monkeypatch.setattr(repo_admin.authz, "wielding_admits", lambda auth: True)
    with pytest.raises(AuthInsufficientError):
        await repo_admin.handle_code_repo_set_shard_group(call)
    wired = _Wired(monkeypatch, repo_config(org="o", namespace="code-a"), admin=True)
    with pytest.raises(ValidationError) as refused:
        await repo_admin.handle_code_repo_set_shard_group(call)
    assert refused.value.extra["code"] == "REPO_FROM_CONFIG" and wired.set == []
    _Wired(monkeypatch, None, admin=True)
    with pytest.raises(ValidationError) as missing:
        await repo_admin.handle_code_repo_set_shard_group(call)
    assert missing.value.extra["code"] == "NOT_A_REPO"


@pytest.mark.asyncio
async def test_code_repos_marks_each_entrys_group_and_whether_a_pod_serves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import server.auth.authz as authz
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.api.models_repos import CodeReposInput
    from server.code.app import repos as repos_mod
    from server.operations.base import Role

    org = "o"
    entries = [
        repo_config(
            org=org,
            namespace=f"code-{n}",
            repo=f"o/{n}",
            git_remote=f"github.com/o/{n}",
            git_branch="master",
            classification="standard",
            org_readable=True,
            shard_group=group,
        )
        for n, group in (("d", ""), ("h", "heavy"), ("v", "vllm"))
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(repos_mod, "require_code_intel", lambda: None)

    async def _refresh(**_: Any) -> None:
        return None

    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _refresh)

    async def _status(cfg: Any) -> Any:
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=0.0,
        )

    async def _warm(_entries: Any) -> Any:
        return _status, {}

    monkeypatch.setattr(repos_mod, "_warm_statuses", _warm)

    async def _bound() -> Any:
        return lambda *a, **k: []

    monkeypatch.setattr(repos_mod, "_bound_trackers", _bound)

    def _checks(_auth: Any, _state: Any) -> Any:
        async def no(_trunk: Any) -> bool:
            return False

        return no

    monkeypatch.setattr(repos_mod, "_enable_checks", _checks)

    async def _allow(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(authz, "check_authorized", _allow)

    async def _state(_auth: Any) -> Any:
        return repos_mod._DirectoryState({}, {}, {}, {}, None)

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)

    async def _held(_org: str) -> dict[str, list[str]]:
        return {}

    monkeypatch.setattr(repos_mod.groups, "holding_map", _held)
    monkeypatch.setattr(shard_groups, "_LIVE", {"": 2, "heavy": 1})
    monkeypatch.setattr(shard_groups, "_IN_USE", True)
    set_current_auth(
        AuthInfo(
            subject="sa:x",
            org=org,
            namespaces=("jdoe",),
            roles=(Role.VIEWER,),
            is_service_account=True,
        )
    )
    try:
        out = await repos_mod.handle_code_repos(CodeReposInput(org=org))
    finally:
        set_current_auth(None)
    rows = {r.namespace: (r.shard_group, r.shard_group_empty) for r in out.repos}
    assert rows == {
        "code-d": ("", False),
        "code-h": ("heavy", False),
        "code-v": ("vllm", True),
    }


def test_the_ops_take_a_group_name_only_inside_the_pattern() -> None:
    from pydantic import ValidationError

    from server.code.api.models_repos import CodeRepoAddInput, CodeRepoSetShardGroupInput

    assert CodeRepoAddInput(org="o", repo="o/a", shard_group="vllm").shard_group == "vllm"
    assert CodeRepoAddInput(org="o", repo="o/a").shard_group == ""
    for bad in ("Heavy", "a/b", "x" * 33):
        with pytest.raises(ValidationError):
            CodeRepoAddInput(org="o", repo="o/a", shard_group=bad)
        with pytest.raises(ValidationError):
            CodeRepoSetShardGroupInput(org="o", namespace="n", shard_group=bad)
