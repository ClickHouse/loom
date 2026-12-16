"""The writes that change a hypothesis's evidence, heard once each: a version over a head
(`lifecycle.insert_versions_over_heads`) calls the registered hook for an experiment row
that starts or stops counting as evidence and for a hypothesis row made live over no live
head or reinstated by a rollback; `memory.set` and bulk set (`kind_status.after_set`) add a
hypothesis row over a row of another type and leave it to a caller that sets its status
itself. A status write, a set-aside or a retype that changes no evidence calls nothing, a
failing hook leaves the write, an experiment's delete is priced with its recompute, and
the erasure step recomputes the erased user's experiments, namespace by namespace."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.paths import REPO_ROOT
from server.memory import store as memory_repo
from server.memory.app import kind_status
from server.memory.store import lifecycle, refusals
from tests.unit.memory_rows import memory_head

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC).replace(tzinfo=None)
EXP, HYP = "exp:latency-run", "hyp:ledger-latency"


class _Heard:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, list[str], list[str]]] = []
        self.fails = False


@pytest.fixture
def heard(monkeypatch: pytest.MonkeyPatch) -> _Heard:
    """The hook, recording; every version insert lands at once."""
    w = _Heard()

    async def hook(
        org: str, namespace: str, keys: list[str], *, hypotheses: list[str], actor: str
    ) -> int:
        w.calls.append((namespace, actor, list(keys), list(hypotheses)))
        if w.fails:
            raise RuntimeError("ClickHouse is down")
        return 0

    async def inserted(rows: list[dict[str, Any]], read: Any, **_k: Any) -> int:
        return len(rows)

    monkeypatch.setattr(lifecycle, "_experiment_hook", hook)
    monkeypatch.setattr(lifecycle, "_insert_clickhouse_copies", inserted)
    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: False)
    return w


def _head(memory_type: str, key: str = EXP, *, namespace: str = "n", **cols: Any) -> Any:
    return memory_head(
        org="o",
        namespace=namespace,
        memory_key=key,
        memory_type=memory_type,
        actor="agent:a",
        **cols,
    )


def _over(head: Any, **overrides: Any) -> dict[str, Any]:
    """A version of `head` with `overrides`."""
    return memory_repo.build_memory_version_row(head, version=head.version + 1, **overrides)


def _insert(rows: list[dict[str, Any]], read: list[Any], **kw: Any) -> int:
    return asyncio.run(lifecycle.insert_versions_over_heads(rows, read, **kw))


def _set(rows: list[dict[str, Any]], heads: list[Any]) -> None:
    asyncio.run(kind_status.after_set(rows, heads))


def test_a_tombstone_of_an_experiment_calls_the_hook_once(heard: _Heard) -> None:
    live = _head("experiment", tags=["kind-status:done"])
    assert _insert([_over(live, tombstoned_at=NOW)], [live]) == 1
    assert heard.calls == [("n", "agent:a", [EXP], [])]


@pytest.mark.parametrize("status", ["superseded", "duplicate"])
def test_a_supersede_or_duplicate_of_an_experiment_calls_the_hook(
    heard: _Heard, status: str
) -> None:
    live = _head("experiment")
    _insert([_over(live, status=status)], [live])
    assert heard.calls == [("n", "agent:a", [EXP], [])]


def test_a_restore_of_an_experiment_calls_the_hook(heard: _Heard) -> None:
    deleted = _head("experiment", tombstoned_at=NOW)
    _insert([_over(deleted, tombstoned_at=None)], [deleted])
    assert heard.calls == [("n", "agent:a", [EXP], [])]


def test_a_status_write_on_a_hypothesis_calls_no_hook(heard: _Heard) -> None:
    live = _head("hypothesis", HYP, tags=["perf"])
    _insert([_over(live, tags=["perf", "kind-status:refuted", "kind-status-by:exp:a"])], [live])
    assert heard.calls == []


def test_a_planned_experiment_does_not_count_as_evidence() -> None:
    counts = lifecycle.counts_as_evidence
    assert not counts("experiment", "active", None, ["kind-status:planned"])
    assert counts("experiment", "active", None, ["kind-status:done"])
    assert counts("experiment", "active", None, [])
    # Only a live experiment row counts.
    assert not counts("experiment", "superseded", None, [])
    assert not counts("experiment", "active", NOW, [])
    assert not counts("semantic", "active", None, [])


def test_recording_a_planned_experiment_done_calls_after_experiments(heard: _Heard) -> None:
    planned = _head("experiment", tags=["kind-status:planned"])
    _set([_over(planned, tags=["kind-status:done"])], [planned])
    assert heard.calls == [("n", "agent:a", [EXP], [])]
    # Planned again: it stops counting.
    done = _head("experiment", tags=["kind-status:done"])
    _set([_over(done, tags=["kind-status:planned"])], [done])
    assert heard.calls[-1] == ("n", "agent:a", [EXP], [])


def test_retyping_a_fact_to_a_planned_experiment_calls_no_hook(heard: _Heard) -> None:
    fact = _head("semantic", tags=["perf"])
    _insert([_over(fact, memory_type="experiment", tags=["perf", "kind-status:planned"])], [fact])
    assert heard.calls == []


def test_setting_an_experiment_aside_calls_no_hook(heard: _Heard) -> None:
    live = _head("experiment", tags=["kind-status:done"])
    aside = ["kind-status:done", "set-aside:priority", "set-aside-on:2026-12-16"]
    _insert([_over(live, tags=aside)], [live])
    assert heard.calls == []


def test_a_failing_hook_leaves_the_write(heard: _Heard, caplog: pytest.LogCaptureFixture) -> None:
    heard.fails = True
    live = _head("experiment")
    assert _insert([_over(live, tombstoned_at=NOW)], [live]) == 1
    assert len(heard.calls) == 1
    assert "hypothesis status after a write in o/n failed" in caplog.text


def test_importing_the_registry_registers_the_hook() -> None:
    code = (
        "import server.operations.registry\n"
        "from server.memory.app import kind_status\n"
        "from server.memory.store import lifecycle\n"
        "assert lifecycle._experiment_hook is kind_status.after_experiments\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, check=True)


def test_memory_set_retyping_an_experiment_calls_after_experiments(heard: _Heard) -> None:
    live = _head("experiment")
    _set([_over(live, memory_type="semantic")], [live])
    # A new experiment row where an older one's edges outlived it counts again.
    _set([_over(live)], [None])
    assert heard.calls == [("n", "agent:a", [EXP], []), ("n", "agent:a", [EXP], [])]


def test_a_restored_hypothesis_reads_a_refutation_linked_while_it_was_deleted(
    heard: _Heard,
) -> None:
    deleted = _head("hypothesis", HYP, tombstoned_at=NOW, tags=["kind-status:open"])
    _insert([_over(deleted, tombstoned_at=None)], [deleted])
    assert heard.calls == [("n", "agent:a", [], [HYP])]


def test_a_rolled_back_hypothesis_reads_its_live_evidence(heard: _Heard) -> None:
    live = _head("hypothesis", HYP, tags=["kind-status:refuted", "kind-status-by:exp:a"])
    back = _over(live, tags=["kind-status:supported", "kind-status-by:exp:b"])
    _insert([back], [live])
    assert heard.calls == []
    _insert([back], [live], reinstates=True)
    assert heard.calls == [("n", "agent:a", [], [HYP])]


def test_adopting_a_fact_as_a_hypothesis_calls_no_hook(heard: _Heard) -> None:
    fact = _head("semantic", HYP)
    _insert([_over(fact, memory_type="hypothesis")], [fact])
    assert heard.calls == []


def test_retyping_a_fact_to_hypothesis_recomputes(heard: _Heard) -> None:
    fact = _head("semantic", HYP)
    _set([_over(fact, memory_type="hypothesis")], [fact])
    _set([_over(fact, memory_type="hypothesis")], [None])  # a first row
    assert heard.calls == [("n", "agent:a", [], [HYP])] * 2
    # Over a live hypothesis it keeps its tags.
    live = _head("hypothesis", HYP, tags=["kind-status:refuted"])
    _set([_over(live, value="The ledger read keeps p99 under 40 ms")], [live])
    assert len(heard.calls) == 2


@pytest.mark.parametrize("status", ["superseded", "proposed", "duplicate"])
def test_memory_set_over_a_retired_hypothesis_recomputes(heard: _Heard, status: str) -> None:
    retired = _head("hypothesis", HYP, status=status, tags=["kind-status:supported"])
    _set([_over(retired, status="active")], [retired])
    assert heard.calls == [("n", "agent:a", [], [HYP])]


def test_a_record_op_or_a_move_leaves_its_hypothesis_to_itself(heard: _Heard) -> None:
    fact = _head("semantic", HYP)
    planned = _head("experiment", tags=["kind-status:planned"])
    with kind_status.caller_sets_status():
        _set([_over(fact, memory_type="hypothesis")], [None])
        assert heard.calls == []
        # The experiments it makes start counting are still heard.
        _set([_over(planned, tags=["kind-status:done"])], [planned])
    assert heard.calls == [("n", "agent:a", [EXP], [])]
    _set([_over(fact, memory_type="hypothesis")], [None])
    assert heard.calls[-1] == ("n", "agent:a", [], [HYP])


def test_bulk_set_passes_new_hypothesis_rows_once_per_batch(heard: _Heard) -> None:
    rows, heads = [], []
    for i in range(3):
        fact = _head("semantic", f"hyp:{i}")
        rows.append(_over(fact, memory_type="hypothesis"))
        heads.append(None)
    exp = _head("experiment")
    rows.append(_over(exp, tombstoned_at=NOW))
    heads.append(exp)
    other = _head("semantic", "hyp:elsewhere", namespace="m")
    rows.append(_over(other, memory_type="hypothesis"))
    heads.append(None)
    _set(rows, heads)
    assert heard.calls == [
        ("n", "agent:a", [EXP], ["hyp:0", "hyp:1", "hyp:2"]),
        ("m", "agent:a", [], ["hyp:elsewhere"]),
    ]
    # A batch of no kind reads nothing.
    heard.calls.clear()
    _set([_over(_head("semantic", "k"))], [None])
    assert heard.calls == []


class _BulkCH:
    """No row at any key; every insert lands."""

    async def query_all(self, sql: str, params: Any = None, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def query_one(self, sql: str, params: Any = None, **_k: Any) -> Any:
        return None

    async def insert(self, table: str, rows: list[dict[str, Any]], **_k: Any) -> None:
        return None


class _Embedder:
    model_name = "fake-test"
    dim = 3

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


def test_bulk_set_hears_its_batch_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.app import bulk_set, session_summary
    from server.memory.app.extract import handler

    async def none(*_a: Any, **_k: Any) -> Any:
        return None

    async def empty(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    ch = _BulkCH()
    for module in (bulk_set, session_summary):
        monkeypatch.setattr(module, "get_client", lambda: ch)
        monkeypatch.setattr(module, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr("server.memory.store.versions_above", empty)
    monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", none)
    monkeypatch.setattr("server.memory.app.blacklist_guard.note_hit", none)
    monkeypatch.setattr("server.memory.app.entity_resolution.resolve_entities_for_write", empty)
    monkeypatch.setattr("server.memory.store.insert_embedding_rows", none)
    monkeypatch.setattr("server.memory.store.usage.record_usage_event", none)
    for name in ("write_entity_vectors", "write_entity_edges", "write_entity_triples"):
        monkeypatch.setattr(bulk_set, name, none)
    heard: list[tuple[list[str], list[Any]]] = []

    async def after_set(rows: Any, heads: Any) -> None:
        heard.append(([r["memory_key"] for r in rows], list(heads)))

    monkeypatch.setattr(kind_status, "after_set", after_set)
    entries = [
        _BulkSetEntry(memory_key=f"note:{i}", memory_type="semantic", value=f"Deploys run {i}")
        for i in range(3)
    ]
    out = asyncio.run(
        handler.handle_memory_bulk_set(
            MemoryBulkSetInput(org="o", namespace="n", agent="a", entries=entries)
        )
    )
    assert len(out.written) == 3
    assert heard == [(["note:0", "note:1", "note:2"], [None, None, None])]


class _Delete:
    def __init__(self) -> None:
        self.announces = False
        self.shapes: list[str] = []


@pytest.fixture
def delete(monkeypatch: pytest.MonkeyPatch) -> _Delete:
    from server.memory.app import handlers, webhooks

    w = _Delete()

    async def get_by_key(identity: Any, key: str, **_k: Any) -> Any:
        return _head("experiment" if key.startswith("exp:") else "semantic", key)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def retired(*_a: Any, **_k: Any) -> tuple[int, int]:
        return 0, 0

    async def announce(events: Any) -> bool:
        return w.announces

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(handlers, "_write_tombstone_row", nothing)
    monkeypatch.setattr(handlers, "_retire_derived", retired)
    monkeypatch.setattr(webhooks, "announce", announce)
    return w


def _delete_shape(key: str) -> str:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app import handlers
    from server.observability.budget_shape import current_budget_shape

    async def run() -> str:
        await handlers.handle_memory_delete(
            MemoryDeleteInput(org="o", namespace="n", agent="-", memory_key=key)
        )
        return current_budget_shape()

    return asyncio.run(run())


def test_deleting_an_experiment_notes_the_experiment_shape(delete: _Delete) -> None:
    assert _delete_shape(EXP) == "experiment"
    assert _delete_shape("fact:sla") == ""


def test_an_experiment_delete_that_announces_notes_webhook_experiment_last(
    delete: _Delete,
) -> None:
    delete.announces = True
    assert _delete_shape(EXP) == "webhook_experiment"
    assert _delete_shape("fact:sla") == "webhook"


def test_the_erasure_step_recomputes_each_namespace_of_the_user(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.erasure.app import saga_steps

    recomputed: list[tuple[str, list[str], str]] = []

    async def keys_of_user(org: str, user_id: str) -> list[tuple[str, list[str]]]:
        assert (org, user_id) == ("o", "alice")
        return [("a", ["exp:1", "exp:2"]), ("b", ["exp:3"]), ("c", ["exp:4"])]

    async def after_experiments(org: str, ns: str, keys: list[str], *, actor: str) -> int:
        # Its status versions do not wait for the erasure the step runs in.
        assert refusals._own_erasure.get() == ("user_id", "alice")
        recomputed.append((ns, keys, actor))
        if ns == "b":
            raise RuntimeError("ClickHouse is down")
        return len(keys)

    monkeypatch.setattr(kind_status, "experiment_keys_of_user", keys_of_user)
    monkeypatch.setattr(kind_status, "after_experiments", after_experiments)
    changed = asyncio.run(saga_steps._step_recompute_kinds_of_user("o", "alice"))
    # One namespace's failure never stops the others; the process actor, never a token's.
    assert changed == 3
    actor = saga_steps._INDEX_RESET_ACTOR
    assert recomputed == [
        ("a", ["exp:1", "exp:2"], actor),
        ("b", ["exp:3"], actor),
        ("c", ["exp:4"], actor),
    ]
    assert "hypothesis status after erasing alice in o/b failed" in caplog.text
