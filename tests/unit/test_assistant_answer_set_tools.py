"""The tools of an answer over several namespaces: a member read may name any namespace of
the answer's set, the document search reads the whole set in one call, and every other
read stays in the home namespace. A call naming any other namespace is refused before it
is sent, and the refusal names only what its tool may read. An answer for an audience
offers and plans only the reads that audience's gate serves."""

from __future__ import annotations

import asyncio
import contextvars
from typing import Any

import pytest

from server.assistant.app import tools
from server.assistant.domain import context
from server.assistant.domain.answer_set import AnswerSet
from server.auth import reach
from server.core.errors import AssistantUpstreamError, AuthInsufficientError
from server.operations.base import Operation
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import assistant_ops
from server.settings import settings
from server.transport import gates
from tests.unit._assistant_script import Turn, run_answer, tool_call
from tests.unit.test_assistant_authorization import _caller
from tests.unit.test_assistant_citation_fields import CITED, HIT
from tests.unit.test_native_assistant import offline as offline  # the fixture

HOME, PUBLIC, RESTRICTED = "acme-handbook", "docs-public", "docs-restricted"
MEMBERS = (HOME, PUBLIC)


def _call(tool: tools.Tools, name: str, arguments: dict[str, Any]) -> None:
    asyncio.run(tool_call(tool, name, arguments, origin="model_tool"))


def test_a_member_read_names_any_namespace_of_the_set_and_home_when_it_names_none(
    offline: list,
) -> None:
    tool = tools.Tools("acme", HOME, "t", "r", MEMBERS)
    _call(tool, "loom_fetch", {"source_uri": "kb://refunds.md", "namespace": PUBLIC})
    _call(tool, "loom_fetch", {"source_uri": "kb://shipping.md"})
    assert [args["namespace"] for _, args in offline] == [PUBLIC, HOME]


@pytest.mark.parametrize(
    ("name", "arguments", "readable"),
    [
        ("loom_fetch", {"source_uri": "kb://refunds.md", "namespace": RESTRICTED}, MEMBERS),
        ("loom_memory_search", {"query": "refunds", "namespace": PUBLIC}, (HOME,)),
        ("loom_knowledge_search", {"query": "refunds", "namespace": PUBLIC}, (HOME,)),
    ],
)
def test_a_call_outside_what_its_tool_reads_is_refused_unsent_naming_only_that(
    offline: list, name: str, arguments: dict[str, Any], readable: tuple[str, ...]
) -> None:
    tool = tools.Tools("acme", HOME, "t", "r", MEMBERS)
    with pytest.raises(AssistantUpstreamError) as refused:
        _call(tool, name, arguments)
    assert refused.value.extra["reason"] == "namespace_not_in_set"
    message = str(refused.value)
    assert message.endswith(", ".join(readable)) and arguments["namespace"] not in message
    assert offline == [] and tool.receipts == []


@pytest.mark.parametrize(("members", "sent"), [(MEMBERS, list(MEMBERS)), ((HOME,), None)])
def test_the_document_search_reads_the_whole_set_in_one_call(
    offline: list, members: tuple[str, ...], sent: list[str] | None
) -> None:
    _call(tools.Tools("acme", HOME, "t", "r", members), "loom_knowledge_search", {"query": "x"})
    ((_, args),) = offline
    assert (args["namespace"], args.get("namespaces")) == (HOME, sent)


def test_the_search_reads_the_set_whatever_namespaces_the_model_names(offline: list) -> None:
    sent = {"query": "x", "namespaces": [RESTRICTED]}
    _call(tools.Tools("acme", HOME, "t", "r", MEMBERS), "loom_knowledge_search", sent)
    assert offline[0][1]["namespaces"] == list(MEMBERS)
    # One namespace: the search takes no list.
    with pytest.raises(AssistantUpstreamError, match="bounded schema"):
        _call(tools.Tools("acme", HOME, "t", "r"), "loom_knowledge_search", sent)


def test_only_a_member_read_of_a_set_offers_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    names = {"knowledge.get", "insights.query", "knowledge.search", "memory.search"}

    def offered(*members: str) -> dict[str, dict[str, Any]]:
        listed = tools.Tools("acme", HOME, "t", "r", members).descriptors(names)
        return {t["function"]["name"]: t["function"]["parameters"] for t in listed}

    over_set = offered(*MEMBERS)
    for member_read in ("loom_fetch", "loom_insights_query"):
        assert over_set[member_read]["properties"]["namespace"]["enum"] == list(MEMBERS)
        assert over_set[member_read]["properties"]["namespace"]["default"] == HOME
        # The op's input requires it, but a call that names none reads home.
        assert "namespace" not in over_set[member_read]["required"]
    assert over_set["loom_insights_query"]["required"] == ["sql"]
    for home_read in ("loom_knowledge_search", "loom_memory_search"):
        assert not {"namespace", "namespaces"} & set(over_set[home_read]["properties"])
    # An answer over its home namespace alone: the same schemas, none taking a namespace.
    assert offered(HOME) == offered()
    assert all("namespace" not in schema["properties"] for schema in offered(HOME).values())


def test_the_set_s_search_and_member_reads_tell_the_model_what_they_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over a set, the search says it reads every namespace of it and a member read that
    it reads the one its `namespace` names; over the home namespace alone, and for every
    other tool, the sentence is the one-namespace one."""
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    names = {"knowledge.get", "insights.query", "knowledge.search", "memory.search"}

    def told(*members: str) -> dict[str, str]:
        listed = tools.Tools("acme", HOME, "t", "r", members).descriptors(names)
        return {t["function"]["name"]: t["function"]["description"] for t in listed}

    alone, over_set = told(HOME), told(*MEMBERS)
    assert alone == {OPERATIONS_BY_NAME[n].mcp_tool_name: context.DESCRIPTIONS[n] for n in names}
    assert over_set["loom_knowledge_search"].startswith(
        "Search the documents of every namespace this answer reads"
    )
    assert "`namespace` its hit names" in over_set["loom_fetch"]
    assert "this answer's set that `namespace` names" in over_set["loom_insights_query"]
    assert over_set["loom_memory_search"] == alone["loom_memory_search"]
    assert "this namespace" not in over_set["loom_knowledge_search"]


def test_an_answer_cites_documents_of_two_namespaces_and_echoes_what_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refunds = {**HIT, "source_uri": "kb://refunds.md", "section": "Policy", "namespace": PUBLIC}
    searched: list[dict[str, Any]] = []

    def tools_answer(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name != "loom_knowledge_search":
            return {"results": []}
        searched.append(arguments)
        return {"results": [{**HIT, "namespace": HOME}, refunds]}

    text = f"Deploys freeze on Fridays {CITED}; refunds take a week [doc:kb://refunds.md § Policy]."
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze and how long do refunds take?",
        turns=[Turn(text)],
        tools_answer=tools_answer,
        answer_set=AnswerSet(HOME, MEMBERS, unread_count=1),
    )
    assert searched and all(a["namespaces"] == list(MEMBERS) for a in searched)
    event = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    assert [(c["verified"], c["namespace"]) for c in event["citations"]] == [
        (True, HOME),
        (True, PUBLIC),
    ]
    assert (event["namespaces_read"], event["namespaces_unread_count"]) == ([HOME, PUBLIC], 1)
    assert "audience" not in event and answer.support == "supported"


GROUP = reach.Reach(org="acme", audience=reach.Audience("group", name="g", sent="group:g"))


def _served_for_the_audience(op: Operation, **arguments: Any) -> bool:
    """Whether the op gate serves a call of `op` naming `arguments` under a token bound to
    `group:g`: an op whose answer holds no content reads for the caller alone
    (`gates.audience`)."""
    if not op.returns_content:
        return True

    def gate() -> bool:
        with reach.bound(GROUP):
            try:
                gates.read_scope(op, _caller(), op.input_model.model_construct(**arguments))
            except AuthInsufficientError:
                return False
        return True

    # In a context of its own: the gate binds the read scope it resolved.
    return contextvars.copy_context().run(gate)


def test_an_answer_for_an_audience_offers_exactly_the_tools_its_gate_serves(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)

    def answer_tools(**kw: Any) -> tools.Tools:
        return tools.Tools("acme", HOME, "t", "r", MEMBERS, **kw)

    served = {op.mcp_tool_name for op in assistant_ops() if _served_for_the_audience(op)}
    assert set(answer_tools(destination=GROUP.audience).operations) == served
    refused = set(answer_tools().operations) - served
    assert {"loom_insights_query", "loom_namespace_summary", "loom_facts_traverse"} <= refused
    # The set's member read and its search stay offered; a refused member read does not.
    names = {"knowledge.get", "knowledge.search", "insights.query", "namespace.worklist"}
    listed = answer_tools(destination=GROUP.audience).descriptors(names)
    assert {t["function"]["name"] for t in listed} == {"loom_fetch", "loom_knowledge_search"}
    # A refused tool is one the answer cannot call: refused unsent.
    tool = answer_tools(destination=GROUP.audience)
    with pytest.raises(AssistantUpstreamError) as unknown:
        _call(tool, "loom_insights_query", {"sql": "SELECT 1", "namespace": PUBLIC})
    assert unknown.value.extra["reason"] == "tool_outside_plan" and offline == []
    # A tool offers `user_id`, a user's rows, exactly where the gate serves a call naming
    # it; a call naming it elsewhere is refused unsent.
    every = set(context.DESCRIPTIONS)

    def user_inputs(tool: tools.Tools) -> dict[str, bool]:
        listed = {
            t["function"]["name"]: t["function"]["parameters"] for t in tool.descriptors(every)
        }
        return {
            op.name: "user_id" in listed[op.mcp_tool_name]["properties"]
            for op in assistant_ops()
            if op.mcp_tool_name in listed and "user_id" in op.input_model.model_fields
        }

    offered = user_inputs(tool)
    assert offered == {
        name: _served_for_the_audience(OPERATIONS_BY_NAME[name], user_id="dana") for name in offered
    }
    assert offered["memory.search"] is False and user_inputs(answer_tools())["memory.search"]
    with pytest.raises(AssistantUpstreamError) as by_a_user:
        _call(tool, "loom_memory_search", {"query": "refunds", "user_id": "dana"})
    assert by_a_user.value.extra["reason"] == "tool_outside_plan" and offline == []


@pytest.mark.parametrize(
    ("audience", "planned"), [("", ["loom_namespace_worklist"]), ("group:g", [])]
)
def test_an_answer_for_an_audience_plans_no_read_its_gate_refuses(
    monkeypatch: pytest.MonkeyPatch, audience: str, planned: list[str]
) -> None:
    """A question about what waits plans the worklist, which an audience's gate refuses:
    the answer for an audience reads on without it rather than ending."""
    called: list[str] = []

    def tools_answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        called.append(name)
        return {"rows": [], "kinds": []}

    answer, events = run_answer(
        monkeypatch,
        "What is waiting for review?",
        turns=["Nothing waits for a decision."],
        tools_answer=tools_answer,
        answer_set=AnswerSet(HOME, (HOME,), audience=audience),
        answer_reach=GROUP if audience else None,
    )
    assert called == planned
    assert "".join(answer.text) == "Nothing waits for a decision.", events
