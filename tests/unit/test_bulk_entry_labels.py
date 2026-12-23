"""Each entry of a bulk memory write labelled on its own (`bulk_labels.write_labelled`): an
entry its label refuses answers that reason as its verdict and is not written, a plain
entry goes to the batch path, and one whose label, over its own or the version it
replaces, names a namespace is written alone as memory.set writes it, its label stored
first, with every other entry of its key; every result keeps its entry's place, carries
its label, and is listed where the batch lists its verdict."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import (
    BackendUnavailableError,
    DerivationRequiredError,
    QuotaExceededError,
    ValidationError,
)
from server.memory.api.models_bulk import MemoryBulkSetInput, MemoryBulkSetOutput, _BulkSetResult
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import bulk_labels, labels, write
from server.memory.domain.labels import LabelSet, Pair

PLAIN = LabelSet((), (), "bot", "service_account")
R1 = LabelSet(("r1#0",), (), "bot", "service_account")


class Calls:
    def __init__(self) -> None:
        self.batched: list[list[str]] = []
        self.alone: list[Any] = []
        self.recorded: list[tuple[str, LabelSet]] = []
        # memory key -> the error its write alone raises, or the answer's fields.
        self.raises: dict[str, Exception] = {}
        self.answers: dict[str, dict[str, Any]] = {}
        # memory key -> its live versions under the target and the shadow.
        self.heads: dict[str, list[Any]] = {}
        self.replaced: dict[str, Any] = {}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    c = Calls()

    async def key_pairs(identity: Any, keys: Any) -> dict[str, Pair[Any]]:
        out = {}
        for k, rows in c.heads.items():
            served = max(rows, key=lambda r: r.version)
            out[k] = Pair(served=served, hidden=(), live=tuple(rows))
        return out

    async def entry_label(ctx: Any, declared: labels.Declared, *, replaced: Any = None) -> Any:
        if declared.labels == ("refused",):
            return DerivationRequiredError("no derivation", mcp_message="send labels")
        label = R1 if declared.labels or (replaced and replaced[0]) else PLAIN
        return label

    async def batch(input: MemoryBulkSetInput, **_: Any) -> MemoryBulkSetOutput:
        c.batched.append([e.memory_key for e in input.entries])
        return MemoryBulkSetOutput(
            written=[_BulkSetResult(memory_key=e.memory_key, version=1) for e in input.entries]
        )

    async def memory_set(body: Any) -> Any:
        c.alone.append(body)
        if body.memory_key in c.raises:
            raise c.raises[body.memory_key]
        answer = {
            "version": 2,
            "memory_id": "m1",
            "conflict_verdict": "",
            "peers": [],
            "next": "",
            "status": "active",
            "retyped_from": "",
            "_label": None,
        }
        return SimpleNamespace(**{**answer, **c.answers.get(body.memory_key, {})})

    async def record_write(org: str, namespace: str, label: LabelSet, *, actor: str) -> None:
        c.recorded.append((namespace, label))

    async def person_user(*_: Any) -> str:
        return ""

    monkeypatch.setattr(labels, "key_pairs", key_pairs)
    monkeypatch.setattr(labels, "entry_label", entry_label)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *a: None))
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "person_user", person_user)
    monkeypatch.setattr(bulk_labels, "handle_memory_bulk_set", batch)
    monkeypatch.setattr(write, "handle_memory_set", memory_set)
    return c


def _input(*entries: dict[str, Any]) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(org="acme", namespace="c", agent="a", entries=list(entries))


def _head(namespace: str, version: int, entries: tuple[str, ...] = ()) -> Any:
    return SimpleNamespace(
        namespace=namespace, version=version, input_namespaces=entries, reach_removed=()
    )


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


async def test_a_plain_entry_over_a_labelled_head_is_written_alone(calls: Calls) -> None:
    """Fails when an entry that declares nothing goes to the batch path over a key whose
    served version is labelled, or whose live version sits in the shadow: the batch would
    store it unlabelled in the namespace and leave the shadow's version live beside it."""
    calls.heads = {
        "labelled-head": [_head("c~derived", 5, ("r1#0",))],
        "hidden-shadow": [_head("c", 7), _head("c~derived", 3)],
        "plain-head": [_head("c", 4)],
    }
    out, found = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "labelled-head", "value": "one"},
            {"memory_key": "hidden-shadow", "value": "two"},
            {"memory_key": "plain-head", "value": "three"},
        ),
        op="memory.bulk_set",
    )
    assert calls.batched == [["plain-head"]]
    assert [b.memory_key for b in calls.alone] == ["labelled-head", "hidden-shadow"]
    assert found[0] == R1 and calls.alone[0]._label == R1
    assert [r.version for r in out.written] == [2, 2, 1]


async def test_every_entry_of_a_key_written_alone_is_written_alone_in_order(
    calls: Calls,
) -> None:
    out, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "k", "value": "first", "labels": ["r1"]},
            {"memory_key": "other", "value": "plain"},
            {"memory_key": "k", "value": "second"},
        ),
        op="memory.bulk_set",
    )
    assert calls.batched == [["other"]]
    assert [(b.memory_key, b.value) for b in calls.alone] == [("k", "first"), ("k", "second")]
    assert [r.memory_key for r in out.written] == ["k", "other", "k"]


async def test_a_dry_run_stores_no_label(calls: Calls) -> None:
    await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"]}),
        op="memory.bulk_set",
        dry_run=True,
    )
    assert calls.recorded == [] and calls.alone[0].dry_run is True


async def test_an_entry_written_alone_is_listed_where_the_batch_lists_its_verdict(
    calls: Calls,
) -> None:
    """Fails when a labelled entry the review rule stores as a proposal, or that merges,
    conflicts or is retyped, is left out of the call's lists an import reads."""
    calls.answers = {
        "proposal": {"status": "proposed"},
        "merge": {"conflict_verdict": "merge", "version": 0},
        "conflict": {"conflict_verdict": "conflict", "status": "conflicted"},
        "duplicate": {"conflict_verdict": "duplicate", "status": "duplicate"},
        "retyped": {"retyped_from": "procedural"},
    }
    out, _ = await bulk_labels.write_labelled(
        _input(*({"memory_key": k, "value": k, "labels": ["r1"]} for k in calls.answers)),
        op="memory.bulk_set",
    )
    assert out.proposed == ["proposal"]
    assert (out.merged, out.conflicted, out.duplicates, out.retyped) == (
        ["merge"],
        ["conflict"],
        ["duplicate"],
        ["retyped"],
    )


async def test_a_labelled_entry_its_write_refuses_is_listed_as_the_batch_lists_it(
    calls: Calls,
) -> None:
    calls.raises = {
        "labelled": HTTPException(
            status_code=409,
            detail={
                "code": "PINNED_CONFLICT",
                "message": "pinned",
                "pinned_blocker_id": "m0",
                "memory_key": "labelled",
            },
        ),
        "near-pin": HTTPException(
            status_code=409,
            detail={"code": "PINNED_CONFLICT", "message": "close", "pinned_blocker_id": "m9"},
        ),
    }
    out, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "labelled", "value": "two", "labels": ["r1"]},
            {"memory_key": "near-pin", "value": "three", "labels": ["r1"]},
        ),
        op="memory.bulk_set",
    )
    got = [(r.version, r.conflict_verdict, r.pinned_blocker_id) for r in out.written]
    assert got == [(0, "pinned", "m0"), (0, "rejected", "m9")]
    assert (out.skipped_pinned, out.rejected_pinned) == (["labelled"], ["near-pin"])


async def test_any_other_4xx_of_a_write_alone_answers_its_entry(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refusal of a labelled entry's own write that the batch answers for the
    whole call (a quota, an invalid field) fails the call after the other entries were
    stored, or when a 5xx is answered on the entry."""
    calls.raises = {
        "over-quota": QuotaExceededError("memories", 10, 10, 1, "2026-01-01T00:00:00+00:00")
    }
    body_of = bulk_labels._alone_body

    def alone_body(input: Any, entry: Any, label: Any, dry_run: bool) -> Any:
        if entry.memory_key == "invalid":
            MemorySetInput.model_validate({"org": "acme"})
        return body_of(input, entry, label, dry_run)

    monkeypatch.setattr(bulk_labels, "_alone_body", alone_body)
    out, _ = await bulk_labels.write_labelled(
        _input(
            {"memory_key": "plain", "value": "one"},
            {"memory_key": "over-quota", "value": "two", "labels": ["r1"]},
            {"memory_key": "invalid", "value": "three", "labels": ["r1"]},
        ),
        op="memory.bulk_set",
    )
    _, quota, invalid = out.written
    assert (quota.version, quota.conflict_verdict) == (0, "write_refused")
    assert quota.next.startswith("QUOTA_EXCEEDED: ") and quota.input_namespaces == ["r1"]
    assert (invalid.conflict_verdict, invalid.next.startswith("VALIDATION_FAILED: ")) == (
        "write_refused",
        True,
    )
    assert invalid.input_namespaces == ["r1"]
    assert [b.memory_key for b in calls.alone] == ["over-quota"]
    calls.raises = {"down": BackendUnavailableError("down")}
    with pytest.raises(BackendUnavailableError):
        await bulk_labels.write_labelled(
            _input({"memory_key": "down", "value": "one", "labels": ["r1"]}),
            op="memory.bulk_set",
        )


async def test_more_entries_to_write_alone_than_the_bound_refuse_the_call_first(
    calls: Calls,
) -> None:
    entries = [
        {"memory_key": f"k{i}", "value": "v", "labels": ["r1"]} for i in range(labels.ALONE_MAX + 1)
    ]
    with pytest.raises(ValidationError) as e:
        await bulk_labels.write_labelled(_input(*entries), op="memory.bulk_set")
    assert e.value.to_detail()["reason"] == "labelled_entries_over_limit"
    assert e.value.to_detail()["limit"] == labels.ALONE_MAX
    assert calls.alone == [] and calls.batched == []


async def test_a_refused_entry_names_only_mcp_fields_over_mcp(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(labels, "call_transport", lambda: "mcp")
    out, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "refused", "value": "one", "labels": ["refused"]}),
        op="memory.bulk_set",
    )
    assert out.written[0].next == "send labels"
    monkeypatch.setattr(labels, "call_transport", lambda: "http")
    out, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "refused", "value": "one", "labels": ["refused"]}),
        op="memory.bulk_set",
    )
    assert out.written[0].next == "no derivation"


async def test_a_field_the_write_alone_drops_is_named(calls: Calls) -> None:
    out, _ = await bulk_labels.write_labelled(
        _input({"memory_key": "labelled", "value": "two", "labels": ["r1"], "topics": ["x"]}),
        op="memory.bulk_set",
    )
    assert out.written[0].next == "stored alone for its label, without topics"
