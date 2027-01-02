"""A double-encoded JSON value and a value over the embed cap
are stored as given and the write answers with one advisory line per shape;
plain strings, genuine objects and non-searchable types are left alone."""

from __future__ import annotations

import json

import pytest

from server.memory.api.models_crud import MemorySetInput
from server.memory.app import write as write_mod
from server.memory.domain.value_shape import (
    double_encoded_json_advisory,
    oversized_value_advisory,
    value_shape_advisories,
)
from server.settings import settings
from tests.unit.memory_store import MemoryStore, wire_memory_store

_ALERT = {
    "excerpt": "CPU steal time above 40% on three nodes for eleven minutes " * 20,
    "severity": "page",
    "symbol": "cpu_steal_high",
}
_LONG_TEXT = "Deploys happen on Thursday after the on-call handover. " * 750  # ~40 KB


def test_double_encoded_dict_is_flagged() -> None:
    adv = double_encoded_json_advisory(json.dumps(_ALERT))
    assert adv is not None
    assert "JSON object" in adv and "double-encoded" in adv
    assert "1200-char excerpt" in adv and "memory.set accepts any JSON value" in adv
    assert "`tags` / `entities`" in adv


def test_double_encoded_list_is_flagged_as_an_array() -> None:
    adv = double_encoded_json_advisory(json.dumps([_ALERT, _ALERT]))
    assert adv is not None and "JSON array" in adv


@pytest.mark.parametrize(
    "value",
    [
        "{ this looks like an object but is prose about braces } " * 3,
        "[bracketed] heading followed by a paragraph of plain text " * 3,
        "Deploys happen on Thursday after the on-call handover. " * 3,
        json.dumps("a JSON string that is not an object" * 4),
        json.dumps({"k": "v"}),  # 10 chars: under the floor
        "",
    ],
)
def test_strings_that_are_not_json_documents_are_not_flagged(value: str) -> None:
    assert double_encoded_json_advisory(value) is None


@pytest.mark.parametrize("value", [_ALERT, [_ALERT], True, 7, 2.5, None])
def test_genuine_json_values_are_not_flagged(value: object) -> None:
    """A dict sent as a dict is the fix, not the mistake."""
    assert double_encoded_json_advisory(value) is None


def test_oversized_semantic_string_is_flagged_with_its_size() -> None:
    adv = oversized_value_advisory(_LONG_TEXT, "semantic")
    assert adv is not None
    assert f"{len(json.dumps(_LONG_TEXT)):,} characters" in adv
    assert "first 1200 are embedded" in adv and "knowledge.add" in adv


def test_oversized_dict_is_measured_on_its_serialization() -> None:
    assert oversized_value_advisories_for({"doc": _LONG_TEXT}) is not None
    assert oversized_value_advisories_for({"doc": "short"}) is None


def oversized_value_advisories_for(value: object) -> str | None:
    return oversized_value_advisory(value, "semantic")


@pytest.mark.parametrize("memory_type", ["episodic", "profile"])
def test_non_searchable_types_are_never_flagged_as_oversized(memory_type: str) -> None:
    assert oversized_value_advisory(_LONG_TEXT, memory_type) is None


def test_value_at_the_cap_is_not_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_value_advisory_chars", len(json.dumps(_LONG_TEXT)))
    assert oversized_value_advisory(_LONG_TEXT, "semantic") is None
    assert oversized_value_advisory(_LONG_TEXT + "x", "semantic") is not None


def test_setting_zero_disables_the_oversized_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_value_advisory_chars", 0)
    assert oversized_value_advisory(_LONG_TEXT, "semantic") is None


def test_entry_point_stacks_double_encoded_and_oversized() -> None:
    value = json.dumps({"excerpt": _LONG_TEXT, "symbol": "cpu_steal_high"})
    lines = value_shape_advisories(value, "semantic")
    assert len(lines) == 2
    assert "double-encoded" in lines[0] and "knowledge.add" in lines[1]
    assert value_shape_advisories(value, "episodic") == [lines[0]]
    assert value_shape_advisories("plain fact", "semantic") == []


_SMALL_ALERT = {
    "excerpt": "CPU steal time above 40% on three nodes for eleven minutes " * 4,
    "severity": "page",
    "symbol": "cpu_steal_high",
}


def test_entry_point_keeps_the_base64_advisory() -> None:
    import base64

    blob = base64.b64encode(json.dumps(_SMALL_ALERT).encode()).decode()
    lines = value_shape_advisories(blob, "semantic")
    assert len(lines) == 1 and "base64" in lines[0]


def test_base64_envelope_sent_as_a_string_earns_the_base64_line_alone() -> None:
    """The envelope string is also a double-encoded object; the base64 line
    names the root cause, so it wins (exactly one line)."""
    import base64

    blob = base64.b64encode(json.dumps(_SMALL_ALERT).encode()).decode()
    envelope = json.dumps({"encoding": "x-base64", "payload": blob})
    lines = value_shape_advisories(envelope, "semantic")
    assert len(lines) == 1 and "base64" in lines[0] and "double-encoded" not in lines[0]


@pytest.mark.asyncio
async def test_memory_set_returns_both_lines_for_a_large_double_encoded_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    value = json.dumps({"excerpt": _LONG_TEXT, "severity": "page", "symbol": "cpu_steal_high"})
    assert len(value) > 40_000
    out = await write_mod.handle_memory_set(
        MemorySetInput(
            org="t", namespace="n", agent="a", memory_key="k", value=value, classify=False
        )
    )
    head = store.head(memory_key="k", agent="a")
    assert head is not None and json.loads(head["value"]) == value, "stored as given"
    assert len(out.advisories) == 2
    assert "double-encoded" in out.advisories[0]
    assert "knowledge.add" in out.advisories[1]

    fixed = await write_mod.handle_memory_set(
        MemorySetInput(
            org="t",
            namespace="n",
            agent="a",
            memory_key="k2",
            value={"severity": "page", "symbol": "cpu_steal_high"},
            classify=False,
        )
    )
    assert fixed.advisories == []


@pytest.mark.parametrize("text", ["[" * 20_000, '{"a":' * 20_000], ids=["arrays", "objects"])
@pytest.mark.asyncio
async def test_a_string_of_nested_brackets_is_a_string_and_the_write_answers(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """Fails when the advisory reads only the parser's `ValueError`: a string nested
    deeper than the parser reads is no document, and the write that stored it answers."""
    assert double_encoded_json_advisory(text) is None
    wire_memory_store(monkeypatch, MemoryStore())
    out = await write_mod.handle_memory_set(
        MemorySetInput(
            org="t", namespace="n", agent="a", memory_key="k", value=text, classify=False
        )
    )
    assert out.version > 0 and not out.noop
    assert not any("double-encoded" in line for line in out.advisories)


def test_oversized_advisory_fires_past_excerpt_limit_by_default() -> None:
    assert settings.memory_value_advisory_chars == 1200
    assert oversized_value_advisory("a" * 1198, "semantic") is None  # 1,200 serialized
    adv = oversized_value_advisory("a" * 1500, "semantic")
    assert adv is not None
    assert "first 1200 are embedded" in adv
    assert "split the value" in adv and "knowledge.add" in adv


def test_bulk_response_attaches_non_searchable_and_shape_advisories_and_count() -> None:
    from server.memory.api.models_bulk import (
        LOCKED,
        MemoryBulkSetInput,
        _BulkSetEntry,
        _BulkSetResult,
    )
    from server.memory.app.bulk_rows import _BulkWriteState, _Step
    from server.memory.app.bulk_set import _bulk_output
    from server.memory.app.bulk_verdicts import BulkVerdictPlan
    from server.memory.domain.memory_types import NOT_SEARCHABLE_ADVISORIES

    entries = [
        _BulkSetEntry(memory_key="ep", value="USER: rented 101 chairs", memory_type="episodic"),
        _BulkSetEntry(memory_key="long", value="x" * 1500, memory_type="semantic"),
        _BulkSetEntry(memory_key="dbl", value=json.dumps(_SMALL_ALERT), memory_type="semantic"),
        _BulkSetEntry(memory_key="ok", value="short fact", memory_type="semantic"),
        _BulkSetEntry(memory_key="refused", value="x" * 1500, memory_type="episodic"),
    ]
    state = _BulkWriteState()
    for i, entry in enumerate(entries):
        verdict = LOCKED if entry.memory_key == "refused" else ""
        res = _BulkSetResult(
            memory_key=entry.memory_key,
            version=0 if verdict else 1,
            memory_id="" if verdict else f"m{i}",
            conflict_verdict=verdict,
        )
        state.results.append(res)
        if not verdict:
            state.steps.append(
                _Step(result=res, entry=entry, row={"memory_type": entry.memory_type, "tags": []})
            )
    batch = MemoryBulkSetInput(org="t", namespace="n", agent="a", entries=entries)
    out = _bulk_output(batch, state, BulkVerdictPlan(), {})
    by_key = {r.memory_key: r for r in out.written}
    assert by_key["ep"].advisories == [NOT_SEARCHABLE_ADVISORIES["episodic"]]
    assert len(by_key["long"].advisories) == 1 and "knowledge.add" in by_key["long"].advisories[0]
    assert len(by_key["dbl"].advisories) == 1 and "double-encoded" in by_key["dbl"].advisories[0]
    assert by_key["ok"].advisories == []
    assert by_key["refused"].advisories == []
    assert out.advisories_count == 3
    assert out.model_dump(mode="json")["advisories_count"] == 3

    clean_entry = _BulkSetEntry(memory_key="ok", value="short fact", memory_type="semantic")
    clean_state = _BulkWriteState()
    clean_res = _BulkSetResult(memory_key="ok", version=1, memory_id="m0")
    clean_state.results.append(clean_res)
    clean_state.steps.append(
        _Step(result=clean_res, entry=clean_entry, row={"memory_type": "semantic", "tags": []})
    )
    clean_out = _bulk_output(
        MemoryBulkSetInput(org="t", namespace="n", agent="a", entries=[clean_entry]),
        clean_state,
        BulkVerdictPlan(),
        {},
    )
    assert clean_out.advisories_count == 0
    assert "advisories_count" not in clean_out.model_dump(mode="json")


def test_append_batch_skips_episodic_not_searchable_advisory() -> None:
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
    from server.memory.app.bulk_rows import _BulkWriteState, _Step
    from server.memory.app.bulk_set import _bulk_output
    from server.memory.app.bulk_verdicts import BulkVerdictPlan

    entry = _BulkSetEntry(memory_key="turn-1", value="USER: hello", memory_type="episodic")
    state = _BulkWriteState(strict_append=True)
    res = _BulkSetResult(memory_key="turn-1", version=1, memory_id="m0")
    state.results.append(res)
    state.steps.append(_Step(result=res, entry=entry, row={"memory_type": "episodic", "tags": []}))
    out = _bulk_output(
        MemoryBulkSetInput(org="t", namespace="n", agent="a", entries=[entry]),
        state,
        BulkVerdictPlan(),
        {},
    )
    assert out.written[0].advisories == []
    assert out.advisories_count == 0
    assert "advisories_count" not in out.model_dump(mode="json")
