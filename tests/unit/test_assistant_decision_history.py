"""An answer's decision history: the verified citations of one decision's versions, in the
order they were said, each with the line every client shows. Two citations name one
decision when they cite one memory key, or keys a decision link of the answer's own
`memory.chain` reads joins."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.assistant.api.models import (
    AssistantAskOutput,
    AssistantCitation,
    CitationDecision,
    DecisionHistory,
)
from server.assistant.app import agent, runtime
from server.assistant.app.tools import Receipt
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.decision_citations import citation_line
from server.assistant.domain.decision_history import (
    HISTORY_GROUPS_MAX,
    HISTORY_VERSIONS_MAX,
    CitedVersion,
    VersionState,
    history_groups,
    version_line,
)
from tests.unit import _decision_reads as decision_reads

HOME = "acme-handbook"
LINES = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "decision_lines.json").read_text(encoding="utf-8")
)


def _cited(
    number: int, key: str, version: int, said_at: str, state: VersionState = ""
) -> CitedVersion:
    return CitedVersion(number, key, HOME, str(version), said_at, state, f"Decision {version}")


def _order(group: tuple[CitedVersion, ...]) -> list[tuple[int, str]]:
    return [(c.number, c.version) for c in group]


def test_three_versions_cited_out_of_order_read_in_the_order_they_were_said() -> None:
    cited = [
        _cited(1, "decision:k", 3, "2026-03-12T09:00:00Z", "current"),
        _cited(2, "decision:k", 1, "2026-03-02T09:00:00Z", "superseded"),
        _cited(3, "decision:k", 2, "2026-03-06T09:00:00Z", "superseded"),
    ]
    (group,) = history_groups(cited, [])
    assert _order(group) == [(2, "1"), (3, "2"), (1, "3")]
    assert [version_line(i, c.state, c.line) for i, c in enumerate(group, 1)] == [
        "Version 1, superseded: Decision 1",
        "Version 2, superseded: Decision 2",
        "Version 3, current: Decision 3",
    ]
    # A version whose read states no state names none.
    assert version_line(2, "", "Decision 2") == "Version 2: Decision 2"


def test_only_a_decision_link_joins_two_keys() -> None:
    cited = [
        _cited(1, "decision:a", 1, "2026-03-02T09:00:00Z"),
        _cited(2, "decision:b", 1, "2026-03-06T09:00:00Z"),
    ]
    assert history_groups(cited, []) == []
    (group,) = history_groups(cited, [("decision:b", "decision:a")])
    assert _order(group) == [(1, "1"), (2, "1")]
    # A link to a key the answer does not cite joins nothing.
    assert history_groups(cited, [("decision:b", "decision:z")]) == []


def test_a_version_cited_alone_or_twice_is_no_history() -> None:
    once = _cited(1, "decision:k", 1, "2026-03-02T09:00:00Z")
    assert history_groups([once], []) == []
    assert history_groups([once, once._replace(number=2)], []) == []
    # A version cited twice keeps its first citation.
    later = _cited(2, "decision:k", 2, "2026-03-06T09:00:00Z")
    (group,) = history_groups([once, later, once._replace(number=3)], [])
    assert _order(group) == [(1, "1"), (2, "2")]


def test_a_revision_in_another_namespace_under_the_same_key_is_a_version_of_its_own() -> None:
    company = _cited(1, "decision:k", 1, "2026-03-02T09:00:00Z")
    team = company._replace(number=2, namespace="acme-ops", said_at="2026-03-06T09:00:00Z")
    (group,) = history_groups([company, team, company._replace(number=3)], [])
    assert [(c.number, c.namespace) for c in group] == [(1, HOME), (2, "acme-ops")]


def test_a_said_time_that_is_no_time_sorts_last_and_equal_times_sort_by_version() -> None:
    cited = [
        _cited(1, "decision:k", 1, "soon"),
        _cited(2, "decision:k", 3, "2026-03-06T09:00:00Z"),
        _cited(3, "decision:k", 2, "2026-03-06T09:00:00+00:00"),
        _cited(4, "decision:k", 4, ""),
    ]
    (group,) = history_groups(cited, [])
    assert _order(group) == [(3, "2"), (2, "3"), (1, "1"), (4, "4")]


def test_the_histories_and_their_versions_are_cut_to_the_wire_bounds() -> None:
    pairs = [
        _cited(n, f"decision:{n // 2}", n % 2 + 1, f"2026-03-0{n % 2 + 1}T09:00:00Z")
        for n in range(2, 2 * (HISTORY_GROUPS_MAX + 1) + 2)
    ]
    groups = history_groups(pairs, [])
    assert len(groups) == HISTORY_GROUPS_MAX
    assert groups[0][0].memory_key == "decision:1"
    # The versions kept are the first said, whatever order they were cited in.
    many = [
        _cited(n, "decision:k", n, f"2026-03-01T09:{59 - n:02d}:00Z")
        for n in range(1, HISTORY_VERSIONS_MAX + 2)
    ]
    (group,) = history_groups(many, [])
    assert len(group) == HISTORY_VERSIONS_MAX
    assert group[0].number == HISTORY_VERSIONS_MAX + 1
    assert 1 not in {c.number for c in group}
    answer = _answer([_citation(c.memory_key, c.version, c.said_at) for c in many + pairs])
    histories = runtime._decision_history(answer)
    output = AssistantAskOutput(decision_history=histories).model_dump(mode="json")
    assert len(output["decision_history"]) == HISTORY_GROUPS_MAX
    assert len(output["decision_history"][0]["versions"]) == HISTORY_VERSIONS_MAX


@pytest.mark.parametrize("case", LINES["citations"], ids=lambda case: case["id"])
def test_each_decision_line_is_the_one_every_client_shows(case: dict[str, Any]) -> None:
    decision = CitationDecision(**case["decision"]).model_dump()
    assert decision == case["decision"]
    assert citation_line(decision) == decision["line"]


def _citation(
    key: str,
    version: str,
    said_at: str,
    *,
    decision: dict[str, Any] | None = None,
    namespace: str = HOME,
    verified: bool = True,
) -> AssistantCitation:
    fields = decision or {"origin": "meeting", "said_at": said_at, "line": f"Decision {version}"}
    return AssistantCitation(
        kind="memory",
        text=f"[memory:{key}@v{version}]",
        verified=verified,
        ref=key,
        namespace=namespace,
        decision=CitationDecision(**{**fields, "version": version}),
    )


def _answer(
    citations: list[AssistantCitation], receipts: list[Receipt] | None = None
) -> runtime.Answer:
    state = agent.State(receipts=receipts or [])
    return runtime.Answer(AnswerSet(HOME, (HOME,)), citations=citations, state=state)


def test_an_answer_gives_the_history_every_client_shows() -> None:
    citations = [
        _citation(c["memory_key"], c["decision"]["version"], "", decision=c["decision"])
        for c in LINES["history_citations"]
    ]
    (history,) = runtime._decision_history(_answer(citations))
    assert history.model_dump() == LINES["history"]
    assert DecisionHistory(**LINES["history"]) == history


def _chain(relation: str) -> Receipt:
    edge = {"from_key": "decision:b", "to_key": "decision:a", "relation": relation}
    result = decision_reads.chain("decision:a", edges=[edge], linked=[("decision:b", "")])
    arguments = {"namespace": HOME, "memory_key": "decision:a", "direction": "both"}
    return Receipt("memory.chain", arguments, result, "model_tool", 1)


def test_an_answer_joins_two_keys_by_the_decision_links_its_chain_read() -> None:
    citations = [
        _citation("decision:b", "1", "2026-03-06T09:00:00Z", namespace="acme-ops"),
        _citation("decision:a", "4", "2026-03-02T09:00:00Z"),
        _citation("note:1", "2", "2026-03-01T09:00:00Z"),
    ]
    (history,) = runtime._decision_history(_answer(citations, [_chain("revises")]))
    assert [(v.citation, v.memory_key, v.namespace) for v in history.versions] == [
        (2, "decision:a", HOME),
        (1, "decision:b", "acme-ops"),
    ]
    assert history.versions[0].line == "Version 1: Decision 4"
    # A link that is no decision relation joins nothing, nor does a link no chain read.
    assert runtime._decision_history(_answer(citations, [_chain("caused")])) == []
    assert runtime._decision_history(_answer(citations)) == []


def test_an_unverified_citation_or_one_with_no_decision_is_in_no_history() -> None:
    verified = _citation("decision:k", "2", "2026-03-06T09:00:00Z")
    unverified = _citation("decision:k", "1", "2026-03-02T09:00:00Z", verified=False)
    plain = verified.model_copy(update={"decision": None, "text": "[memory:decision:k@v1]"})
    for other in (unverified, plain):
        assert runtime._decision_history(_answer([verified, other])) == []
