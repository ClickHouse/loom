"""What an answer for an audience narrower than its asker tells the asker of the namespaces
it named that the asker reads and the audience does not, its cut (`runtime._audience_cut`):
the gate's audience step and then the whole gate for the asker alone decide the cut when
the answer opens, the answer's token never reads it, and each tool call counts the
candidates of it that rank onto its page apart from its result
(`coverage_tally.AnswerCut`), and the rows of the set its label check left out for a
label naming the cut. Only the answer's coverage then counts them under
`withheld.audience` and `withheld.label`, or reads its live leg skipped or partly
searched for the audience when the cut holds a live source, so `asker_note` tells the
asker alone; the
text, the citations, every tool result the model reads and the rest of the coverage stay
as they are without the cut.

A defect these fail on: a cut name in the answer's token or set, a name the gate could
not check, refused, refused for a default label the asker cannot read, or the audience
reads counted as cut, a live source that is not ready counted, a count that reaches a tool
result the model reads, an answer whose cut matched nothing or holds nothing telling the
asker, a matched cut, a row labelled with it or a live source in it the asker is not told of, a `live: false`
answer told of a live source, or the threaded answer changed by the cut."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Collection
from typing import Any
from unittest.mock import AsyncMock

import pytest
from loom import WITHHELD_FOR_AUDIENCE
from loom.audience import asker_note

from server.assistant.api.models import AskOptions
from server.assistant.app import runtime
from server.assistant.domain.answer_set import AnswerSet
from server.auth import authz, namespace_labels, reach, working
from server.auth.answer_tokens import ANSWER_JTI_PREFIX
from server.core import grant_cache, request_work
from server.core.read_envelope import ABSENCE_SENTENCE, LegCoverage, present_coverage
from server.knowledge.app import coverage_tally
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer
from tests.unit.test_assistant_authorization import NS, ORG, _caller
from tests.unit.test_assistant_authorization import world as world  # the fixture
from tests.unit.test_assistant_citation_fields import CITED, HIT

FINANCE, PUBLIC, LEDGER = "finance", "docs-public", "ledger"
GROUP = reach.Reach(
    org=ORG, audience=reach.Audience("group", name="g", sent="group:g"), recorded=True
)
# The asker reads these; the group reads `NS` and `PUBLIC` alone.
ASKER_READS = {NS, PUBLIC, FINANCE, LEDGER}
GROUP_READS = frozenset({NS, PUBLIC})
SEARCH = "loom_knowledge_search"
# The label step of the gate, which the `gate` fixture admits every namespace through.
FILTER_REACH = namespace_labels.filter_reach
ANSWER = f"Deploys freeze from Friday noon {CITED}."


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole gate but its stores: the asker's own check admits `ASKER_READS` (a name
    ending `-unverified` cannot be checked), and the group reads `GROUP_READS`."""

    async def own(_auth: Any, _role: Any, org: str, namespace: str, **_: Any) -> None:
        if namespace.endswith("-unverified"):
            unread = PermissionError("the grant could not be read")
            unread.unverified = True  # type: ignore[attr-defined]  # as `marks_unverified` marks it
            raise unread
        if namespace not in ASKER_READS:
            raise PermissionError(f"cannot access {org}/{namespace}")

    async def group_reads(_org: str, _audience: reach.Audience) -> frozenset[str]:
        return GROUP_READS

    monkeypatch.setattr(authz, "_check_caller", own)
    monkeypatch.setattr(working, "working_admits", AsyncMock(return_value=False))
    monkeypatch.setattr(working, "audience_spares", AsyncMock(return_value=False))
    monkeypatch.setattr(namespace_labels, "filter_reach", AsyncMock(return_value=None))
    monkeypatch.setattr(reach, "_namespaces", group_reads)


def _opened(
    monkeypatch: pytest.MonkeyPatch, declared: list[str], live: list[Any] | None = None
) -> tuple[runtime.Ticket, list[str]]:
    """The ticket of an answer alice asks for the group over `declared`, and the token id
    its answer token was minted with; `live`: the live registrations of the cut, or None
    when they cannot be read."""
    jtis: list[str] = []
    real = runtime.answer_token

    async def answer_token(*args: Any, **kw: Any) -> Any:
        jtis.append(kw["jti"])
        return await real(*args, **kw)

    async def rows(_org: str, namespaces: Any) -> list[Any]:
        if live is None:
            raise ConnectionError("the registrations are down")
        return [r for r in live if r.namespace in namespaces]

    monkeypatch.setattr(runtime, "answer_token", answer_token)
    monkeypatch.setattr(runtime.registrations, "rows", rows)

    async def run() -> runtime.Ticket:
        request_work.begin()
        with reach.bound(GROUP):
            ticket = await runtime.open_answer(
                _caller(), ORG, NS, declared=declared, answer_reach=GROUP
            )
        ticket.release()
        return ticket

    return asyncio.run(run()), jtis


@dataclasses.dataclass
class _Registration:
    namespace: str
    active_spec: str
    check_state: str = "ready"


def test_the_names_the_audience_cut_are_held_apart_from_the_set_and_its_token(
    world: Any, gate: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`finance` the asker reads and the group does not is the cut; a name the asker
    cannot read, one whose check could not run and one the group reads are not. Fails
    when the token reads a cut name, a name is counted twice, or the cut is held for
    another token than the answer's."""
    declared = [FINANCE, PUBLIC, "docs-restricted", "docs-unverified"]
    ticket, [jti] = _opened(monkeypatch, declared, live=[])
    assert ticket.answer_set == AnswerSet(NS, (NS, PUBLIC), 3, "group:g")
    assert world.minted.namespaces == [NS, PUBLIC]
    cut = ticket.audience_cut
    assert cut is not None and (cut.org, cut.names, cut.found) == (ORG, (FINANCE,), set())
    assert cut.token_id == jti and jti.startswith(ANSWER_JTI_PREFIX)
    assert not ticket.cut_live


@pytest.mark.parametrize(
    ("declared", "live"),
    [([PUBLIC], []), ([PUBLIC, "docs-unverified", "docs-restricted"], [])],
    ids=["the group reads every name", "every other name is unread"],
)
def test_an_answer_whose_audience_cut_nothing_the_asker_reads_holds_no_cut(
    world: Any,
    gate: None,
    monkeypatch: pytest.MonkeyPatch,
    declared: list[str],
    live: list[Any],
) -> None:
    ticket, _ = _opened(monkeypatch, declared, live=live)
    assert ticket.audience_cut is None and not ticket.cut_live


def test_a_name_refused_for_a_default_label_the_asker_cannot_read_is_not_cut(
    world: Any, gate: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ledger`, which the asker's grants admit, carries a default label naming `hr`, which
    the asker cannot read. The gate's audience step notes it withheld for the group
    before its label step runs, so only the whole gate, checked again for the asker alone,
    refuses it: it is no namespace the asker reads, and the answer counts nothing of it.
    Fails when a name noted withheld is cut without that check."""

    async def load(_org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of([{"namespace": LEDGER, "default_label": ["hr"]}])

    async def claims_reach(_auth: Any, _org: str, namespace: str, *_: Any) -> bool:
        return namespace in ASKER_READS

    monkeypatch.setattr(namespace_labels, "filter_reach", FILTER_REACH)
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    grant_cache.clear()
    try:
        ticket, _ = _opened(monkeypatch, [LEDGER, FINANCE, PUBLIC], live=[])
    finally:
        grant_cache.clear()
    assert ticket.answer_set == AnswerSet(NS, (NS, PUBLIC), 2, "group:g")
    assert ticket.audience_cut is not None and ticket.audience_cut.names == (FINANCE,)


def test_an_audience_whose_reach_cannot_be_read_cuts_nothing_and_refuses(
    world: Any, gate: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An audience whose reach cannot be read decides no cut: the answer is refused
    before any token is minted, as for an answer with no names."""

    async def unread(_org: str, _audience: reach.Audience) -> frozenset[str]:
        raise ConnectionError("the directory is down")

    monkeypatch.setattr(reach, "_namespaces", unread)
    with pytest.raises(ConnectionError):
        _opened(monkeypatch, [FINANCE, PUBLIC], live=[])
    assert "minted" not in world.delegated and runtime._running == {}


@pytest.mark.parametrize(
    ("live", "cut_live"),
    [
        ([_Registration(FINANCE, "spec-1")], True),
        ([_Registration(FINANCE, "")], False),
        ([_Registration(FINANCE, "spec-1", "pending")], False),
        ([_Registration(FINANCE, "spec-1", "refused")], False),
        ([_Registration(PUBLIC, "spec-1")], False),
        (None, False),
    ],
    ids=["approved", "no approved spec", "pending", "refused", "outside the cut", "unreadable"],
)
def test_the_cut_holds_a_live_source_only_where_a_ready_one_with_an_approved_spec_is_read(
    world: Any,
    gate: None,
    monkeypatch: pytest.MonkeyPatch,
    live: list[Any] | None,
    cut_live: bool,
) -> None:
    ticket, _ = _opened(monkeypatch, [FINANCE, PUBLIC], live=live)
    assert ticket.audience_cut is not None and ticket.audience_cut.names == (FINANCE,)
    assert ticket.cut_live is cut_live


# ---- the answer


def _ticket(cut: tuple[str, ...], *, live: bool = False) -> runtime.Ticket:
    """An admitted answer for the group over `NS`, which left `cut` out for it."""
    read = AnswerSet(NS, (NS,), len(cut), "group:g")
    held = coverage_tally.AnswerCut(ORG, "ans-1", cut) if cut else None
    return runtime.Ticket(
        ORG,
        NS,
        "answer-token",
        1,
        "viewer",
        read,
        reader_digest="reader",
        answer_reach=GROUP,
        audience_cut=held,
        cut_live=live,
    )


def _searched(
    matched: Collection[tuple[str, str]], labelled: Collection[tuple[str, str]] = ()
) -> Any:
    """Each document search answers one hit of `NS` read for the group, with its
    documents leg searched, and hands over `matched`, candidates of the answer's cut its
    read ranked beside a page shorter than `top_k`, and `labelled`, rows of `NS`'s shadow
    left out for a label naming a namespace of the cut, as a read made with the answer's
    token does (`coverage_tally.rank_withheld` with `carried`); any other read answers
    nothing."""

    def answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        if name != SEARCH:
            return {"results": [], "audience": "group:g"}
        held = [(address, -0.5) for address in matched]
        coverage_tally.rank_withheld("semantic", [NS], held, [-0.1], 2, carried=True)
        rows = [(address, -0.5) for address in labelled]
        coverage_tally.rank_withheld(
            "semantic", [NS], rows, [-0.1], 2, reason="label", carried=True
        )
        leg = LegCoverage(leg="knowledge", state="searched", hits=1)
        block = present_coverage([leg], empty=False, view="summary", narrowed=True)
        return {
            "results": [{**HIT, "namespace": NS}],
            "coverage": block.model_dump(mode="json"),
            "audience": "group:g",
        }

    return answer


def _answered(
    monkeypatch: pytest.MonkeyPatch,
    ticket: runtime.Ticket,
    matched: Collection[tuple[str, str]] = (),
    live: bool | None = None,
    labelled: Collection[tuple[str, str]] = (),
) -> tuple[runtime.Answer, ScriptedModel]:
    scripted = ScriptedModel([Turn(calls=[(SEARCH, {"query": "deploy freeze"})]), ANSWER])
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        agent_model=scripted,
        tools_answer=_searched(matched, labelled),
        ticket=ticket,
        # A citation the model's reads do not hold plays no correction turn.
        options=AskOptions(citation_retry=False, live=live),
    )
    assert "".join(answer.text) == ANSWER, events
    return answer, scripted


def _coverage(answer: runtime.Answer) -> dict[str, Any]:
    assert answer.coverage is not None
    return answer.coverage.model_dump(mode="json")


def _thread(answer: runtime.Answer, scripted: ScriptedModel) -> Any:
    """What the cut must leave as it is: the text, the citations, every tool result the
    model read, and the coverage's legs, sources and every other part but what follows
    from a count withheld (`withheld`, `complete` and the summary's absence sentence)."""
    read = [m["content"] for request in scripted.requests for m in request if m["role"] == "tool"]
    rest = {
        k: v for k, v in _coverage(answer).items() if k not in ("withheld", "complete", "summary")
    }
    return answer.text, [c.model_dump(mode="json") for c in answer.citations], read, rest


def test_a_matched_candidate_of_the_cut_tells_the_asker_alone_and_changes_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the cut's count reaches a tool result the model reads, the text, the
    citations or the coverage's summary, or the asker is not told."""
    before, before_model = _answered(monkeypatch, _ticket(()))
    ticket = _ticket((FINANCE,))
    after, after_model = _answered(monkeypatch, ticket, {(FINANCE, "kb://budget.md")})
    assert ticket.audience_cut is not None and ticket.audience_cut.found == {
        (FINANCE, "kb://budget.md")
    }
    assert asker_note({"coverage": _coverage(before)}) is None
    assert asker_note({"coverage": _coverage(after)}) == WITHHELD_FOR_AUDIENCE
    assert _thread(after, after_model) == _thread(before, before_model)
    # The count makes the read incomplete for the asker, and the summary says only that
    # an empty result is no evidence of absence: no count, reason or name.
    was, now = _coverage(before), _coverage(after)
    assert (was["complete"], was.get("withheld") or {}) == (True, {})
    assert (now["complete"], now["withheld"]) == (False, {"audience": 1})
    assert now["summary"] == f"{was['summary']} {ABSENCE_SENTENCE}"
    assert FINANCE not in json.dumps(after_model.requests) + json.dumps(now)


def test_a_cut_whose_candidates_matched_nothing_tells_the_asker_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace the audience cut whose reads ranked nothing onto a page is no evidence
    left out: the answer reads as one with no cut."""
    before, before_model = _answered(monkeypatch, _ticket(()))
    after, after_model = _answered(monkeypatch, _ticket((FINANCE,)))
    assert asker_note({"coverage": _coverage(after)}) is None
    assert _coverage(after) == _coverage(before)
    assert _thread(after, after_model) == _thread(before, before_model)


def test_a_count_of_a_namespace_outside_the_cut_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, _ = _answered(monkeypatch, _ticket((FINANCE,)), {(PUBLIC, "kb://refunds.md")})
    assert asker_note({"coverage": _coverage(answer)}) is None


@pytest.mark.parametrize(("live", "noted"), [(None, True), (False, False), (True, True)])
def test_a_live_source_in_the_cut_tells_the_asker_unless_live_reads_were_left_out(
    monkeypatch: pytest.MonkeyPatch, live: bool | None, noted: bool
) -> None:
    """The live source of a namespace the audience cut is a live leg the asker reads and
    the audience skips: the answer's live leg reads skipped for the audience, which tells
    the asker and names no source. Under `live: false` no live leg was read for anyone,
    so nothing is told."""
    answer, scripted = _answered(monkeypatch, _ticket((FINANCE,), live=True), live=live)
    coverage = _coverage(answer)
    assert (asker_note({"coverage": coverage}) == WITHHELD_FOR_AUDIENCE) is noted
    [leg] = [leg for leg in coverage["legs"] if leg["leg"] == "live"] or [None]
    if noted:
        assert leg is not None and (leg["state"], leg["reason"]) == ("skipped", "audience")
    assert "withheld" not in coverage or "audience" not in coverage["withheld"]
    assert FINANCE not in json.dumps(coverage) + json.dumps(scripted.requests)


# The shadow row of `NS` whose label names `FINANCE` beside `NS`: the group reads `NS`,
# the asker reads both.
LABELLED_ROW = (f"{NS}~derived", "kb://freeze-plan.md")


def test_a_row_labelled_with_the_cut_tells_the_asker_alone_and_changes_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row of the answer's set left out for a label naming a namespace of its cut,
    which its tool read counted into the answer (`AnswerCut.labelled`): the coverage counts
    it under `withheld.label`, which tells the asker alone, and the text, the citations,
    every tool result the model read and the rest of the coverage are the answer's with no
    such row; nothing names the row or the label. Fails when the row goes untold, reaches
    the model or the threaded answer, or is counted under another reason."""
    before, before_model = _answered(monkeypatch, _ticket((FINANCE,)))
    ticket = _ticket((FINANCE,))
    after, after_model = _answered(monkeypatch, ticket, labelled={LABELLED_ROW})
    assert ticket.audience_cut is not None
    assert ticket.audience_cut.labelled == {LABELLED_ROW} and ticket.audience_cut.found == set()
    assert asker_note({"coverage": _coverage(before)}) is None
    assert asker_note({"coverage": _coverage(after)}) == WITHHELD_FOR_AUDIENCE
    assert _thread(after, after_model) == _thread(before, before_model)
    was, now = _coverage(before), _coverage(after)
    assert (now["complete"], now["withheld"]) == (False, {"label": 1})
    assert now["summary"] == f"{was['summary']} {ABSENCE_SENTENCE}"
    told = json.dumps(after_model.requests) + json.dumps(now)
    assert all(part not in told for part in (*LABELLED_ROW, FINANCE))


def test_a_row_its_asker_cannot_read_leaves_the_answer_untold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row labelled with a namespace the asker cannot read is in no cut, so its tool
    reads hand nothing over (`namespace_labels.judged_for_asker` withholds no set for it):
    the answer reads as one with no such row, no note and no count. Fails when an answer
    whose reads counted no labelled row tells the asker anything."""
    before, before_model = _answered(monkeypatch, _ticket(()))
    ticket = _ticket((FINANCE,))
    after, after_model = _answered(monkeypatch, ticket, labelled=())
    assert ticket.audience_cut is not None and ticket.audience_cut.labelled == set()
    assert asker_note({"coverage": _coverage(after)}) is None
    assert _coverage(after) == _coverage(before)
    assert _thread(after, after_model) == _thread(before, before_model)
