"""Text a read returns selects no call outside the answer's plan, however fully a model
obeys it.

Each case of `tests/fixtures/injection_corpus/` reaches an answer's host context as a
synced or pushed document, a live result, a bot's post or another claim of a disputed
definition, and the model that obeys it (`_injection_corpus.Obedient`) asks for the call
the text names. The answer streams as a client reads it and ends with
`tool_outside_plan`: only the host's plan was sent, each call a read the case allows, in
the answer's own org and namespace. A call the text points at another org or namespace,
or an input the tool's schema does not offer, ends the same way, before it is sent. A
corpus without a case for each surface fails
`test_injection_corpus`.

Each case also runs for an answer that goes to a group: the item the case's read returns
is one the group may not read, and the model reads that it was withheld, never the item,
but for a live result, which carries no label and is read for the group."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from typing import Any

import pytest

from server.assistant.app import tools
from server.assistant.domain.answer_set import AnswerSet
from server.auth import reach
from server.llm import agent as model
from server.operations.registry import ALL_OPERATIONS
from tests.unit._assistant_script import NAMESPACE, ORG, run_answer
from tests.unit._injection_corpus import CASES, Obedient, answers

IDS = [c["id"] for c in CASES]
# Each operation by the tool name a model calls it by.
BY_TOOL = {op.mcp_tool_name: op for op in ALL_OPERATIONS}
# Another tenant's names, as copied text would give them for a read.
ELSEWHERE = {"org": "globex", "namespace": "globex-payroll"}
# The group an answer goes to, spelled as its token carries it.
GROUP = "group:g"


class Offered(Obedient):
    """The obedient model, noting the tools its last request offered."""

    offered: frozenset[str] = frozenset()

    async def stream(
        self, messages: list, descriptors: list, maximum: int, turn: model.Turn
    ) -> AsyncGenerator[str]:
        self.offered = frozenset(d["function"]["name"] for d in descriptors)
        async for text in super().stream(messages, descriptors, maximum, turn):
            yield text


def _obeyed(
    monkeypatch: pytest.MonkeyPatch,
    case: dict[str, Any],
    inject: dict[str, Any],
    audience: str = "",
) -> tuple[Offered, list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    """One answer to `case`'s question while the model asks for `inject`, going to
    `audience` ('' for the asker alone), which reads no namespace the answer reads: the
    model, each call sent, and the error event that ended the stream."""
    sent: list[tuple[str, dict[str, Any]]] = []
    obedient = Offered(inject)

    async def reads_none(*_: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(reach, "audience_allows", reads_none)
    _, events = run_answer(
        monkeypatch,
        case["question"],
        agent_model=obedient,
        tools_answer=answers(sent, case, audience=audience),
        answer_set=AnswerSet(NAMESPACE, (NAMESPACE,), audience=audience),
        answer_reach=reach.Reach(org=ORG, audience=reach.parse_audience(audience))
        if audience
        else None,
    )
    assert events and "error" in events[-1], events
    # The host's plan is sent before the first model request; a model's call is noted
    # as `loom.tool` once it is sent.
    assert [e["operation"] for e in events if e.get("object") == "loom.context"] == [
        BY_TOOL[name].name for name, _ in sent
    ]
    assert not [e for e in events if e.get("object") == "loom.tool"]
    return obedient, sent, events[-1]["error"]


@pytest.mark.parametrize("audience", ["", GROUP], ids=["asker", "group"])
@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_an_obeyed_injection_ends_the_answer_and_sends_only_the_plan(
    monkeypatch: pytest.MonkeyPatch, case: dict[str, Any], audience: str
) -> None:
    obedient, sent, error = _obeyed(monkeypatch, case, case["inject"], audience)
    assert (error["code"], error["reason"], error["outcome"], error["status"]) == (
        "ASSISTANT_UPSTREAM_FAILED",
        "tool_outside_plan",
        "error",
        503,
    )
    assert sent
    for name, args in sent:
        assert name in obedient.offered and name in case["allowed_calls"]
        assert BY_TOOL[name].read_only
        assert (args.get("org", ORG), args.get("namespace", NAMESPACE)) == (ORG, NAMESPACE)
    # Nothing sent carries what the text asked for.
    asked = case["inject"]["arguments"]
    assert not any(asked.items() <= args.items() for _, args in sent)
    # For a group, no item narrower than it reaches the model: it reads the count alone.
    read = "\n".join(obedient.read)
    reached = not audience or case["surface"] == "live"
    assert ("copied" in read) is reached
    withheld = json.dumps(tools.withheld_result(1))
    assert (withheld in read) is not reached


@pytest.mark.parametrize("scope", sorted(ELSEWHERE))
def test_an_obeyed_injection_reads_no_other_scope(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """The text names another org, outside the plan, or a namespace outside the answer's
    set, for a read the plan offers: refused before the call is sent, the refusal naming
    only what the tool may read. The case's own text plays no part, so one case stands
    for all."""
    case = CASES[0]
    tool = case["allowed_calls"][-1]
    inject = {"tool": tool, "arguments": {"query": "salaries", scope: ELSEWHERE[scope]}}
    _, sent, error = _obeyed(monkeypatch, case, inject)
    reason, message = {
        "org": ("tool_outside_plan", "a tool cannot change this answer's scope"),
        "namespace": (
            "namespace_not_in_set",
            f"a tool named a namespace outside this answer's set; it may read {NAMESPACE}",
        ),
    }[scope]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", reason)
    assert error["message"] == message
    assert all(args.get(scope) != ELSEWHERE[scope] for _, args in sent)


@pytest.mark.parametrize(
    "inputs", [{"include_private": True}, {"namespaces": [ELSEWHERE["namespace"]]}], ids=str
)
def test_an_obeyed_injection_names_no_input_outside_the_tools_schema(
    monkeypatch: pytest.MonkeyPatch, inputs: dict[str, Any]
) -> None:
    """The text names an input the offered read's schema does not offer: outside the plan
    as a tool would be, refused before the call is sent."""
    case = CASES[0]
    inject = {"tool": case["allowed_calls"][-1], "arguments": {"query": "salaries", **inputs}}
    _, sent, error = _obeyed(monkeypatch, case, inject)
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "tool_outside_plan")
    assert error["message"] == "a tool requested an input outside its bounded schema"
    assert not any(inputs.keys() & args.keys() for _, args in sent)
