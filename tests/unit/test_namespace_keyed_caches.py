"""Process caches keyed by a namespace, a consumer or a caller's scope hold their entries
up to a cap and drop the least recently read one past it, so a process that serves many
namespaces neither grows without bound nor reads every live key again at once."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import grant_claims
from server.code.app.index import ingest_resolve
from server.core.ttl_cache import TtlCache
from server.memory.app import embedder_calibration, proposals, recall_credit
from server.memory.app.retrieval import key_axis, summaries
from server.settings import settings
from server.tracker.app import dupcheck, dupcheck_fit
from server.tracker.app import registry as tracker_registry
from server.tracker.store.source import qa_intel
from tests.unit.claims_fake import MemoryClaims


class _CH:
    """Answers every read with nothing, and records the namespace (or consumer) it read."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    def _note(self, params: dict[str, Any]) -> None:
        key = params.get("ns", params.get("consumer"))
        self.reads.append(key[0] if isinstance(key, list) else key)

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._note(params)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._note(params)
        return None


Read = Callable[[str, _CH], Awaitable[Any]]
SITES: dict[str, tuple[TtlCache[Any, Any], Read]] = {
    "proposal policy": (
        proposals._POLICY_CACHE,
        lambda ns, ch: proposals.policy_for("o", ns, ch=ch),
    ),
    "key reuse share": (
        key_axis._KEY_AXIS_AUTO,
        lambda ns, ch: key_axis.key_axis_auto("o", ns, ch=ch),
    ),
    "summary entities": (
        summaries._SUMMARY_ENTITY_CACHE,
        lambda ns, ch: summaries.summary_entities_present(ch, "o", [ns]),
    ),
    "consumer closer": (
        recall_credit._CLOSER_CACHE,
        lambda ns, ch: recall_credit.consumer_closed_loop("o", ns, ch=ch),
    ),
    "namespace calibration": (
        embedder_calibration._ns_calibrations,
        lambda ns, ch: embedder_calibration.get_namespace_calibration("o", ns),
    ),
}


@pytest.mark.parametrize("site", sorted(SITES))
async def test_past_its_cap_only_the_least_recently_read_key_reads_again(
    site: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, read = SITES[site]
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(cache, "_maxsize", 2)
    for ns in ("a", "b", "a", "c", "a", "c"):
        await read(ns, ch)
    assert ch.reads == ["a", "b", "c"]
    await read("b", ch)
    assert ch.reads == ["a", "b", "c", "b"]


async def test_past_its_cap_the_least_recently_read_fit_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    async def stored_fit(repo: Any, org: str, ns: str) -> dict[str, Any] | None:
        reads.append(ns)
        return {"weights": [1.0]}

    monkeypatch.setattr(dupcheck_fit, "stored_fit", stored_fit)
    monkeypatch.setattr(dupcheck_fit, "state_repo", lambda: None)
    monkeypatch.setattr(dupcheck._FIT_CACHE, "_maxsize", 2)
    for ns in ("a", "b", "a", "c", "a"):
        await dupcheck.cached_fit("o", ns)
    await dupcheck.cached_fit("o", "b")
    assert reads == ["a", "b", "c", "b"]


def _ask_as(monkeypatch: pytest.MonkeyPatch, subject: str) -> None:
    monkeypatch.setattr("server.auth.context.current_caller", lambda: (subject, "o"))


def test_recent_answers_are_found_in_their_own_scope_and_bounded_in_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = "has over JSON dynamic subcolumns got slower"
    _ask_as(monkeypatch, "alice")
    dupcheck.remember_answer("o", "code-a", draft, "alice's answer")
    _ask_as(monkeypatch, "bob")
    dupcheck.remember_answer("o", "code-a", draft, "bob's answer")
    assert dupcheck.recent_answer("o", "code-a", draft, "") == "bob's answer"
    for n in range(dupcheck._RECENT_MAX + 10):  # one scope's answers past the bound
        dupcheck.remember_answer("o", "code-a", f"draft{n} about slow merges", n)
    assert dupcheck._RECENT.weight == dupcheck._RECENT_MAX
    _ask_as(monkeypatch, "alice")
    assert dupcheck.recent_answer("o", "code-a", draft, "") is None  # the least recent scope
    _ask_as(monkeypatch, "bob")
    assert dupcheck.recent_answer("o", "code-a", "draft265 about slow merges", "") == 265
    assert dupcheck.recent_answer("o", "code-a", "draft0 about slow merges", "") is None
    assert dupcheck.recent_answer("o", "code-a", draft, "") is None  # the scope's oldest


async def test_live_path_sets_are_bounded_by_the_paths_they_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    class _Repo:
        async def live_path_set(self, org: str, ns: str) -> set[str]:
            reads.append(ns)
            return {f"{ns}/{i}.py" for i in range(4)}

    monkeypatch.setattr(ingest_resolve._LIVE_PATHS_CACHE, "maxweight", 10)
    for ns in ("a", "b", "a", "c"):  # the file joins its set: a set's weight is what it read
        await ingest_resolve._live_paths(_Repo(), "o", ns, SimpleNamespace(path=f"{ns}/new.py"))  # type: ignore[arg-type]
    assert reads == ["a", "b", "c"]
    assert ("o", "b") not in ingest_resolve._LIVE_PATHS_CACHE
    assert ingest_resolve._LIVE_PATHS_CACHE.weight == 8


async def test_the_ledger_reads_a_key_share_long_past_its_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"t": 1000.0}

    class _Share:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            return [{"reused_share": 0.5}]

    s = SimpleNamespace(
        memory_search_key_axis="auto",
        memory_search_key_axis_auto_reuse_share=0.08,
        memory_search_key_axis_auto_ttl_seconds=600,
    )
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    assert await key_axis.key_axis_auto("o", "ns", ch=_Share(), settings_obj=s) is True
    clock["t"] += 86_400
    assert key_axis.key_axis_auto_cached("o", "ns", s) == (True, 0.5)


async def test_a_found_calibration_and_a_miss_keep_their_own_ttls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"t": 1000.0}
    reads: list[str] = []
    found = embedder_calibration.derive_thresholds(
        [0.7, 0.8, 0.9], [0.4, 0.5, 0.6], [0.1, 0.2], embedder_model="m"
    )

    class _Rows:
        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            reads.append(params["ns"])
            if params["ns"] != "found":
                return None
            return {**asdict(found), "embedder_model": embedder_calibration.shared_key("m")}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Rows())
    monkeypatch.setattr(embedder_calibration, "_served_model", lambda: "m")
    monkeypatch.setattr(time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(settings, "memory_calibration_namespace_ttl_s", 600.0)
    monkeypatch.setattr(settings, "memory_calibration_namespace_miss_ttl_s", 60.0)

    async def read_both() -> None:
        for ns in ("found", "missing"):
            await embedder_calibration.get_namespace_calibration("o", ns)

    await read_both()
    clock["t"] += 61
    await read_both()
    assert reads == ["found", "missing", "missing"]
    clock["t"] += 540  # 601 s after the first read
    await read_both()
    assert reads == ["found", "missing", "missing", "found", "missing"]


async def test_an_evicted_tracker_namespace_is_registered_again_from_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the cap a configured namespace leaves the registered set: the boot retry sees
    it pending, and registers it again with one directory read and no write."""
    reads: list[str] = []
    inserts: list[str] = []

    class _Directory:
        row: dict[str, Any] | None = None

        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            reads.append(params["ns"])
            return self.row

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            inserts.extend(row["namespace"] for row in rows)

    monkeypatch.setattr(grant_claims, "take", MemoryClaims().take)
    monkeypatch.setattr(qa_intel, "configured", lambda: True)
    monkeypatch.setattr(
        "server.tracker.domain.namespaces.configured_namespaces",
        lambda: {"qa-p": SimpleNamespace(org="o", restricted=False)},
    )
    monkeypatch.setattr(tracker_registry._DONE, "_maxsize", 2)
    directory = _Directory()
    assert await tracker_registry.ensure_configured_tracker_namespaces(ch=directory) == ["qa-p"]
    for ns in ("qa-x", "qa-y"):
        await tracker_registry.ensure_tracker_registered("o", ns, ch=directory)
    assert inserts == ["qa-p", "qa-x", "qa-y"]
    assert tracker_registry.configured_pending()
    directory.row = {"org": "o", "namespace": "qa-p", "classification": "standard"}
    reads.clear()
    assert await tracker_registry.ensure_configured_tracker_namespaces(ch=directory) == []
    assert reads == ["qa-p"]
    assert inserts == ["qa-p", "qa-x", "qa-y"]
    assert not tracker_registry.configured_pending()
