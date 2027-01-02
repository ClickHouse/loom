"""Test builders for code-plane configuration."""

from __future__ import annotations

import gc
import sys
import time
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from server.code.domain.index.repos import RepoConfig
from server.core.errors import BackendTimeoutError

# A script `node` runs, which no parser reads: no extension, a shebang naming no indexed
# language, and bash does not parse it (`lang_detect.shell_by_content`).
NODE_SCRIPT = b"#!/usr/bin/env node\nimport('../lib/shim.mjs').then((s) => s.main('grep'));\n"


def set_parse_memory_guard(limit: int) -> None:
    """Cap a parser test child before it reads a large input."""
    import resource

    if sys.platform == "darwin":
        # Python's initial mappings already exceed the entire test allowance.
        from server.code.domain.extract.parse_child import _address_space

        limit += _address_space()
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def git_config(env: dict[str, str]) -> dict[str, str]:
    """The `-c key=value` pairs an environment hands git (`GIT_CONFIG_KEY_i`)."""
    n = int(env.get("GIT_CONFIG_COUNT", "0"))
    return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(n)}


def entries_from_state(repo: Any) -> Any:
    """Answer an `AsyncMock` repo's `get_state_entry` with what its `get_state` answers
    when it is called, so a pass that reads its watermark's row (`read_watermark`) reads
    the fake's state; returns `repo`."""

    async def entry(org: str, ns: str, key: str) -> dict[str, Any] | None:
        value = await repo.get_state(org, ns, key)
        return {"value": value} if value else None

    repo.get_state_entry.side_effect = entry
    return repo


def store_behind_replica(rows: Collection[str], edges_only: Collection[str] = ()) -> Any:
    """A `CodeRepo` whose reads of the paths with compiler rows (`scip_covered_paths`,
    `scip_rowed_paths`, `live_scip_paths`, `live_scip_rowed_paths`) run as the store makes
    them, on a ClickHouse replica behind the writes of the tier's rows for `rows`, of them
    edges alone for `edges_only`: a statement with sequential consistency reads them as
    `rows` holds them then, and any other reads none. A pass that decided from such a
    read which files to mark or retire would leave a live row unmarked under its move."""
    # the class itself: a pass's test patches the package's name with its fake repository
    from server.code.store.index.repo import CodeRepo
    from server.core.ch import sequential_reads_active

    class _Behind:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
            if not sequential_reads_active():
                return []
            held = set(rows) - set(edges_only) if "loom.code_symbols" in sql else set(rows)
            if "paths" in params:
                held &= set(params["paths"])
            return [{"path": p} for p in sorted(held)]

    return CodeRepo(_Behind())  # type: ignore[arg-type]


def rows_behind_replica(repo: Any, rows: Collection[str], edges_only: Collection[str] = ()) -> None:
    """Answer an `AsyncMock` repo's reads of the paths with compiler rows as
    `store_behind_replica` answers them: a read without sequential consistency gets none."""
    store = store_behind_replica(rows, edges_only)
    repo.scip_covered_paths.side_effect = store.scip_covered_paths
    repo.scip_rowed_paths.side_effect = store.scip_rowed_paths
    repo.live_scip_paths.side_effect = store.live_scip_paths
    repo.live_scip_rowed_paths.side_effect = store.live_scip_rowed_paths


def free_leases(monkeypatch: Any) -> None:
    """Every `leases.cluster_lease` held at once, with no lease store: for a command that
    takes the entry's refresh lease, such as `loom code backfill`, on stubbed stores."""
    from server.core import leases

    @asynccontextmanager
    async def held(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr(leases, "cluster_lease", held)


# The default deadline of each statement class (`ch_timeout_{class}_s`).
_CLASS_DEADLINE_S = {"read": 30.0, "write": 60.0, "ddl": 300.0}


def deadline_error(cls: str) -> BackendTimeoutError:
    """The error the ClickHouse client raises when a `cls` statement (read, write or ddl)
    runs past its class deadline at the default bound (`CHClient._bounded`)."""
    limit = _CLASS_DEADLINE_S[cls]
    return BackendTimeoutError(
        f"ClickHouse {cls} statement exceeded {limit:g} s", statement_class=cls, timeout_s=limit
    )


def repo_config(**overrides: Any) -> RepoConfig:
    """A `RepoConfig` the way the scalar settings build one: the bare clone and the
    checkout come from `code_git_dir` / `code_scip_checkout_dir` as they stand when it
    is built, every other field from the keyword arguments or the dataclass default."""
    from server.settings import settings

    fields: dict[str, Any] = {
        "org": "o",
        "namespace": "code-x",
        "repo": "Org/Repo",
        "git_dir": settings.code_git_dir,
        "git_remote": "",
        "git_branch": "",
        "path_prefixes": (),
        "github_token": "",
        "scip_checkout_dir": settings.code_scip_checkout_dir,
    }
    fields.update(overrides)
    return RepoConfig(**fields)


def configure_repositories(monkeypatch: Any, *entries: RepoConfig) -> None:
    """`entries` as the configured repositories, with no tracker, no directory row and no
    row that restricts or closes a namespace: a restricted entry is then one the listings
    keep from every caller."""
    from unittest.mock import AsyncMock

    from server.code.domain.index import repos
    from server.identity.app import namespace_classification, registration
    from server.tracker.domain import namespaces as trackers

    monkeypatch.setattr(repos, "_configured_entries", lambda: list(entries))
    monkeypatch.setattr(trackers, "configured_namespaces", list)
    restricted = AsyncMock(return_value=frozenset())
    monkeypatch.setattr(namespace_classification, "restricted_set", restricted)
    closed: dict[str, frozenset[str]] = {e.org: frozenset() for e in entries}
    monkeypatch.setattr(namespace_classification, "_closed", closed)
    monkeypatch.setattr(registration, "namespace_row", AsyncMock(return_value=None))


class RepairState:
    """An index with no pending repairs unless a test queues them."""

    pending_repairs = 0

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        assert set(keys) == {
            "dependents_owed",
            "dependents_pending",
            "dependents_scans",
            "dependents_rederive",
        }
        return {"dependents_pending": str(self.pending_repairs)} if self.pending_repairs else {}


class UnindexedFiles:
    """The reads a pull request's overlay makes of its changed files' index rows, for a fake
    repository whose index holds none of those files."""

    async def live_edges_for_paths(
        self, org: str, ns: str, paths: list[str], tier: str
    ) -> dict[str, list[dict[str, Any]]]:
        return {p: [] for p in paths}

    async def live_symbols_for_paths(
        self, org: str, ns: str, paths: list[str], tier: str
    ) -> dict[str, list[dict[str, Any]]]:
        return {p: [] for p in paths}

    async def live_call_misses_for_names(
        self, org: str, ns: str, names: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        return []

    async def ids_defined_outside(
        self, org: str, ns: str, keys: list[tuple[str, str]], excluded: Collection[str]
    ) -> set[str]:
        return set()


def _linear_failure_context() -> dict[str, Any]:
    """Cumulative worker state after failure, separate from individual sample costs."""
    return {
        "process_cpu_ns_at_failure": time.process_time_ns(),
        "monotonic_ns_at_failure": time.monotonic_ns(),
        "allocated_blocks_at_failure": sys.getallocatedblocks(),
        "gc_enabled_at_failure": gc.isenabled(),
        "gc_threshold_at_failure": gc.get_threshold(),
        "gc_count_at_failure": gc.get_count(),
        "gc_stats_at_failure": gc.get_stats(),
        "trace_active_at_failure": sys.gettrace() is not None,
        "profile_active_at_failure": sys.getprofile() is not None,
    }


def linear_sample_context() -> dict[str, Any]:
    """State outside a cost call. Clock deltas include the observer's own work and, when the
    call runs in `untraced`, its collection before the call and restore after it."""
    try:
        return {
            "process_cpu_ns": time.process_time_ns(),
            "monotonic_ns": time.monotonic_ns(),
            "thread_cpu_ns": time.thread_time_ns(),
            "allocated_blocks": sys.getallocatedblocks(),
            "gc_enabled": gc.isenabled(),
            "gc_count": gc.get_count(),
            "trace_active": sys.gettrace() is not None,
            "profile_active": sys.getprofile() is not None,
        }
    except Exception as error:  # noqa: BLE001 — observation must not change the cost judge
        return {"context_error": type(error).__name__}


def middle(
    pairs: list[tuple[float, float]], over: Callable[[float, float], bool]
) -> tuple[float, float]:
    """The (small, big) pair of times a linear-cost judge reads: the middle one, once the
    pairs are ordered with those not over first (`over` is the judge's own test of one
    pair) and each group by growth. So a step is over when most of its pairs are: two of
    three.

    Each pair is a size and 4 times it, timed back to back. One run far from its
    neighbours, fast or slow, changes one pair, and the other two outvote it. A minimum
    taken at each size apart keeps one fast small-size run, which no later run can undo,
    and a linear cost then reads as over 8 times; the pair that grew least keeps one slow
    small-size run, and a quadratic cost then reads as under 8 times."""
    ranked = sorted(pairs, key=lambda p: (over(*p), p[1] / max(p[0], 1e-9)))
    return ranked[(len(ranked) - 1) // 2]


def assert_linear(
    cost: Callable[[Any], float],
    small: Any,
    big: Any,
    *,
    ratio: float = 8.0,
    floor: float = 0.0,
) -> None:
    """`cost(big)` is under `ratio` times `cost(small)` (8 suits 4 times the size: a
    quadratic one takes 16) or under `floor` seconds. The two are timed back to back; a
    pair over `ratio` is timed twice more, and the cost fails when two of the three pairs
    do (`middle`). No absolute bound: a linear cost at `big` takes several times as long
    on a slow runner as on a fast one. Each call runs `untraced`, so a full collection
    over earlier tests' heap or coverage's tracer is not counted as the code's cost; the
    code a judged call runs is therefore not recorded by coverage, so cover its branches
    with ordinary small-input tests."""
    samples: list[dict[str, Any]] = []
    original = cost

    def observed(size: Any) -> float:
        before = linear_sample_context()
        with untraced():
            value = original(size)
        samples.append({"cost_s": value, "before": before, "after": linear_sample_context()})
        return value

    def over(a: float, b: float) -> bool:
        return b >= ratio * a and b >= floor

    cost = observed
    pairs = [(cost(small), cost(big))]
    if pairs[0][1] > ratio * pairs[0][0]:
        pairs += [(cost(small), cost(big)) for _ in range(2)]
    a, b = middle(pairs, over)
    try:
        assert not over(a, b), (a, b)
    except AssertionError as error:
        try:
            # JSON encoding and cumulative context follow the failed judge.
            import json

            context = {**_linear_failure_context(), "samples": samples}
            note = "linear_cost_context=" + json.dumps(context, sort_keys=True)
        except Exception as context_error:  # Preserve the failed judge.
            error.add_note("linear_cost_context_error=" + type(context_error).__name__)
            raise error from context_error
        error.add_note(note)
        raise


@contextmanager
def untraced() -> Iterator[None]:
    """This thread's tracer and the garbage collector off, so a coverage run times the
    code, not the tracer (about three times its cost), nor a full collection walking
    every earlier test's heap. Only this thread's tracer: other threads stay measured.
    The collector's total cost grows linearly with what the code allocates, so leaving
    it out hides no super-linear cost. Both come back as they were."""
    previous = sys.gettrace()
    collecting = gc.isenabled()
    sys.settrace(None)
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        if collecting:
            gc.enable()
        sys.settrace(previous)


def grows_linearly(run: Callable[[int], object], small: int, big: int) -> None:
    """`run(big)` costs under 8 times `run(small)` at 4 times the size, or under 50 ms,
    as `assert_linear` checks."""

    def cost(n: int) -> float:
        t0 = time.perf_counter()
        run(n)
        return time.perf_counter() - t0

    assert_linear(cost, small, big, floor=0.05)


def ample_disk_space(monkeypatch: Any) -> None:
    """Report far more free space than the code-index disk reserve to every
    `shutil.disk_usage` call, so a full index reaches its harness on any host."""
    import shutil
    from types import SimpleNamespace

    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=2**60))
