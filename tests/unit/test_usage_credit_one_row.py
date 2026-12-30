"""A usage credit is one event per (namespace, memory_key),
and an evaluation read (reinforce=False) credits nothing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from server.identity.domain.read_scope import ReadFilters
from server.memory.store import pg_memory
from server.memory.store import usage as mru
from server.settings import settings


class _CH:
    def __init__(self) -> None:
        self.sql = ""
        self.params: dict[str, Any] = {}

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.sql = sql
        self.params = dict(params or {})
        # One grouped row per key, as the GROUP BY returns.
        return [
            {"memory_id": "m1", "namespace": "n", "memory_key": "user_task_update"},
            {"memory_id": "m2", "namespace": "n", "memory_key": "user_pr_state"},
        ]


def test_record_usage_for_keys_groups_by_key(monkeypatch) -> None:
    events: list[tuple[str, str]] = []

    async def _rec(**kw: Any) -> None:
        events.append((kw["memory_id"], kw["event_type"]))

    monkeypatch.setattr(mru, "record_usage_event", _rec)
    ch = _CH()
    n = asyncio.run(
        mru.record_usage_for_keys(
            "o", {"n": ["user_task_update", "user_pr_state"]}, event_type="recall", agent="a", ch=ch
        )
    )
    assert n == 2 and events == [("m1", "recall"), ("m2", "recall")]
    assert (
        "GROUP BY namespace, memory_key" in ch.sql
        and "argMax(toString(memory_id), updated_at)" in ch.sql
    )


def test_a_labelled_pick_reads_only_the_names_it_was_asked() -> None:
    """Fails when the pick under a reader's label condition reads a name it was not asked
    for: a target's readable shadow for keys asked under the target alone, a target for
    keys asked in its shadow alone, or either across namespaces when the names asked mix
    a target of one with the shadow of another. Its scan would read rows the caller then
    drops."""
    from server.core.label_scope import LabelScope

    label = LabelScope(targets=("a", "n"), shadows={"a~derived": (7,), "n~derived": (7,)})

    def names_read(ns_keys: dict[str, list[str]]) -> set[str]:
        ch = _CH()
        asyncio.run(mru.newest_key_ids("o", ns_keys, label=label, ch=ch))  # type: ignore[arg-type]
        bound = [v for k, v in ch.params.items() if k not in ("org", "keys")]
        values = [x for v in bound for x in (v if isinstance(v, list) else [v])]
        return {x for x in values if isinstance(x, str)}

    assert names_read({"n": ["k"]}) == {"n"}
    assert names_read({"n~derived": ["k"]}) == {"n~derived"}
    assert names_read({"n": ["k"], "n~derived": ["j"]}) == {"n", "n~derived"}
    assert names_read({"a": ["k"], "n~derived": ["j"]}) == {"a", "n~derived"}


def test_under_postgres_the_newest_row_of_a_key_is_read_from_the_heads(monkeypatch) -> None:
    """The authority's live-head index answers which row carries the credit; ClickHouse,
    whose `loom.memory` sorts by key last, would scan the namespace for it."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    asked: list[tuple[str, set[tuple[str, str]], ReadFilters, Any]] = []

    async def _newest(
        org: str, pairs: Any, *, scope: ReadFilters, label: Any
    ) -> list[dict[str, Any]]:
        asked.append((org, set(pairs), scope, label))
        return [{"memory_id": "m1", "namespace": "n", "memory_key": "k"}]

    monkeypatch.setattr(pg_memory, "newest_live_ids", _newest)
    ch = _CH()
    own = ReadFilters(scope="own_user", user_id="u", session_id=None)
    ns_keys = {"n": ["k", "k", ""], "m": ["j"], "": ["x"]}
    rows = asyncio.run(mru.newest_key_ids("o", ns_keys, scope=own, ch=ch))
    assert rows == [{"memory_id": "m1", "namespace": "n", "memory_key": "k"}]
    assert asked == [("o", {("n", "k"), ("m", "j")}, own, None)]
    assert ch.sql == ""  # no ClickHouse statement


def test_ask_input_carries_reinforce_and_weight() -> None:
    from server.memory.api.models_ask import MemoryAskInput

    f = MemoryAskInput.model_fields
    assert f["reinforce"].default is True and f["reinforcement_weight"].default is None


def test_evaluation_read_credits_nothing(monkeypatch) -> None:
    from server.memory.app.ask import handler as ha

    called: list[str] = []

    async def _boom(*a: Any, **k: Any) -> int:
        called.append("credit")
        return 1

    monkeypatch.setattr(mru, "record_usage_for_keys", _boom)
    inp = SimpleNamespace(reinforce=False, org="o", namespace="n", agent="a")
    res = SimpleNamespace(
        abstain=False,
        source="synthesized",
        answer="x [m1]",
        results=[SimpleNamespace(memory_key="m1")],
    )
    ha._schedule_cited_used(inp, res)  # returns before scheduling anything
    ha._record_contradiction(inp, res)
    assert called == []
