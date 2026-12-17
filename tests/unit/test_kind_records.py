"""`hypothesis.record` and `requirement.record` over stubbed planes: the row, then the
writer's own record, then the watched edges, in that order; a re-record that states no
status names no stated field, which the record write keeps; reserved caller tags dropped;
the gate and a key of another type refused before any write; and a hypothesis's status
recomputed when it was stated, or when the writer's row was not live and assessed before.
The memory.set stub stores the tags `carry_state` gives over the head, so the state a
write carries is what is checked."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError

from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError, ValidationError
from server.memory.api.models_kinds import (
    HypothesisRecordInput,
    RequirementRecordInput,
    StatusSet,
)
from server.memory.app import kind_records, upstream_settle
from server.memory.domain import record_kinds as rk

KEY = "hyp:ledger-latency"


class _World:
    """What the stubs read and what they saw written, in order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.head: SimpleNamespace | None = None
        self.prior = False  # the writer holds an active record at the key
        self.sets: list[Any] = []
        self.stored_tags: list[list[str]] = []
        self.owned: list[frozenset[str]] = []
        self.records: list[Any] = []
        self.edges: list[dict[str, Any]] = []
        self.recomputed: list[list[str]] = []
        self.recompute_writers: list[Any] = []
        self.recompute_fails = 0
        self.recompute_tags: list[str] | None = None  # the status tags a recompute writes
        self.head_reads: list[tuple[Any, bool]] = []  # each head read's identity, sequential


def _row(
    tags: list[str], *, status: str = "active", memory_type: str = "hypothesis"
) -> SimpleNamespace:
    return SimpleNamespace(
        memory_type=memory_type, status=status, tombstoned_at=None, tags=list(tags)
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    import server.memory.app.kind_status as kind_status
    import server.memory.app.ops as ops
    import server.memory.app.records as records
    import server.memory.app.write as write

    w = _World()

    async def kinds_open() -> bool:
        return True

    async def writer_heads(org: str, ns: str, recs: dict[str, Any]) -> dict[str, Any]:
        w.head_reads += [(rec["_identity"], sequential_reads_active()) for rec in recs.values()]
        return {} if w.head is None else {key: w.head for key in recs}

    async def check_edges(org: str, writer: Any, wanted: Any, text: str, *, op: str) -> Any:
        return upstream_settle.DependsOnCheck()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def checked_text(org: str, ns: str, text: str, **kw: Any) -> tuple[str, list[str]]:
        return "", []

    async def memory_set(inp: Any) -> Any:
        w.events.append("set")
        w.sets.append(inp)
        w.owned.append(rk._OWNED.get())
        # What memory.set stores over the writer's head.
        tags = rk.carry_state(inp.tags, w.head.tags if w.head is not None else ())
        w.stored_tags.append(tags)
        w.head = _row(tags)
        return SimpleNamespace(memory_id="m-1")

    async def record_write(inp: Any) -> Any:
        w.events.append("record")
        w.records.append(inp)
        return SimpleNamespace(record_id="rec-1", superseded_record_id="rec-0" if w.prior else "")

    async def link_edge(*rows: dict[str, Any]) -> None:
        w.events.append("edge")
        w.edges += rows

    async def recompute(
        org: str, ns: str, keys: list[str], *, actor: str, writer: Any
    ) -> list[StatusSet]:
        w.events.append("recompute")
        w.recomputed.append(list(keys))
        w.recompute_writers.append(writer)
        if w.recompute_fails:
            w.recompute_fails -= 1
            raise RuntimeError("ClickHouse is down")
        if w.recompute_tags is not None and w.head is not None:
            w.head = _row(rk.with_status(w.head.tags, None) + w.recompute_tags)
        return []

    monkeypatch.setattr(kind_records, "kinds_open", kinds_open)
    monkeypatch.setattr(kind_records, "writer_heads", writer_heads)
    monkeypatch.setattr(upstream_settle, "check_edges", check_edges)
    monkeypatch.setattr(kind_records, "ensure_kind_schema", nothing)
    monkeypatch.setattr(kind_records, "checked_text", checked_text)
    monkeypatch.setattr(kind_records, "tombstone_kind_records", nothing)
    monkeypatch.setattr(write, "handle_memory_set", memory_set)
    monkeypatch.setattr(records, "write_record", record_write)
    monkeypatch.setattr(ops, "link_edge", link_edge)
    monkeypatch.setattr(kind_status, "recompute", recompute)
    return w


def _hypothesis(**kw: Any) -> Any:
    body = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "name": "Ledger latency",
        "claim": "The ledger read keeps p99 under 50 ms",
        "refutation_criterion": "p99 above 50 ms at 2,000 rps",
        **kw,
    }
    return asyncio.run(kind_records.handle_hypothesis_record(HypothesisRecordInput(**body)))


def _requirement(**kw: Any) -> Any:
    body = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "name": "Ledger p99",
        "statement": "The ledger read answers within 50 ms at p99",
        **kw,
    }
    return asyncio.run(kind_records.handle_requirement_record(RequirementRecordInput(**body)))


def _record_values(w: _World) -> dict[str, Any]:
    return {name: f.value for name, f in w.records[-1].fields.items()}


def test_hypothesis_record_writes_row_record_and_edges_in_order(world: _World) -> None:
    out = _hypothesis(depends_on=["fact:ledger-sla"], status="open")
    assert world.events == ["set", "record", "edge", "recompute"]
    row = world.sets[0]
    assert (row.memory_key, row.memory_type, row.source_trace) == (KEY, "hypothesis", "hypothesis")
    assert row.value == (
        "The ledger read keeps p99 under 50 ms\nShown wrong if: p99 above 50 ms at 2,000 rps"
    )
    record = world.records[0]
    assert (record.schema_name, record.memory_key, record.agent) == ("hypothesis", KEY, "a")
    values = _record_values(world)
    assert values["name"] == "Ledger latency" and values["rationale"] is None
    assert values["stated_status"] == "open" and values["stated_at"]
    assert [(e["from_key"], e["to_key"], e["relation"]) for e in world.edges] == [
        (KEY, "fact:ledger-sla", "depends_on")
    ]
    assert out.memory_key == KEY and out.memory_id == "m-1" and out.record_id == "rec-1"
    assert out.depends_on_linked == ["fact:ledger-sla"] and out.watches_upstream
    assert out.kind_state.kind == "hypothesis" and out.superseded_prior is False


def test_a_name_with_no_letter_or_digit_and_no_key_is_refused(world: _World) -> None:
    with pytest.raises(HTTPException) as e:
        _hypothesis(name="?! —")
    assert e.value.status_code == 400 and e.value.detail["code"] == "MISSING_IDENTITY_FIELD"
    assert world.events == []
    assert _hypothesis(name="?! —", memory_key="hyp:mine").memory_key == "hyp:mine"


@pytest.mark.parametrize(
    ("record", "blank"),
    [(_hypothesis, "name"), (_hypothesis, "claim"), (_requirement, "statement")],
)
def test_whitespace_alone_is_refused_before_any_write(
    world: _World, record: Any, blank: str
) -> None:
    with pytest.raises(PydanticValidationError) as e:
        record(memory_key="k:x", **{blank: " \t\n "})
    assert [err["loc"] for err in e.value.errors()] == [(blank,)]
    assert world.events == []
    # Text around the words is dropped.
    record(memory_key="k:x", **{blank: "  Ledger p99  "})
    assert _record_values(world)[blank] == "Ledger p99"


def test_a_re_record_without_status_keeps_the_stated_status(world: _World) -> None:
    world.prior = True
    world.head = _row(["kind-status:refuted", "kind-status-by:writer"])
    out = _hypothesis(rationale="Measured on staging")
    # No stated field is named, so the record write keeps the writer's
    # (test_record_identity.py).
    assert set(world.records[-1].fields) == {"name", "claim", "refutation_criterion", "rationale"}
    # A live, assessed row keeps its tags: no recompute.
    assert world.recomputed == [] and out.superseded_prior is True
    assert world.stored_tags[-1] == ["kind-status:refuted", "kind-status-by:writer"]


def test_a_re_record_never_restores_a_set_aside_row(world: _World) -> None:
    aside = ["set-aside:priority", "set-aside-on:2026-12-15"]
    world.head = _row(["kind-status:open", "kind-status-by:writer", *aside])
    _hypothesis(tags=["set-aside:scope", "perf"], status="supported")
    assert not world.owned[-1] & set(rk.SET_ASIDE_FAMILY)
    assert (
        set(aside) <= set(world.stored_tags[-1]) and "set-aside:scope" not in world.stored_tags[-1]
    )


def test_a_key_holding_another_type_is_refused(world: _World) -> None:
    world.head = _row(["perf"], memory_type="semantic")
    with pytest.raises(ValidationError) as e:
        _hypothesis()
    assert e.value.extra["reason"] == "field_invalid" and e.value.extra["field"] == "memory_key"
    assert world.events == []


@pytest.mark.parametrize("head", [None, ["kind-status:supported", "kind-status-by:exp:a"]])
def test_reserved_caller_tags_are_dropped(world: _World, head: list[str] | None) -> None:
    # Over no live row the write owns the status family; a caller's status tag still goes.
    world.head = None if head is None else _row(head, status="superseded")
    _hypothesis(tags=["Kind-Status:refuted", "kind-status:refuted", "set-aside:scope", "perf"])
    assert world.sets[0].tags == ["perf"]
    assert world.stored_tags[0] == ["perf"]


def test_the_gate_refuses_before_any_write(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(kind_records, "kinds_open", closed)
    for record in (_hypothesis, _requirement):
        with pytest.raises(OverloadedError) as e:
            record()
        assert e.value.status_code == 503 and e.value.extra["retry_after_s"] == 30
    assert world.events == []


def test_requirement_record_writes_derived_from_edges(world: _World) -> None:
    out = _requirement(depends_on=["fact:sla"], derived_from=["doc:contract", "fact:sla"])
    assert [(e["to_key"], e["relation"]) for e in world.edges] == [
        ("fact:sla", "depends_on"),
        ("doc:contract", "derived_from"),
        ("fact:sla", "derived_from"),
    ]
    assert out.memory_key == "req:ledger-p99"
    assert out.depends_on_linked == ["fact:sla", "doc:contract"]
    assert world.sets[0].memory_type == "requirement" and world.recomputed == []
    assert "stated_status" not in world.records[0].fields


def test_record_edges_carry_no_explanation(world: _World) -> None:
    _requirement(depends_on=["fact:sla"], derived_from=["doc:contract"])
    _hypothesis(depends_on=["fact:sla"])
    assert {e["explanation"] for e in world.edges} == {""}
    assert [e["evidence"] for e in world.edges] == [
        ["requirement.record"],
        ["requirement.record"],
        ["hypothesis.record"],
    ]


@pytest.mark.parametrize(
    ("head", "recomputes"),
    [
        (None, True),
        (_row(["kind-status:refuted", "kind-status-by:exp:a"], status="superseded"), True),
        (_row(["kind-status:supported", "kind-status-by:writer"]), False),
    ],
)
def test_a_writers_first_record_recomputes_its_key(
    world: _World, head: SimpleNamespace | None, recomputes: bool
) -> None:
    world.head = head
    _hypothesis()
    assert world.recomputed == ([[KEY]] if recomputes else [])
    if head is not None and head.status == "superseded":
        # Written without the retired row's status, owning the family with no tag of it.
        assert world.owned[0] == frozenset(rk.STATUS_FAMILY)
        assert not any(t.startswith(rk.STATUS_FAMILY) for t in world.stored_tags[0])


def test_a_retried_first_record_after_a_failed_recompute_recomputes(world: _World) -> None:
    world.recompute_fails = 1
    with pytest.raises(RuntimeError):
        _hypothesis()
    # The first call left a live row with no kind-status-by: tag.
    assert world.head is not None and not rk.tag_value(world.head.tags, rk.STATUS_BY)
    _hypothesis()
    assert world.recomputed == [[KEY], [KEY]]


def test_record_kind_reads_the_writers_head_sequentially(world: _World) -> None:
    _hypothesis()
    # The head read before the write and the read-back after it.
    assert [sequential for _, sequential in world.head_reads] == [True, True]


def test_the_writers_own_row_is_recomputed_and_answered_by_its_identity(
    world: _World,
) -> None:
    # However many rows the key holds, the recompute reads the writer's row and the
    # answer reads it back by its identity.
    world.recompute_tags = ["kind-status:refuted", "kind-status-by:writer"]
    out = _hypothesis(user_id="u9", session_id="s9", status="refuted")
    mine = ("a", "u9", "s9")
    assert world.recompute_writers == [mine]
    assert [identity for identity, _ in world.head_reads] == [mine, mine]
    assert (out.kind_state.status, out.kind_state.status_by) == ("refuted", "writer")


def test_a_stated_status_is_the_servers_time_and_writer(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kind_records, "writer_actor", lambda: "user:maya")
    before = datetime.now(UTC)
    _hypothesis(status="refuted")
    values = _record_values(world)
    assert values["stated_by"] == "user:maya"
    assert datetime.fromisoformat(values["stated_at"]) >= before.replace(microsecond=0)
