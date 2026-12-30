"""memory.outcome / memory.outcome_run under a negative outcome emit `harm`:
the caller relied on the row and the work ended badly. memory.outcome judges the
memory itself, so it emits `misled` too.
Handlers run against a scripted fake ClickHouse; usage events are captured at
`memory_repo.record_usage_event`."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_temporal import MemoryOutcomeInput, MemoryOutcomeRunInput


class _FakeCH:
    def __init__(self) -> None:
        self.one: list[dict[str, Any] | None] = []
        self.all: list[list[dict[str, Any]]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        return self.one.pop(0) if self.one else None

    async def query_all(self, sql, params=None):
        self.calls.append((sql, params or {}))
        return self.all.pop(0) if self.all else []

    async def insert(self, table, rows, settings=None):
        self.inserted.append((table, rows))


@pytest.fixture
def env(monkeypatch):
    import server.core.ch as ch_mod
    from server.memory import store as memory_repo

    fake = _FakeCH()
    events: list[dict[str, Any]] = []

    async def record(**kw):
        events.append(kw)

    async def get_by_id(memory_id, **kw):
        return SimpleNamespace(memory_id=memory_id, namespace="n", evidence_count=1)

    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(ch_mod, "get_client", lambda: fake)
    return fake, events


def test_outcome_run_negative_emits_one_harm_per_resolved_row(env) -> None:
    from server.memory.app.ops import handle_memory_outcome_run

    fake, events = env
    fake.all.append(
        [
            {"memory_id": "id-a", "memory_key": "k1"},
            {"memory_id": "id-b", "memory_key": "k2"},
        ]
    )
    out = asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(
                org="o",
                namespace="n",
                outcome="negative",
                memory_keys=["k1", "k2", "missing"],
                weight=2,
            )
        )
    )
    assert out.applied == 2 and out.keys_matched == 3
    assert [(e["memory_id"], e["event_type"], e["event_count"]) for e in events] == [
        ("id-a", "harm", 2),
        ("id-b", "harm", 2),
    ]


def test_outcome_run_positive_and_used_are_unchanged(env) -> None:
    from server.memory.app.ops import handle_memory_outcome_run

    fake, events = env
    fake.all.append([{"memory_id": "id-a", "memory_key": "k1"}])
    asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(org="o", namespace="n", outcome="positive", memory_keys=["k1"])
        )
    )
    fake.all.append([{"memory_id": "id-a", "memory_key": "k1"}])
    asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(org="o", namespace="n", outcome="used", memory_keys=["k1"])
        )
    )
    assert [e["event_type"] for e in events] == ["evidence", "used"]


def test_outcome_negative_by_id_emits_harm_and_keeps_the_quarantine_gate_off(
    env, monkeypatch
) -> None:
    from server.memory.app.ops import handle_memory_outcome
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_negative_demote_threshold", 0)
    fake, events = env
    fake.one.append({"evidence_count": 1})  # the read-back after the write
    out = asyncio.run(
        handle_memory_outcome(
            MemoryOutcomeInput(
                org="o",
                namespace="n",
                memory_id="id-a",
                outcome="negative",
                weight=1,
            )
        )
    )
    assert out.recorded and not out.quarantined
    assert [(e["memory_id"], e["event_type"]) for e in events] == [
        ("id-a", "harm"),
        ("id-a", "misled"),
    ]
    # the `rejection` counter is the quarantine gate and stays off at threshold 0
    assert fake.inserted == []


# ---- the audit rows that name the memory ----------------------------------------------

_REMOVAL = "finance#0:default_label"
# The label of a row of `n` that carries a removal, as `audit_label.label_of` names it.
_LABEL = {"namespace": "n", "input_namespaces": [], "label_set_id": 0, "reach_removed": [_REMOVAL]}


def _stored(event: str, inp: Any) -> dict[str, Any]:
    """The subject the transport's audit row of the call stores, through the funnel."""
    from server.observability.audit import audit_row, input_subject

    return dict(json.loads(audit_row(event, "o", "n", "a", input_subject(inp))["subject"]))


def test_an_outcome_names_a_memory_carrying_a_removal_only_to_its_readers(env, monkeypatch) -> None:
    """memory.outcome reads the row and writes usage events alone: the store's read by id
    notes the row, so the transport's audit row of the call carries its label; a plain
    row's carries none."""
    from server.core import request_work
    from server.memory import store as memory_repo
    from server.memory.app.ops import handle_memory_outcome
    from server.memory.store import reads

    fake, _ = env
    monkeypatch.setattr(memory_repo, "get_by_id", reads.get_by_id)
    inp = MemoryOutcomeInput(org="o", namespace="n", memory_id="id-a", outcome="positive")
    for removal, label in (([_REMOVAL], [_LABEL]), ([], None)):

        async def row_by_id(memory_id, removal=removal, **kw):
            return SimpleNamespace(
                memory_id=memory_id,
                org="o",
                namespace="n",
                evidence_count=1,
                reach_removed=removal,
            )

        monkeypatch.setattr(reads, "_row_by_id", row_by_id)
        fake.one.append({"evidence_count": 2})  # the read-back after the write
        with request_work.bind(request_work.RequestWork()):
            assert asyncio.run(handle_memory_outcome(inp)).recorded
            stored = _stored("memory.outcome", inp)
        assert stored.get("row_labels") == label, stored


@pytest.mark.parametrize("admitted", [True, False], ids=["admitted", "left_out"])
def test_an_outcome_of_recalled_keys_names_a_memory_carrying_a_removal_only_to_its_readers(
    env, monkeypatch, admitted
) -> None:
    """memory.outcome_run notes each row it reads that the caller's label scope admits: an
    audit row that names the key of one carrying a removal carries its label, and one that
    names only a plain row's carries none. Each row the read returns is judged again, so
    a row the scope leaves out is noted for none: the caller's own audit row stays listed
    to it."""
    from server.core import label_scope, request_work
    from server.memory.app.ops import handle_memory_outcome_run

    async def load(org, targets):
        return label_scope.LabelScope(targets=targets, unheld={"n": (_REMOVAL,)})

    if not admitted:
        monkeypatch.setattr(label_scope, "_loader", load)
    fake, events = env
    fake.all.append(
        [
            {
                "memory_id": "id-a",
                "memory_key": "k1",
                "org": "o",
                "namespace": "n",
                "input_namespaces": [],
                "label_set_id": 0,
                "reach_removed": [_REMOVAL],
            },
            {
                "memory_id": "id-b",
                "memory_key": "k2",
                "org": "o",
                "namespace": "n",
                "input_namespaces": [],
                "label_set_id": 0,
                "reach_removed": [],
            },
        ]
    )
    both = MemoryOutcomeRunInput(
        org="o", namespace="n", outcome="positive", memory_keys=["k1", "k2"]
    )
    plain = both.model_copy(update={"memory_keys": ["k2"]})
    with request_work.bind(request_work.RequestWork()):
        assert asyncio.run(handle_memory_outcome_run(both)).applied == 2
        named, unnamed = _stored("memory.outcome_run", both), _stored("memory.outcome_run", plain)
    assert named.get("row_labels") == ([_LABEL] if admitted else None), named
    assert "row_labels" not in unnamed, unnamed


def test_an_outcome_of_a_runs_keys_credits_and_counts_only_what_the_caller_reads(
    env, monkeypatch
) -> None:
    """Fails when memory.outcome_run counts in `keys_matched` a key the run's trace lists
    that the caller's label scope reads no row of, or reads the recalled rows under the
    namespace's name alone: a labelled row the run recalled, stored in the derived shadow,
    would take no credit, and a hidden row of the namespace would."""
    from server.core import label_scope
    from server.memory import store as memory_repo
    from server.memory.app.ops import handle_memory_outcome_run
    from server.memory.store import HiddenKeys

    async def load(org, targets):
        return label_scope.LabelScope(targets=tuple(targets), shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    asked: list[list[str]] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> HiddenKeys:
        asked.append(sorted(keys))
        return HiddenKeys({"secret"}, set(keys))

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    fake, events = env
    fake.all.append([{"memory_key": "k1"}, {"memory_key": "secret"}])  # the run's trace
    fake.all.append([{"memory_id": "id-a", "memory_key": "k1", "namespace": "n~derived"}])
    out = asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(org="o", namespace="n", outcome="positive", run_id="r1")
        )
    )
    assert (out.applied, out.keys_matched) == (1, 1)
    assert asked == [["k1", "secret"]]
    sql, params = fake.calls[-1]
    assert "namespace = {ns:String}" not in sql and params["keys"] == ["k1"]
    assert "n~derived" in json.dumps(params)
    assert [e["memory_id"] for e in events] == ["id-a"]
