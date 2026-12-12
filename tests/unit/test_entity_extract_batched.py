"""The entity extractor sends the values of one namespace in one model call, up to
`values_per_call` at a time, and sends a value in a call of its own only when the batched
answer leaves it out or gives it in another shape, or the provider refuses the call for
what it carries; an outage is not sent again value by value. CH-free: the reads, the
write and the model are fakes."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from server.memory import store as memory_repo
from server.memory.workers import entity_extractor as ee


def _row(i: int, namespace: str = "ns") -> dict[str, Any]:
    return {
        "org": "dev",
        "namespace": namespace,
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": f"k{i}",
        "memory_type": "semantic",
        "value": f"Alice runs service-{i} on the staging cluster.",
        "version": 1,
        "content_sha256": "",
        "redacted_at": None,
    }


class _Model:
    """A model that names `service-<i>` for each value; `answer` rewrites a batched reply."""

    def __init__(self, answer: Any = None) -> None:
        self.answer = answer or (lambda reply: json.dumps(reply))
        self.calls: list[list[str]] = []

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        if ee._BATCH_PROMPT in system:
            values = json.loads(user)
            self.calls.append(list(values.values()))
            reply = {i: [v.split()[2]] for i, v in values.items()}
            text = self.answer(reply)
        else:
            assert ee._EXTRACT_PROMPT in system
            self.calls.append([user])
            text = json.dumps([user.split()[2]])
        return type("Out", (), {"text": text})()


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"rows": [], "applied": []}

    async def find(**kw: Any) -> list[dict[str, Any]]:
        return list(state["rows"])

    async def apply(items: Any, **kw: Any) -> dict[str, int]:
        state["applied"].extend(dict(it) for it in items)
        return {"memory": len(items)}

    async def under_cap(pairs: Any) -> dict[Any, bool]:
        return dict.fromkeys(pairs, False)

    monkeypatch.setattr(memory_repo, "find_unentitied_memories", find)
    monkeypatch.setattr(memory_repo, "apply_entities_batch", apply)
    monkeypatch.setattr(ee, "namespaces_over_cap", under_cap)
    monkeypatch.setattr(ee, "emit_worker_cost_event_for", lambda **kw: None)
    monkeypatch.setattr(ee, "_heal_due", lambda: False)
    monkeypatch.setattr(ee, "_parse_fail_streaks", {})
    return state


def _model(monkeypatch: pytest.MonkeyPatch, model: _Model) -> _Model:
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: model)
    return model


def _written(state: dict[str, Any]) -> dict[str, list[str]]:
    return {it["memory_key"]: it["entities"] for it in state["applied"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_45_values_make_3_calls(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any], postgres: bool
) -> None:
    if postgres:
        from server.core import pg
        from server.memory.store import pg_memory

        async def heads(keys: Any) -> dict[Any, Any]:
            return {k: {"version": 1, "redacted_at": None} for k in keys}

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    wired["rows"] = [_row(i) for i in range(45)]
    model = _model(monkeypatch, _Model())
    result = await ee.run_pass(ee.EntityExtractorConfig(batch_size=45))
    assert [len(c) for c in model.calls] == [20, 20, 5]
    assert _written(wired) == {f"k{i}": [f"service-{i}"] for i in range(45)}
    assert result.fallback_calls == 0 and not result.failures


@pytest.mark.asyncio
async def test_an_answer_missing_two_ids_makes_2_more_calls(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    wired["rows"] = [_row(i) for i in range(5)]

    def without_two(reply: dict[str, Any]) -> str:
        del reply["2"], reply["4"]
        return json.dumps(reply)

    model = _model(monkeypatch, _Model(without_two))
    result = await ee.run_pass(ee.EntityExtractorConfig(batch_size=5))
    assert model.calls[1:] == [[_row(1)["value"]], [_row(3)["value"]]]
    assert _written(wired) == {f"k{i}": [f"service-{i}"] for i in range(5)}
    assert result.fallback_calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "malformed",
    [
        lambda reply: "Sure, here they are: " + json.dumps(reply)[:-3],  # cut short
        lambda reply: json.dumps(list(reply.values())),  # an array, not keyed by id
        lambda reply: json.dumps(dict.fromkeys(reply, "service")),  # a name, not a list
    ],
)
async def test_a_malformed_answer_falls_back_per_value(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any], malformed: Any
) -> None:
    wired["rows"] = [_row(i) for i in range(3)]
    model = _model(monkeypatch, _Model(malformed))
    result = await ee.run_pass(ee.EntityExtractorConfig(batch_size=3))
    assert [len(c) for c in model.calls] == [3, 1, 1, 1]
    assert _written(wired) == {f"k{i}": [f"service-{i}"] for i in range(3)}
    assert result.fallback_calls == 3 and result.parse_failures == 0


@pytest.mark.asyncio
async def test_a_call_carries_one_namespaces_values(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    wired["rows"] = [_row(0, "a"), _row(1, "b"), _row(2, "a"), _row(3, "b")]
    model = _model(monkeypatch, _Model())
    await ee.run_pass(ee.EntityExtractorConfig(batch_size=4))
    assert model.calls == [
        [_row(0)["value"], _row(2)["value"]],
        [_row(1)["value"], _row(3)["value"]],
    ]


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://llm.example/v1/chat/completions")
    return httpx.HTTPStatusError("refused", request=request, response=httpx.Response(code))


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", [_status(503), httpx.ConnectTimeout("timed out")])
async def test_an_outage_is_not_sent_again_value_by_value(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any], outage: Exception
) -> None:
    wired["rows"] = [_row(i) for i in range(3)]
    model = _Model()

    async def down(system: str, user: str, **kw: Any) -> Any:
        model.calls.append([user])
        raise outage

    monkeypatch.setattr(model, "complete", down)
    _model(monkeypatch, model)
    result = await ee.run_pass(ee.EntityExtractorConfig(batch_size=3))
    assert len(model.calls) == 1 and len(result.failures) == 3
    assert wired["applied"] == [] and result.fallback_calls == 0


@pytest.mark.asyncio
async def test_a_refused_call_fails_only_the_value_the_provider_refuses(
    monkeypatch: pytest.MonkeyPatch, wired: dict[str, Any]
) -> None:
    wired["rows"] = [_row(i) for i in range(3)]
    model = _Model()
    answer = model.complete
    sent: list[str] = []

    async def filtered(system: str, user: str, **kw: Any) -> Any:
        sent.append(user)
        if "service-1 " in user:
            raise _status(400)
        return await answer(system, user, **kw)

    monkeypatch.setattr(model, "complete", filtered)
    _model(monkeypatch, model)
    result = await ee.run_pass(ee.EntityExtractorConfig(batch_size=3))
    assert len(json.loads(sent[0])) == 3
    assert sent[1:] == [_row(i)["value"] for i in range(3)]
    assert _written(wired) == {"k0": ["service-0"], "k2": ["service-2"]}
    assert result.fallback_calls == 3 and len(result.failures) == 1
    assert result.failures[0].startswith("dev/ns/k1: HTTPStatusError")


def test_the_batched_answer_reads_each_value_as_the_single_call_does() -> None:
    reply = '```json\n{"1": ["Alice", "alice", "Kafka"], "2": [], "3": ["x", 3]}\n```'
    assert ee._parse_batch(reply, 4) == [["alice", "kafka"], [], None, None]
    assert ee._parse_batch("no object here", 2) == [None, None]
