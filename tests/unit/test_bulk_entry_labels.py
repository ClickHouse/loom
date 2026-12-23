"""Each entry of a bulk memory write labelled on its own (`bulk_labels.write_labelled`): an
entry its label refuses answers that reason as its verdict and is not written, a plain
entry goes to the batch path, and a labelled one is written alone as memory.set writes
it, its label stored first; every result keeps its entry's place and carries its label."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import DerivationRequiredError
from server.memory.api.models_bulk import MemoryBulkSetInput, MemoryBulkSetOutput, _BulkSetResult
from server.memory.app import bulk_labels, labels, write
from server.memory.domain.labels import LabelSet

PLAIN = LabelSet((), (), "bot", "service_account")
R1 = LabelSet(("r1#0",), (), "bot", "service_account")


class Calls:
    def __init__(self) -> None:
        self.batched: list[list[str]] = []
        self.alone: list[Any] = []
        self.recorded: list[tuple[str, LabelSet]] = []
        self.pinned: set[str] = set()


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    c = Calls()

    async def entry_label(ctx: Any, declared: labels.Declared) -> Any:
        if declared.labels == ("refused",):
            return DerivationRequiredError("no derivation")
        return R1 if declared.labels else PLAIN

    async def batch(input: MemoryBulkSetInput, **_: Any) -> MemoryBulkSetOutput:
        c.batched.append([e.memory_key for e in input.entries])
        return MemoryBulkSetOutput(
            written=[_BulkSetResult(memory_key=e.memory_key, version=1) for e in input.entries]
        )

    async def memory_set(body: Any) -> Any:
        c.alone.append(body)
        if body.memory_key in c.pinned:
            detail = {"code": "PINNED_CONFLICT", "message": "pinned", "pinned_blocker_id": "m0"}
            raise HTTPException(status_code=409, detail=detail)
        return SimpleNamespace(
            version=2, memory_id="m1", conflict_verdict="", peers=[], next="", _label=None
        )

    async def record_write(org: str, namespace: str, label: LabelSet, *, actor: str) -> None:
        c.recorded.append((namespace, label))

    async def person_user(*_: Any) -> str:
        return ""

    monkeypatch.setattr(labels, "entry_label", entry_label)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a: None))
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "person_user", person_user)
    monkeypatch.setattr(bulk_labels, "handle_memory_bulk_set", batch)
    monkeypatch.setattr(write, "handle_memory_set", memory_set)
    return c


def _input(*entries: dict[str, Any]) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(org="acme", namespace="c", agent="a", entries=list(entries))


async def test_each_entry_is_answered_in_its_place_with_its_label(calls: Calls) -> None:
    out, found = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "plain", "value": "one"},
            {"memory_key": "labelled", "value": "two", "labels": ["r1"]},
            {"memory_key": "refused", "value": "three", "labels": ["refused"]},
            {"memory_key": "also-plain", "value": "four"},
        ),
        op="memory.bulk_set",
    )
    got = [(r.memory_key, r.version, r.conflict_verdict, r.input_namespaces) for r in out.written]
    assert got == [
        ("plain", 1, "", []),
        ("labelled", 2, "", ["r1"]),
        ("refused", 0, "derivation_required", []),
        ("also-plain", 1, "", []),
    ]
    assert [r.label_checked for r in out.written] == [True, True, None, True]
    assert found == [PLAIN, R1, None, PLAIN]
    assert calls.batched == [["plain", "also-plain"]]
    ((body,),) = [calls.alone]
    assert (body.memory_key, body.namespace, body._label) == ("labelled", "c", R1)
    assert calls.recorded == [("c", R1)]


async def test_a_dry_run_stores_no_label(calls: Calls) -> None:
    await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"]}),
        op="memory.bulk_set",
        dry_run=True,
    )
    assert calls.recorded == [] and calls.alone[0].dry_run is True


async def test_a_labelled_entry_its_write_refuses_is_listed_as_the_batch_lists_it(
    calls: Calls,
) -> None:
    calls.pinned.add("labelled")
    out, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"]}),
        op="memory.bulk_set",
    )
    (result,) = out.written
    assert (result.version, result.conflict_verdict, result.pinned_blocker_id) == (
        0,
        "pinned",
        "m0",
    )
    assert out.skipped_pinned == ["labelled"]


async def test_a_field_the_write_alone_drops_is_named(calls: Calls) -> None:
    out, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"], "topics": ["x"]}),
        op="memory.bulk_set",
    )
    assert out.written[0].next == "stored alone for its label, without topics"
