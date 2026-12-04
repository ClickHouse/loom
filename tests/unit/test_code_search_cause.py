"""code.search's cause sentence: after a listwise pick that said `high`, one more call of
the pick model reads the report and the index's text of the first picks and states in
one sentence which definition is at fault and why. The reply carries it as `pick_cause`
beside the word. A pick that said less, the word NONE, a call skipped or cut by the
request's budget, a failed call, one the inference gateway refuses for the caller and an
answer that is not one line all leave the reply as it was without it, picks included."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import patch

import pytest

from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app import search as cs
from server.code.app.search import rerank as cs_rerank
from server.code.domain import deadline
from server.code.domain.units import CodeUnit
from server.core.errors import ModelCallDeferred, ModelCallRefused
from server.llm import customer
from server.llm.client import LLMResult
from server.llm.identity import IdentityUnread
from server.settings import settings
from tests.unit.test_code_search_pick import _ISSUE, _handle, _Model, _page, _picks, _search

_SENTENCE = (
    "close returns before it flushes the last part, so an upload to an empty bucket name times out."
)


def _high(cause: str, *numbers: int) -> _Model:
    """A pick model that says `high` of `numbers` and answers the cause call `cause`."""
    return _Model(json.dumps({"picks": list(numbers or (2, 1)), "confidence": "high"}), cause)


def _unit(n: int, body: str, symbol: str = "") -> CodeUnit:
    return CodeUnit(
        unit_id=f"u{n}", path=f"src/m{n}.py", start_line=10, end_line=40, symbol=symbol, body=body
    )


class _Raises(_Model):
    """A pick model that says `high` and whose cause call raises `error`."""

    def __init__(self, error: Exception) -> None:
        super().__init__(json.dumps({"picks": [2, 1], "confidence": "high"}))
        self.error = error

    async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
        if system == cs_rerank._PICK_SYSTEM:
            return await super().complete(system, user, **kw)
        self.cause_calls.append({"system": system, "user": user, **kw})
        raise self.error


def test_a_high_pick_is_followed_by_one_call_that_states_the_cause() -> None:
    model = _high(_SENTENCE)
    result = _search(model, rerank_endpoint="builtin:pick")
    assert _page(result) == ["a3", "a2", "b1", "a1"] and result.pick_confidence == "high"
    assert result.pick_cause == _SENTENCE
    assert len(model.calls) == len(model.cause_calls) == 1
    assert "cause_failed" not in result.retrieval_work and not result.partial


@pytest.mark.parametrize("word", ["medium", "low"])
def test_a_pick_that_is_not_sure_of_its_first_makes_no_cause_call(word: str) -> None:
    model = _Model(json.dumps({"picks": [2, 1], "confidence": word}), _SENTENCE)
    result = _search(model, rerank_endpoint="builtin:pick")
    assert result.pick_confidence == word and result.pick_cause == ""
    assert len(model.calls) == 1 and model.cause_calls == []


def test_the_model_reads_the_report_and_the_text_of_the_first_three_picks() -> None:
    model = _high(_SENTENCE, 3, 2, 1, 0)
    _search(model, rerank_endpoint="builtin:pick")
    (call,) = model.cause_calls
    assert call["system"] == cs_rerank._CAUSE_SYSTEM
    # the picks in the model's order, the fourth left out; each with the unit's own text
    assert call["user"] == (
        f"<report>\n{_ISSUE}\n</report>\n\n<places>\n"
        "### src/b.py:1-9 app.b::validate\n@retry\ndef validate(bucket, key):\n    return 1\n\n"
        "### src/a.py:40-48 app.a::Uploader::close\n@retry\ndef close(bucket, key):\n    return 1"
        "\n\n### src/a.py:20-28 app.a::retry\n@retry\ndef retry(bucket, key):\n    return 1\n"
        "</places>"
    )
    # one sentence: no schema is asked for, and the cap is the stage's own
    assert call["max_tokens"] == 150 and "response_format" not in call


def test_the_cause_reads_the_request_as_sent_and_the_pick_its_query() -> None:
    model = _high(_SENTENCE)
    report = f"{_ISSUE}\n\nTraceback (most recent call last):\n  ...\nTimeoutError"
    _search(model, rerank_endpoint="builtin:pick", report=report)
    assert model.cause_calls[0]["user"].startswith(f"<report>\n{report}\n</report>\n\n<places>\n")
    assert model.calls[0]["user"].startswith(f"Bug report:\n{_ISSUE}\n\nCandidates:\n")


def test_a_long_report_keeps_its_first_and_its_last_characters() -> None:
    report = "a" * 4000 + "b" * 1000 + "c" * 2000
    user = cs_rerank._cause_user(report, [_unit(1, "x = 1")])
    cut = "a" * 4000 + "\n... [1000 characters cut] ...\n" + "c" * 2000
    assert user == f"<report>\n{cut}\n</report>\n\n<places>\n### src/m1.py:10-40\nx = 1\n</places>"
    whole = "a" * 6000
    assert cs_rerank._cause_user(whole, [_unit(1, "x = 1")]).startswith(f"<report>\n{whole}\n</")


def test_the_places_share_the_code_budget_and_a_long_one_is_cut_by_whole_lines() -> None:
    assert cs_rerank._cause_shares([100, 200, 300]) == [100, 200, 300]
    # an equal share each, and what a short text leaves goes to the longer ones
    assert cs_rerank._cause_shares([20000, 1000, 20000]) == [4000, 1000, 4000]
    assert cs_rerank._cause_shares([20000]) == [9000]
    long = "\n".join(f"line {i:04d}" for i in range(2000))  # 2,000 lines of 9 characters
    short = "def close(self):\n    return 1"
    user = cs_rerank._cause_user("r", [_unit(1, long, "m::long"), _unit(2, short, "m::close")])
    first, second = user.split("<places>\n")[1].removesuffix("\n</places>").split("\n\n")
    assert second == f"### src/m2.py:10-40 m::close\n{short}"
    shown = first.split("\n")
    assert shown[0] == "### src/m1.py:10-40 m::long" and shown[1] == "line 0000"
    # six tenths of its share from the top, the rest from the end, the lines between counted
    (mark,) = [row for row in shown if row.startswith("... [")]
    head, tail = shown.index(mark) - 1, len(shown) - shown.index(mark) - 1
    assert mark == f"... [{2000 - head - tail} lines cut] ..." and shown[-1] == "line 1999"
    assert (head, tail) == (536, 358)
    assert len("\n".join(shown[1:])) <= 9000 - len(short)
    # one line longer than its share is cut inside the line
    assert cs_rerank._cause_cut("x" * 500, 100) == "x" * 72 + "\n... [cut] ..."


def test_a_pick_with_no_text_is_not_shown_and_none_with_text_makes_no_call() -> None:
    model = _high(_SENTENCE)
    picks = [_unit(1, ""), _unit(2, "def f():\n    pass\n\n"), _unit(3, "  \n")]
    assert asyncio.run(cs_rerank._cause_sentence(model, "r", picks)) == _SENTENCE
    assert model.cause_calls[0]["user"].endswith(
        "<places>\n### src/m2.py:10-40\ndef f():\n    pass\n</places>"
    )
    assert asyncio.run(cs_rerank._cause_sentence(model, "r", picks[::2])) == ""
    assert len(model.cause_calls) == 1


def test_the_word_none_is_an_answer_with_no_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    for answer in ("NONE", "none.", " None \n"):
        result = _search(_high(answer), rerank_endpoint="builtin:pick")
        assert result.pick_cause == "" and result.pick_confidence == "high", answer
        assert "cause_failed" not in result.retrieval_work, answer
    # the model's answer, not a failure: the reply is kept for the memo's lifetime
    served, puts = _handle(monkeypatch, _high("NONE"), rerank="builtin:pick")
    assert "pick_cause" not in served and served["pick_confidence"] == "high" and len(puts) == 1


def test_the_sentence_is_the_first_line_of_the_answer_on_one_line() -> None:
    line = cs_rerank._cause_line
    assert line(f"\n  {_SENTENCE}\nNote: it may also be send.\n") == _SENTENCE
    assert line("close  returns\tearly,   so the upload times out.") == (
        "close returns early, so the upload times out."
    )
    # a sentence that only holds the word is a sentence
    assert line("None of the definitions shown closes the bucket.").startswith("None of")
    assert line("x" * 600) == "x" * 600


@pytest.mark.parametrize("answer", ["", " \n\n", "x" * 601, "word " * 150])
def test_an_answer_that_is_not_one_such_line_is_no_sentence_and_says_so(answer: str) -> None:
    plain = _search(_picks(2, 1, confidence="medium"), rerank_endpoint="builtin:pick")
    result = _search(_high(answer), rerank_endpoint="builtin:pick")
    # nothing is cut to fit: the picks and the word are served, with no sentence
    assert _page(result) == _page(plain) and result.pick_confidence == "high"
    assert result.pick_cause == "" and result.retrieval_work["cause_failed"] == 1


def test_an_answer_cut_at_the_output_cap_is_no_sentence() -> None:
    class _CutShort(_Model):
        async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
            reply = await super().complete(system, user, **kw)
            reply.stop_reason = self.stop
            return reply

    for stop in ("length", "max_tokens"):
        model = _CutShort("", "close returns before it flushes the last part, so an upl")
        model.stop = stop
        assert asyncio.run(cs_rerank._cause_sentence(model, "r", [_unit(1, "x = 1")])) is None


def test_a_budget_shorter_than_a_model_call_skips_the_cause_and_keeps_the_pick() -> None:
    units = [_unit(n, f"def f{n}():\n    pass") for n in range(3)]
    model = _high(_SENTENCE, 2)

    def stage(*left_ms: int) -> tuple[list[CodeUnit], Any]:
        result = cs.CodeSearchResult(budget=deadline.start(6000))
        left = iter(left_ms)
        with (
            patch.object(settings, "code_search_pick_model", "pick-model"),
            patch("server.llm.client.get_llm_client_without_fallback", lambda name, **k: model),
            patch.object(deadline.Budget, "left_ms", lambda self: next(left)),
        ):
            plan = cs_rerank._rerank_plan("builtin:pick", units, {}, prose=True, issue=True)
            ranked, _ = asyncio.run(cs_rerank._rerank_stage(plan, _ISSUE, list(units), {}, result))
        return ranked, result

    # the pick took what a second model call needs: 100 ms short of its floor
    ranked, result = stage(5000, 2599)
    assert ranked[0].unit_id == "u2" and result.pick_confidence == "high"
    assert model.cause_calls == [] and result.pick_cause == ""
    assert result.partial_reason == "deadline 6000 ms: cause skipped"
    ranked, result = stage(5000, 2600)
    assert len(model.cause_calls) == 1 and result.pick_cause == _SENTENCE and not result.partial


def test_a_cause_call_still_running_at_the_deadline_is_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Slow(_Model):
        async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
            self.cause_calls.append({"system": system, "user": user, **kw})
            await asyncio.sleep(5)
            return await super().complete(system, user, **kw)

    monkeypatch.setattr(cs_rerank, "MODEL_LEG_MIN_MS", 100)  # start it with 300 ms left
    model, work = _Slow("", _SENTENCE), {}
    result = cs.CodeSearchResult(budget=deadline.start(400))
    t0 = time.perf_counter()
    asyncio.run(cs_rerank._cause_stage(model, "r", [_unit(1, "x = 1")], work, result))
    assert time.perf_counter() - t0 < 1.0 and len(model.cause_calls) == 1
    assert result.pick_cause == "" and work == {}
    assert result.partial_reason == "deadline 400 ms: cause cut at the deadline"
    # with no budget the call runs to its end
    unbounded = cs.CodeSearchResult()
    asyncio.run(cs_rerank._cause_stage(_high(_SENTENCE), "r", [_unit(1, "x")], work, unbounded))
    assert unbounded.pick_cause == _SENTENCE and work == {}


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("provider down"),
        ModelCallRefused("refused (403 agent_denied)", gateway_status=403, gateway_code="x"),
        ModelCallDeferred("asked to wait (429 agent_request_limit)", retry_after_s=30),
    ],
)
def test_a_cause_call_that_fails_or_is_refused_keeps_the_picks_and_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    picked, puts = _handle(monkeypatch, _high(_SENTENCE), rerank="builtin:pick")
    assert picked["pick_cause"] == _SENTENCE and len(puts) == 1
    model = _Raises(error)
    lost, puts = _handle(monkeypatch, model, rerank="builtin:pick")
    # asked once, and its failure is not the search's: the picks and the word are served
    assert len(model.cause_calls) == 1
    assert lost["results"] == picked["results"] and lost["pick_confidence"] == "high"
    assert "pick_cause" not in lost and "pick_failed" not in lost["retrieval_work"]
    # the next search may get a sentence: this reply is not kept for the memo's lifetime
    assert lost["retrieval_work"]["cause_failed"] == 1 and puts == []


@pytest.mark.parametrize(
    "hold",
    [
        customer.ModelCallsDisabled("switched off"),
        customer.SwitchUnread("stale"),
        IdentityUnread("unread"),
        customer.Unattributed("names no customer"),
    ],
)
def test_a_cause_call_held_before_it_is_sent_fails_the_search(hold: Exception) -> None:
    with pytest.raises(type(hold)):
        _search(_Raises(hold), rerank_endpoint="builtin:pick")


def test_a_reply_cut_by_the_budget_is_not_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def skipped(client: Any, report: str, picks: Any, work: Any, result: Any) -> None:
        result.budget.drop("cause skipped")

    monkeypatch.setattr(cs_rerank, "_cause_stage", skipped)
    served, puts = _handle(monkeypatch, _high(_SENTENCE), rerank="builtin:pick", deadline_ms=6000)
    assert served["pick_confidence"] == "high" and "pick_cause" not in served
    assert served["partial_reason"] == "deadline 6000 ms: cause skipped" and puts == []


def test_a_window_that_serves_another_unit_first_carries_no_sentence() -> None:
    # the seen-set drops the model's first pick: the word and the sentence go with it
    result = _search(_high(_SENTENCE), rerank_endpoint="builtin:pick", exclude_unit_ids=["a3"])
    assert _page(result)[0] == "a2" and (result.pick_confidence, result.pick_cause) == ("", "")
    result = _search(_high(_SENTENCE), rerank_endpoint="builtin:pick", exclude_unit_ids=["a2"])
    assert _page(result)[0] == "a3" and result.pick_cause == _SENTENCE


def test_a_later_page_searched_again_carries_no_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.search import handler

    async def searched(request: CodeSearchInput) -> CodeSearchOutput:
        units = [CodeUnit(unit_id=f"c{i}", path=f"p{i}", body="b") for i in range(4)]
        return CodeSearchOutput(
            results=units, route="hybrid", pick_confidence="high", pick_cause=_SENTENCE
        )

    monkeypatch.setattr(handler, "handle_code_search", searched)
    request = CodeSearchInput(org="o", namespace="n", query=_ISSUE, top_k=2, rerank="builtin:pick")
    page = asyncio.run(handler._page_by_research(request, offset=2, reason="pool_not_found"))
    assert (page.pick_confidence, page.pick_cause) == ("", "")
    first = asyncio.run(handler._page_by_research(request, offset=0, reason="pool_not_found"))
    assert (first.pick_confidence, first.pick_cause) == ("high", _SENTENCE)


def test_an_empty_sentence_is_off_the_wire() -> None:
    assert "pick_cause" not in CodeSearchOutput(results=[], route="hybrid").model_dump()
    served = CodeSearchOutput(
        results=[], route="hybrid", pick_confidence="high", pick_cause=_SENTENCE
    )
    assert served.model_dump()["pick_cause"] == _SENTENCE


def test_no_pick_model_and_an_llm_free_read_make_no_cause_call() -> None:
    model = _high(_SENTENCE)
    result = _search(model, rerank_endpoint="builtin:pick", pick_model="")
    assert model.calls == model.cause_calls == [] and result.pick_cause == ""
    with patch.object(cs_rerank, "reads_llm_free", lambda: True):
        result = _search(model, rerank_endpoint="builtin:pick")
    assert model.calls == model.cause_calls == [] and result.pick_cause == ""


def test_the_cause_call_is_a_stage_of_its_own() -> None:
    from server.observability import genai

    seen: list[str] = []

    class _Staged(_Model):
        async def complete(self, system: str, user: str, **kw: Any) -> LLMResult:
            seen.append(genai.current_stage())
            return await super().complete(system, user, **kw)

    _search(
        _Staged(json.dumps({"picks": [2], "confidence": "high"}), _SENTENCE),
        rerank_endpoint="builtin:pick",
    )
    assert seen == ["code_pick", "code_cause"]
