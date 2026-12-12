"""The memory, code and observability process caches drop their least recently read
entry past the bound instead of emptying themselves, and a cache whose entry lives a
TTL from its read's start keeps it no longer than that."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.code.app import index_status
from server.code.app.index import bootstrap, gitrepo
from server.code.store import index as cr
from server.core import ttl_cache
from server.memory.app import coverage_sweep_gate, extraction_queue, pending_disclosure
from server.memory.app import namespace_retrieval_defaults as retrieval_defaults
from server.observability import capture_consent
from server.settings import Settings, settings
from tests.unit.clock_fake import ManualClock


class _Cfg:
    def __init__(self, git_dir: str) -> None:
        self.org, self.namespace, self.label = "o", "code-r", "o/code-r"
        self.git_dir, self.git_remote = git_dir, "https://github.com/o/r.git"
        self.git_branch, self.github_token, self.classification = "main", "", "standard"
        self.git_proxy_identity = ""
        self.source = "config"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """One manual clock for the caches and the modules that stamp a read's start."""
    c = ManualClock(t=10_000.0)
    for mod in (ttl_cache, bootstrap, pending_disclosure, coverage_sweep_gate, capture_consent):
        monkeypatch.setattr(mod, "time", c)
    return c


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_foreign_commit_the_cap_drops_costs_at_most_one_fetch_a_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, clock: ManualClock
) -> None:
    fetched: list[str] = []

    async def run(git_dir: str, *args: str, **_kw: Any) -> str:
        raise gitrepo.GitError("missing")

    async def fetch(cfg: Any) -> str:
        fetched.append(cfg.git_dir)
        return ""  # the fetch succeeds and brings none of the commits

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(bootstrap, "fetch_mirror", fetch)
    monkeypatch.setattr(bootstrap, "_MIRROR_JOBS", {})
    monkeypatch.setattr(bootstrap._FOREIGN, "maxsize", 2)
    cfg = _Cfg(str(tmp_path))
    retry = settings.code_bootstrap_mirror_retry_s
    high = (clock.t + retry * 2**5, 6)  # the sixth step: 1,920 s at the default retry
    bootstrap._FOREIGN.put((cfg.git_dir, "c1"), (clock.t + retry, 1))
    bootstrap._FOREIGN.put((cfg.git_dir, "c2"), high)
    bootstrap._FOREIGN.put((cfg.git_dir, "c3"), high)
    assert (cfg.git_dir, "c1") not in bootstrap._FOREIGN
    # (a) the most recently backed-off commit, inside its backoff, starts no fetch
    assert await bootstrap.holds(cfg, "c3") is False and fetched == []
    # (b) the dropped commit starts its wait over: one fetch, then the first step's wait
    assert await bootstrap.holds(cfg, "c1") is False
    await _settle()
    assert fetched == [cfg.git_dir]
    assert bootstrap._FOREIGN.get((cfg.git_dir, "c3")) == high  # c2, read least, went
    assert await bootstrap.holds(cfg, "c1") is False
    assert bootstrap._FOREIGN.get((cfg.git_dir, "c1")) == (clock.t + retry, 1)
    # inside the fetch's refresh window, reading all three starts no other fetch
    for want in ("c1", "c2", "c3") * 2:
        assert await bootstrap.holds(cfg, want) is False
    await _settle()
    assert fetched == [cfg.git_dir]
    # (c) a retry later, reading all three again starts at most one more fetch
    clock.advance(retry)
    for want in ("c1", "c2", "c3") * 2:
        assert await bootstrap.holds(cfg, want) is False
        await _settle()
    assert fetched == [cfg.git_dir] * 2


@pytest.mark.asyncio
async def test_a_mirror_head_read_again_stays_and_the_least_recent_is_checked_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, clock: ManualClock
) -> None:
    checked: list[str] = []

    async def run(git_dir: str, *args: str, **_kw: Any) -> str:
        checked.append(args[-1].split("^")[0])
        return ""

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(bootstrap._HAVE, "maxsize", 2)
    cfg = _Cfg(str(tmp_path))
    for want in ("a", "b", "a", "c", "a", "b"):
        assert await bootstrap.holds(cfg, want) is True
    # `a` was read again before `c` came, so `b` went and is checked again
    assert checked == ["a", "b", "c", "b"]


@pytest.mark.asyncio
async def test_a_lag_pair_read_again_stays_and_the_least_recent_is_counted_again(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    counted: list[str] = []

    class _Git:
        @staticmethod
        async def commit_count_between(git_dir: str, since: str, until: str) -> int:
            counted.append(since)
            return 3

    monkeypatch.setattr(index_status._lag_cache, "maxsize", 2)
    for since in ("a", "b", "a", "c", "a", "b"):
        assert await index_status.lag_between(_Git(), "/m", since, "head") == 3
    assert counted == ["a", "b", "c", "b"]


@pytest.mark.asyncio
async def test_a_kept_summary_failure_leaves_the_other_summarys_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    async def stats(self: Any, org: str, ns: str) -> tuple[int, datetime | None]:
        reads.append("stats")
        raise TimeoutError("count timed out")

    async def risk(self: Any, org: str, ns: str) -> tuple[int, datetime | None]:
        reads.append("risk")
        return 7, None

    monkeypatch.setattr(cr.CodeRepo, "symbol_stats_summary", stats)
    monkeypatch.setattr(cr.CodeRepo, "unit_risk_summary", risk)
    assert await index_status.unit_risk_summary_cached("o", "n") == (7, "")
    assert await index_status.symbol_stats_summary_cached("o", "n") == (0, "")
    assert index_status._SYMBOL_STATS_CACHE is not index_status._UNIT_RISK_CACHE
    for _ in range(2):
        assert await index_status.unit_risk_summary_cached("o", "n") == (7, "")
        assert await index_status.symbol_stats_summary_cached("o", "n") == (0, "")
    assert reads == ["risk", "stats"]


@pytest.mark.asyncio
async def test_a_pending_count_is_kept_its_ttl_from_its_reads_start(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    counts: list[float] = []
    took = [2.0]

    async def pending_count(**_kw: Any) -> int:
        counts.append(clock.t)
        clock.advance(took[0])
        return 4

    monkeypatch.setattr(extraction_queue, "pending_count", pending_count)
    monkeypatch.setattr(settings, "memory_pending_disclosure_ttl_s", 5.0)

    async def read() -> int:
        return await pending_disclosure.pending_extraction(
            org="o", namespace="n", agent=None, user_id=None
        )

    started = clock.t
    assert await read() == 4
    clock.t = started + 4.9
    assert await read() == 4 and len(counts) == 1
    clock.t = started + 5.0
    assert await read() == 4 and len(counts) == 2
    # a read slower than the TTL is not kept
    pending_disclosure.reset_cache()
    took[0] = 6.0
    assert await read() == 4
    assert await read() == 4 and len(counts) == 4


_OVERRIDE_CACHES = [
    (coverage_sweep_gate, coverage_sweep_gate.resolve),
    (capture_consent, capture_consent.resolve),
]


@pytest.mark.parametrize(("mod", "resolve"), _OVERRIDE_CACHES)
@pytest.mark.asyncio
async def test_a_namespace_override_read_again_stays_past_the_bound(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, mod: Any, resolve: Any
) -> None:
    loaded: list[str] = []

    async def load(org: str, namespace: str) -> bool | None:
        loaded.append(namespace)
        return None

    monkeypatch.setattr(mod, "_load", load)
    monkeypatch.setattr(mod._cache, "maxsize", 2)
    for ns in ("a", "b", "a", "c", "a", "b"):
        await resolve("o", ns)
    assert loaded == ["a", "b", "c", "b"]


@pytest.mark.parametrize(("mod", "resolve"), _OVERRIDE_CACHES)
@pytest.mark.asyncio
async def test_a_namespace_override_is_kept_its_ttl_from_its_reads_start(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, mod: Any, resolve: Any
) -> None:
    loaded: list[float] = []

    async def load(org: str, namespace: str) -> bool | None:
        loaded.append(clock.t)
        clock.advance(2.0)
        return None

    monkeypatch.setattr(mod, "_load", load)
    ttl = mod._cache.ttl_s
    started = clock.t
    await resolve("o", "n")
    clock.t = started + ttl - 0.1
    await resolve("o", "n")
    assert len(loaded) == 1
    clock.t = started + ttl
    await resolve("o", "n")
    assert len(loaded) == 2


@pytest.mark.asyncio
async def test_retrieval_defaults_read_again_stay_past_the_bound(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    read: list[str] = []

    class _Ch:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            read.append(params["ns"])
            return {"retrieval_defaults": ""}

    monkeypatch.setattr(retrieval_defaults._cache, "maxsize", 2)
    for ns in ("a", "b", "a", "c", "a", "b"):
        assert await retrieval_defaults.resolve("o", ns, ch=_Ch()) == {}
    assert read == ["a", "b", "c", "b"]


@pytest.mark.parametrize("field", ["code_corpus_stats_max_terms", "pg_admission_recent_vectors"])
def test_a_cache_size_setting_of_zero_stops_startup(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        Settings(**{field: 0})
