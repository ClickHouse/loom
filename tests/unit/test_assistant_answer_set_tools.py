"""The tools of an answer over several namespaces: a member read may name any namespace of
the answer's set, the document search reads the whole set in one call, and every other
read stays in the home namespace. A call naming any other namespace is refused before it
is sent, and the refusal names only what its tool may read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.assistant.app import tools
from server.assistant.domain.answer_set import AnswerSet
from server.core.errors import AssistantUpstreamError
from server.settings import settings
from tests.unit._assistant_script import Turn, run_answer
from tests.unit.test_assistant_citation_fields import CITED, HIT
from tests.unit.test_native_assistant import offline as offline  # the fixture

HOME, PUBLIC, RESTRICTED = "acme-handbook", "docs-public", "docs-restricted"
MEMBERS = (HOME, PUBLIC)


def _call(tool: tools.Tools, name: str, arguments: dict[str, Any]) -> None:
    asyncio.run(tool.call(name, arguments, origin="model_tool"))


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


@pytest.mark.parametrize(("members", "sent"), [(MEMBERS, [PUBLIC]), ((HOME,), None)])
def test_the_document_search_reads_the_whole_set_in_one_call(
    offline: list, members: tuple[str, ...], sent: list[str] | None
) -> None:
    _call(tools.Tools("acme", HOME, "t", "r", members), "loom_knowledge_search", {"query": "x"})
    ((_, args),) = offline
    assert (args["namespace"], args.get("namespaces")) == (HOME, sent)


def test_the_search_reads_the_set_whatever_namespaces_the_model_names(offline: list) -> None:
    sent = {"query": "x", "namespaces": [RESTRICTED]}
    _call(tools.Tools("acme", HOME, "t", "r", MEMBERS), "loom_knowledge_search", sent)
    assert offline[0][1]["namespaces"] == [PUBLIC]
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
        return {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in listed}

    over_set = offered(*MEMBERS)
    for member_read in ("loom_fetch", "loom_insights_query"):
        assert over_set[member_read]["namespace"]["enum"] == list(MEMBERS)
        assert over_set[member_read]["namespace"]["default"] == HOME
    for home_read in ("loom_knowledge_search", "loom_memory_search"):
        assert not {"namespace", "namespaces"} & set(over_set[home_read])
    # An answer over its home namespace alone: the same schemas, none taking a namespace.
    assert offered(HOME) == offered()
    assert all("namespace" not in props for props in offered(HOME).values())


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
    assert searched and all(a["namespaces"] == [PUBLIC] for a in searched)
    event = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    assert [(c["verified"], c["namespace"]) for c in event["citations"]] == [
        (True, HOME),
        (True, PUBLIC),
    ]
    assert (event["namespaces_read"], event["namespaces_unread_count"]) == ([HOME, PUBLIC], 1)
    assert "audience" not in event and answer.support == "supported"
