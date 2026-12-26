"""An answer bound for an audience wider than its asker passes the outbound screen before
its first byte leaves (`runtime._screened`): its text frames are held, a term set to block
withholds the whole answer (`withheld.screen`, outcome `no_answer`, `screen_withheld`), one
set to redact masks it in every frame sent, a citation's shown text is screened with it,
and a screen that cannot run withholds. The same answer to its asker alone streams as
before."""

from __future__ import annotations

from typing import Any

import pytest

from server.assistant.app import runtime
from server.assistant.domain.answer_set import AnswerSet
from server.auth import reach
from server.knowledge.app import outbound_screen
from server.knowledge.domain.screen import build_terms, term_id
from tests.unit._assistant_script import NAMESPACE, ORG, ScriptedModel, Turn, run_answer
from tests.unit.test_assistant_citation_fields import CITED, HIT
from tests.unit.test_assistant_sink import ANSWER, GROUP, QUESTION, _search

TERM = "Fridays"


def _terms(monkeypatch: pytest.MonkeyPatch, action: str = "block") -> None:
    rows = [{"term_id": term_id(TERM), "term": TERM, "action": action}]

    async def held(org: str) -> Any:
        assert org == ORG
        return build_terms(rows)

    monkeypatch.setattr(outbound_screen, "held", held)


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    *,
    audience: str = GROUP,
    text: str = ANSWER,
    tools_answer: Any = None,
    enabled: bool = True,
) -> tuple[runtime.Answer, list[Any]]:
    outbound_screen.reset_for_tests()
    return run_answer(
        monkeypatch,
        QUESTION,
        agent_model=ScriptedModel([Turn(text)]),
        tools_answer=tools_answer or _search(GROUP),
        answer_set=AnswerSet(NAMESPACE, (NAMESPACE,), audience=audience),
        answer_reach=reach.Reach(org=ORG, audience=reach.parse_audience(audience))
        if audience
        else None,
        live=True,
        outbound_screen_enabled=enabled,
    )


def _text(events: list[Any]) -> str:
    return "".join(
        c.get("delta", {}).get("content") or ""
        for e in events
        if isinstance(e, dict) and e.get("object") == "chat.completion.chunk"
        for c in e.get("choices", ())
    )


def _done(events: list[Any]) -> dict[str, Any]:
    return next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.done")


def _citations(events: list[Any]) -> list[dict[str, Any]]:
    found = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    return list(found[0].get("citations", [])) if found else []


def test_a_blocked_term_withholds_the_whole_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _terms(monkeypatch, "block")
    answer, events = _answer(monkeypatch)
    assert "".join(answer.text) == "" and TERM not in _text(events)
    assert answer.citations == [] and _citations(events) == []
    assert answer.screen_withheld == "block" and _done(events)["screen_withheld"] == "block"
    assert answer.coverage is not None and answer.coverage.withheld.get("screen") == 1
    assert answer.support == "none"
    assert "error" not in events[-2]


def test_a_redacted_term_is_masked_in_every_frame_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    _terms(monkeypatch, "redact")
    answer, events = _answer(monkeypatch)
    sent = _text(events)
    assert TERM not in sent and "[removed: term]" in sent
    assert "".join(answer.text) == sent
    assert answer.screen_withheld == "" and "screen_withheld" not in _done(events)


def test_a_citations_shown_text_is_screened_with_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "redact")
    address = "ops@example.com"
    hit = {
        **HIT,
        "content": f"Deploys freeze from Friday noon; ask {address}.",
        "namespace": NAMESPACE,
    }

    def tools_answer(name: str, arguments: dict[str, Any]) -> Any:
        found = _search(GROUP)(name, arguments)
        result = getattr(found, "result", found)
        if result.get("results"):
            result["results"] = [hit]
        return found

    text = f"Deploys freeze on Fridays {CITED}."
    _, alone = _answer(monkeypatch, text=text, tools_answer=tools_answer, enabled=False)
    assert address in str(_citations(alone)), "unscreened, the citation shows the address"
    answer, events = _answer(monkeypatch, text=text, tools_answer=tools_answer)
    assert answer.citations, "the answer cites the hit"
    shown = str(_citations(events))
    assert address not in shown and "[removed: email]" in shown
    assert address not in str([c.model_dump() for c in answer.citations])


def test_a_screen_that_cannot_run_withholds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def held(org: str) -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(outbound_screen, "held", held)
    answer, events = _answer(monkeypatch)
    assert "".join(answer.text) == "" and _text(events) == ""
    assert answer.screen_withheld == "unavailable"
    assert _done(events)["screen_withheld"] == "unavailable"
    assert answer.coverage is not None and answer.coverage.withheld.get("screen") == 1


def test_an_answer_to_its_asker_alone_is_not_screened(monkeypatch: pytest.MonkeyPatch) -> None:
    _terms(monkeypatch, "block")
    answer, events = _answer(monkeypatch, audience="", tools_answer=_search(GROUP, echo=""))
    assert TERM in _text(events) and answer.screen_withheld == ""


def test_with_the_screen_off_a_shared_answer_streams_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _terms(monkeypatch, "block")
    answer, events = _answer(monkeypatch, enabled=False)
    assert TERM in _text(events) and answer.screen_withheld == ""
