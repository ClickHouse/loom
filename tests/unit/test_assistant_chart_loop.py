"""An answer declares charts over its own query results with `loom_chart`: offered last,
the same bytes on every turn, with a query op and the `charts` option on; a declaration
names a result by its digest, counts as one tool call, repeats as any call does, reads
nothing and leaves no receipt. A refusal is shown to the model with its reason, and one
it never corrects is left out with that reason; the answer's text never changes. Its
charts go out after its text and before `loom.citations`, once its checks pass, and the
ledger counts them by digest, never a title, a column or a value."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncGenerator, Sequence
from typing import Any

import pytest

from server.assistant.api.models import AskOptions, ChartDropped
from server.assistant.app import charts, runtime
from server.assistant.app.charts import CHART_TOOL
from server.assistant.domain.answer_set import AnswerSet
from server.core import request_work
from server.core.errors import AssistantUpstreamError
from server.live.domain.receipts import result_digest
from server.llm import agent as model
from server.observability import metrics
from server.observability.event_args import request_work_columns
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._assistant_script import NAMESPACE, ORG, ScriptedModel, Turn, run_answer
from tests.unit.test_assistant_compaction import ANTHROPIC
from tests.unit.test_assistant_corpus_answers import FACET_ROWS, PLAN, Declared
from tests.unit.test_assistant_corpus_answers import _catalogue as catalogue
from tests.unit.test_assistant_corpus_answers import declared as declared  # the fixture
from tests.unit.test_assistant_live_tools import LIVE, OFFERED, STATUS

QUERY = OPERATIONS_BY_NAME["insights.query"].mcp_tool_name
SQL = "SELECT toStartOfMonth(created) AS month, count() AS n FROM docs GROUP BY month"
SQL_DIGEST = f"sha256:{hashlib.sha256(SQL.encode()).hexdigest()}/{len(SQL)}"
MONTHS = {
    "columns": [{"name": "month", "type": "Date"}, {"name": "n", "type": "UInt64"}],
    "rows": [["2026-01-01", 4], ["2026-02-01", 7]],
    "row_count": 2,
    "sql_digest": SQL_DIGEST,
    "statement": SQL,
    "doc_sets": [],
}
TITLE = "Documents per month"
CHART = {"receipt": SQL_DIGEST, "mark": "bar", "x": "month", "y": "n", "title": TITLE}
# A digest of the right shape that no result of the answer carries.
UNKNOWN = "0123456789abcdef"
# Values only one live call's rows hold: no log line, metric label or step may carry them.
PROBE_TEXT, PROBE_VALUE = "probe-row-7f3a", 98765.4321
TEXT = f"Seven documents in February.\n\n```sql\n{SQL}\n```"


def _queried(name: str, _args: dict[str, Any]) -> dict[str, Any]:
    return MONTHS if name == QUERY else {"results": []}


def _run(
    monkeypatch: pytest.MonkeyPatch, turns: Sequence[Turn | str], **run: Any
) -> tuple[runtime.Answer, list[Any], ScriptedModel]:
    """One answer whose insights queries answer `MONTHS`, with SQL allowed."""
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    played = ScriptedModel(turns)
    run.setdefault("tools_answer", _queried)
    answer, events = run_answer(
        monkeypatch, "How many documents per month?", agent_model=played, **run
    )
    return answer, events, played


def _objects(events: list[Any]) -> list[str]:
    return [e if e == "[DONE]" else e.get("object", "chunk") for e in events]


def _of(events: list[Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if isinstance(e, dict) and e.get("object") == kind]


def _shown(played: ScriptedModel, call_id: str) -> dict[str, Any]:
    """What the model read of call `call_id`'s result, in the last request it was sent."""
    (message,) = [
        m for m in played.requests[-1] if m["role"] == "tool" and m["tool_call_id"] == call_id
    ]
    return json.loads(message["content"])


def test_an_unknown_receipt_is_refused_with_its_reason_and_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = [
        Turn(calls=[(QUERY, {"sql": SQL})]),
        Turn(calls=[(CHART_TOOL, {**CHART, "receipt": UNKNOWN})]),
        TEXT,
    ]
    answer, events, played = _run(monkeypatch, turns, progress=True)
    error = _shown(played, "call-2-0")["error"]
    assert (error["code"], error["reason"]) == ("VALIDATION_FAILED", "unknown_receipt")
    assert error["message"] == charts.REFUSALS["unknown_receipt"]
    # The text is the model's, whatever was refused.
    assert "".join(answer.text) == TEXT
    assert answer.charts == [] and not _of(events, "loom.chart")
    assert answer.charts_dropped == [ChartDropped(title=TITLE, reason="unknown_receipt")]
    (checked,) = _of(events, "loom.citations")
    assert checked["charts_dropped"] == [{"title": TITLE, "reason": "unknown_receipt"}]
    (done,) = _of(events, "loom.done")
    # The host's own search, the query and the declaration.
    assert answer.state is not None
    assert done["completion"]["tool_calls"] == answer.state.calls_used == 3


def test_a_corrected_declaration_draws_its_chart_and_clears_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = [
        Turn(calls=[(QUERY, {"sql": SQL})]),
        Turn(calls=[(CHART_TOOL, {**CHART, "y": "count"})]),
        Turn(calls=[(CHART_TOOL, CHART)]),
        TEXT,
    ]
    answer, events, played = _run(monkeypatch, turns)
    assert _shown(played, "call-2-0")["error"]["reason"] == "missing_column"
    assert _shown(played, "call-3-0") == {
        "chart": {"title": TITLE, "points": 2, "lower_bound": False}
    }
    # An insights result is named by its own digest, so it is shown as it came.
    assert "loom_receipt" not in _shown(played, "call-1-0")
    (chart,) = answer.charts
    assert (chart.receipt, chart.mark, chart.points) == (SQL_DIGEST, "bar", 2)
    assert chart.spec["data"]["values"] == [
        {"x": "2026-01-01", "y": 4},
        {"x": "2026-02-01", "y": 7},
    ]
    assert answer.charts_dropped == []
    assert answer.support == "supported"


def test_streamed_charts_follow_the_text_and_come_before_the_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = [Turn(calls=[(QUERY, {"sql": SQL})]), Turn(calls=[(CHART_TOOL, CHART)]), TEXT]
    answer, events, _ = _run(monkeypatch, turns, progress=True)
    order = [o for o in _objects(events) if o not in ("loom.step", "loom.tool", "chunk")]
    assert order[-5:] == ["loom.text_done", "loom.chart", "loom.citations", "loom.done", "[DONE]"]
    (sent,) = _of(events, "loom.chart")
    assert sent["chart"] == answer.charts[0].model_dump()
    assert sent["choices"] == []


class _ReadsReceipt(ScriptedModel):
    """A scripted model that names its chart by the `loom_receipt` the last result it
    read showed, as a model reads it, a repeat's carried result included."""

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        shown = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        results = [s.get("result", s) for s in shown]
        named = [r["loom_receipt"] for r in results if "loom_receipt" in r]
        step = self.turns[len(self.requests)]
        if named:
            step.calls = [
                (name, {**args, "receipt": named[-1]} if name == CHART_TOOL else args)
                for name, args in step.calls
            ]
        async for text in super().stream(messages, tools, max_tokens, turn):
            yield text


def test_a_facet_count_shows_the_receipt_a_chart_names_it_by(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    del declared
    facet = OPERATIONS_BY_NAME["knowledge.query"].mcp_tool_name
    pie = {"receipt": UNKNOWN, "mark": "arc", "x": "priority", "y": "n", "title": "By priority"}
    played = _ReadsReceipt(
        [Turn(calls=[(facet, PLAN)]), Turn(calls=[(CHART_TOOL, pie)]), "Four are high."]
    )

    def answered(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return FACET_ROWS if name == facet else {"results": []}

    answer, _ = run_answer(
        monkeypatch,
        "How many per priority?",
        agent_model=played,
        tools_answer=answered,
        reads=catalogue,
    )
    shown = _shown(played, "call-1-0")
    assert len(shown["loom_receipt"]) == 64
    (chart,) = answer.charts
    assert chart.receipt == shown["loom_receipt"]
    assert chart.spec["data"]["values"] == [{"x": "high", "y": 4}, {"x": "low", "y": 2}]
    # The receipt keeps the result as the op returned it.
    assert answer.state is not None
    (receipt,) = [r for r in answer.state.receipts if r.op == "knowledge.query"]
    assert "loom_receipt" not in receipt.result


def test_a_repeated_facet_count_carries_the_receipt_a_chart_names_it_by(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    """Where the provider may clear old tool results, a repeat carries the result it
    repeats as the model read it, with its `loom_receipt`."""
    del declared
    facet = OPERATIONS_BY_NAME["knowledge.query"].mcp_tool_name
    pie = {"receipt": UNKNOWN, "mark": "arc", "x": "priority", "y": "n", "title": "By priority"}
    played = _ReadsReceipt(
        [
            Turn(calls=[(facet, PLAN)]),
            Turn(calls=[(facet, PLAN)]),
            Turn(calls=[(CHART_TOOL, pie)]),
            "Four are high.",
        ]
    )

    def answered(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return FACET_ROWS if name == facet else {"results": []}

    answer, _ = run_answer(
        monkeypatch,
        "How many per priority?",
        agent_model=played,
        tools_answer=answered,
        reads=catalogue,
        **ANTHROPIC,
        assistant_provider_compaction=True,
    )
    first, repeat = _shown(played, "call-1-0"), _shown(played, "call-2-0")
    assert repeat["repeat_of"] == "call-1-0"
    assert repeat["result"]["loom_receipt"] == first["loom_receipt"]
    (chart,) = answer.charts
    assert chart.receipt == first["loom_receipt"]


def _live_call(call_id: str, ticket: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    columns = [("label", "String"), ("value", "Float64")]
    digest = result_digest(STATUS, f"p-{ticket}", columns, [[r["label"], r["value"]] for r in rows])
    return {
        "id": call_id,
        "op": STATUS,
        "source": {"namespace": NAMESPACE, "name": "tickets"},
        "status": "ok",
        "columns": [list(c) for c in columns],
        "rows": rows,
        "row_count": len(rows),
        "operation_digest": "9f2c",
        "receipt": {"digest": digest},
    }


def test_a_chart_of_a_live_call_plots_that_call_s_rows_and_the_ledger_counts_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    first = _live_call("c1", "T-1", [{"label": "a", "value": 1}])
    second = _live_call(
        "c2", "T-2", [{"label": PROBE_TEXT, "value": PROBE_VALUE}, {"label": "b", "value": 2}]
    )
    digest = second["receipt"]["digest"]
    dropped: list[str] = []
    monkeypatch.setattr(metrics, "record_assistant_chart_dropped", dropped.append)

    def answered(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"request_id": "r", "calls": [first, second]} if name == LIVE else {"results": []}

    calls = {"calls": [{"op": STATUS, "params": {"ticket": t}} for t in ("T-1", "T-2")]}
    bar = {"receipt": digest[:16], "mark": "bar", "x": "label", "y": "value", "title": "Values"}
    text_y = {**bar, "y": "label", "title": "Labels"}
    played = ScriptedModel(
        [
            Turn(calls=[(LIVE, calls)]),
            Turn(calls=[(CHART_TOOL, bar), (CHART_TOOL, text_y)]),
            "Two values.",
        ]
    )
    work = request_work.begin()
    ticket = runtime.Ticket(
        ORG,
        NAMESPACE,
        "answer-token",
        1,
        "viewer",
        AnswerSet(NAMESPACE, (NAMESPACE,)),
        work=work,
        reader_digest="reader",
    )
    with caplog.at_level(logging.DEBUG):
        answer, events = run_answer(
            monkeypatch,
            "Which values?",
            agent_model=played,
            tools_answer=answered,
            reads=OFFERED,
            ticket=ticket,
            progress=True,
        )
    (chart,) = answer.charts
    assert chart.receipt == digest
    assert chart.spec["data"]["values"] == [
        {"x": PROBE_TEXT, "y": PROBE_VALUE},
        {"x": "b", "y": 2},
    ]
    # A live result is named by its calls' own digests, so it is shown as it came.
    assert "loom_receipt" not in json.dumps(_shown(played, "call-1-0"))
    columns = request_work_columns(work)
    assert columns["out_charts"] == f"{digest[:12]}:bar:2"
    assert columns["out_charts_dropped"] == "non_numeric:1"
    assert dropped == ["non_numeric"]
    steps = json.dumps(_of(events, "loom.citations")[0]["steps"])
    for probe in (PROBE_TEXT, str(PROBE_VALUE), "Labels", "Values"):
        assert probe not in caplog.text
        assert probe not in steps
        assert all(probe not in str(value) for value in columns.values())


def test_a_chart_of_a_complete_reduction_plots_its_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reduction's reply names the handle of the input it grouped beside every group:
    the handle alone cuts no row."""
    groups = [{"label": "open", "value": 4}, {"label": "closed", "value": 9}]
    reduced = {
        **_live_call("c1", "T-1", groups),
        "handle": {"id": "h1", "expires_at": "2026-03-02T10:00:00Z", "bytes": 10},
        "truncated": False,
    }

    def answered(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"request_id": "r", "calls": [reduced]} if name == LIVE else {"results": []}

    digest = reduced["receipt"]["digest"]
    bar = {"receipt": digest, "mark": "bar", "x": "label", "y": "value", "title": "States"}
    calls = {"calls": [{"op": STATUS, "params": {"ticket": "T-1"}}]}
    answer, _ = run_answer(
        monkeypatch,
        "Which states?",
        turns=[Turn(calls=[(LIVE, calls)]), Turn(calls=[(CHART_TOOL, bar)]), "Nine closed."],
        tools_answer=answered,
        reads=OFFERED,
    )
    (chart,) = answer.charts
    assert chart.receipt == digest and chart.points == 2
    assert answer.charts_dropped == []


@pytest.mark.parametrize(
    ("options", "overrides", "sql"),
    [
        (AskOptions(charts=False), {}, True),
        (AskOptions(), {"assistant_charts_per_answer": 0}, True),
        # No query op is offered without SQL.
        (AskOptions(), {}, False),
    ],
)
def test_no_chart_tool_is_offered_without_charts_and_a_call_of_it_ends_the_answer(
    monkeypatch: pytest.MonkeyPatch, options: AskOptions, overrides: dict[str, Any], sql: bool
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: sql)
    played = ScriptedModel([Turn(calls=[(CHART_TOOL, CHART)])])
    answer, events = run_answer(
        monkeypatch, "How many?", agent_model=played, options=options, **overrides
    )
    assert CHART_TOOL not in played.offered[0]
    assert events[-1]["error"]["reason"] == "tool_outside_plan"
    assert answer.state is not None and answer.state.charting is None


def test_the_chart_tool_is_offered_last_and_the_same_on_every_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[list[dict[str, Any]]] = []

    class Keeps(ScriptedModel):
        async def stream(
            self,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            max_tokens: int,
            turn: model.Turn,
        ) -> AsyncGenerator[str]:
            sent.append(tools)
            async for text in super().stream(messages, tools, max_tokens, turn):
                yield text

    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    played = Keeps([Turn(calls=[(QUERY, {"sql": SQL})]), Turn(calls=[(CHART_TOOL, CHART)]), TEXT])
    run_answer(monkeypatch, "How many?", agent_model=played, tools_answer=_queried)
    assert len(sent) == 3
    assert sent[0][-1] == charts.chart_descriptor()
    first = json.dumps(sent[0], sort_keys=True)
    assert all(json.dumps(tools, sort_keys=True) == first for tools in sent[1:])


def test_a_failed_check_sends_no_chart(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(_text: str, _receipts: object) -> list[str]:
        raise AssistantUpstreamError("the citation check could not run", reason="model_failed")

    monkeypatch.setattr(runtime.citations, "unknown_names", unreadable)
    turns = [Turn(calls=[(QUERY, {"sql": SQL})]), Turn(calls=[(CHART_TOOL, CHART)]), TEXT]
    answer, events, _ = _run(monkeypatch, turns, progress=True)
    assert events[-1]["error"]["reason"] == "model_failed"
    assert not _of(events, "loom.chart") and answer.charts == []


def test_each_answer_charts_only_its_own_results(monkeypatch: pytest.MonkeyPatch) -> None:
    first, _, _ = _run(
        monkeypatch,
        [Turn(calls=[(QUERY, {"sql": SQL})]), Turn(calls=[(CHART_TOOL, CHART)]), TEXT],
    )
    assert len(first.charts) == 1
    # The next answer ran no query: the digest the first one charted names nothing.
    second, _, played = _run(monkeypatch, [Turn(calls=[(CHART_TOOL, CHART)]), "None."])
    assert _shown(played, "call-1-0")["error"]["reason"] == "unknown_receipt"
    assert second.charts == []
    assert second.charts_dropped == [ChartDropped(title=TITLE, reason="unknown_receipt")]


def test_a_declaration_counts_as_a_tool_call_and_a_repeat_or_one_past_the_budget_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declaration spends nothing, so past the tool budget it is refused unrun and the
    answer goes on: two turns after the wrap-up that draw no chart switch the tools off,
    and the answer ends with its text."""
    other = {**CHART, "mark": "line", "title": "Trend"}
    turns = [
        Turn(calls=[(QUERY, {"sql": SQL})]),
        Turn(calls=[(CHART_TOOL, CHART)]),
        Turn(calls=[(CHART_TOOL, CHART)]),
        Turn(calls=[(CHART_TOOL, other)]),
        Turn(calls=[(CHART_TOOL, {**other, "title": "Again"})]),
        TEXT,
    ]
    # The host's own search, the query, and two declarations.
    answer, events, played = _run(monkeypatch, turns, assistant_max_tool_calls=4)
    # The same declaration again is answered by the first call's id, uncounted.
    assert _shown(played, "call-3-0") == {"repeat_of": "call-2-0"}
    assert _shown(played, "call-5-0")["error"]["code"] == "TOOL_BUDGET"
    assert answer.state is not None
    assert (answer.state.calls_used, answer.state.refused_turns) == (4, 2)
    assert [c.title for c in answer.charts] == [TITLE, "Trend"]
    assert answer.charts_dropped == []
    assert "".join(answer.text) == TEXT
    (done,) = _of(events, "loom.done")
    assert (done["completion"]["outcome"], done["completion"]["tool_calls"]) == ("ok_partial", 4)


def test_a_refused_declaration_is_checked_again_once_the_answer_holds_a_new_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal turns on the results the answer holds: sent again before a new one, the
    same declaration repeats its refusal, uncounted; once the same statement returns
    every row, it draws its chart, and counts as a call again."""
    sent: list[dict[str, Any]] = []

    def answered(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name != QUERY:
            return {"results": []}
        sent.append(args)
        return {**MONTHS, "truncated": len(sent) == 1}

    turns = [
        Turn(calls=[(QUERY, {"sql": SQL})]),
        Turn(calls=[(CHART_TOOL, CHART)]),
        Turn(calls=[(CHART_TOOL, CHART)]),
        Turn(calls=[(QUERY, {"sql": SQL, "limit": 1000})]),
        Turn(calls=[(CHART_TOOL, CHART)]),
        TEXT,
    ]
    answer, _, played = _run(monkeypatch, turns, tools_answer=answered)
    assert _shown(played, "call-2-0")["error"]["reason"] == "rows_cut"
    assert _shown(played, "call-3-0") == {"repeat_of": "call-2-0"}
    assert _shown(played, "call-5-0")["chart"]["title"] == TITLE
    assert [c.receipt for c in answer.charts] == [SQL_DIGEST]
    assert answer.charts_dropped == []
    # The host's own search, two queries and two declarations.
    assert answer.state is not None and answer.state.calls_used == 5


def test_a_refused_declaration_sent_on_after_the_wrap_up_cannot_end_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the wrap-up no query runs, so a refused declaration sent again only repeats
    its refusal, uncounted, and two turns that draw no chart switch the tools off: the
    answer ends with its text, never on the tool budget."""
    wrong = {**CHART, "y": "count"}
    turns = [
        Turn(calls=[(QUERY, {"sql": SQL})]),
        Turn(calls=[(CHART_TOOL, wrong)]),
        Turn(calls=[(CHART_TOOL, wrong)] * 4),
        Turn(calls=[(CHART_TOOL, wrong)]),
        TEXT,
    ]
    # The host's own search, the query and the declaration take the calls past the
    # wrap-up share of four.
    answer, events, played = _run(monkeypatch, turns, progress=True, assistant_max_tool_calls=4)
    assert [e["trigger"] for e in _of(events, "loom.wrap_up")] == ["tool_calls"]
    assert all(_shown(played, f"call-3-{i}") == {"repeat_of": "call-2-0"} for i in range(4))
    assert "".join(answer.text) == TEXT
    assert answer.charts_dropped == [ChartDropped(title=TITLE, reason="missing_column")]
    assert answer.state is not None
    assert (answer.state.calls_used, answer.state.refused_turns) == (3, 2)
    (done,) = _of(events, "loom.done")
    assert (done["completion"]["outcome"], done["completion"]["tool_calls"]) == ("ok_partial", 3)


def test_a_chart_of_a_later_page_of_a_cut_facet_count_is_refused(
    monkeypatch: pytest.MonkeyPatch, declared: Declared
) -> None:
    """A cut `knowledge.query` reply reads on by replaying the call from a position. Its
    last page names no cut, but holds only the rows the earlier pages left out, so a chart
    of it would plot part of the result: it is refused as rows_cut."""
    del declared
    facet = OPERATIONS_BY_NAME["knowledge.query"].mcp_tool_name
    rest = {**PLAN, "reply_offset": 1, "reply_set": "s" * 64}
    pie = {"receipt": UNKNOWN, "mark": "arc", "x": "priority", "y": "n", "title": "By priority"}
    played = _ReadsReceipt(
        [
            Turn(calls=[(facet, PLAN)]),
            Turn(calls=[(facet, rest)]),
            Turn(calls=[(CHART_TOOL, pie)]),
            "Four are high.",
        ]
    )
    high, low = FACET_ROWS["rows"]

    def answered(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name != facet:
            return {"results": []}
        if "reply_offset" in args:
            return {**FACET_ROWS, "rows": [low]}
        return {**FACET_ROWS, "rows": [high], "cut": {"next": {"tool": facet, "arguments": rest}}}

    answer, _ = run_answer(
        monkeypatch,
        "How many per priority?",
        agent_model=played,
        tools_answer=answered,
        reads=catalogue,
    )
    # The declaration names the last page's own receipt.
    assert played.turns[2].calls[0][1]["receipt"] == _shown(played, "call-2-0")["loom_receipt"]
    assert _shown(played, "call-3-0")["error"]["reason"] == "rows_cut"
    assert answer.charts == []
    assert answer.charts_dropped == [ChartDropped(title="By priority", reason="rows_cut")]


@pytest.mark.parametrize("beside", [True, False])
def test_a_declaration_past_the_budget_after_a_live_request_never_ends_the_answer(
    monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    """A live request may spend the tool calls the wrap-up share leaves, and a declaration
    the last one. A declaration past the budget, in the same turn or once the answer wraps
    up, is refused unrun and uncounted, and the answer ends with its text."""
    calls = [_live_call(f"c{n}", f"T-{n}", [{"label": "open", "value": n}]) for n in (1, 2, 3)]

    def answered(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"request_id": "r", "calls": calls} if name == LIVE else {"results": []}

    request = {"calls": [{"op": STATUS, "params": {"ticket": c["id"]}} for c in calls]}
    bar = {"receipt": calls[0]["receipt"]["digest"], "mark": "bar", "x": "label", "y": "value"}
    declared = [(CHART_TOOL, {**bar, "title": "Open"}), (CHART_TOOL, {**bar, "title": "Again"})]
    turns = (
        [Turn(calls=[(LIVE, request), *declared])]
        if beside
        else [Turn(calls=[(LIVE, request)]), Turn(calls=declared)]
    )
    played = ScriptedModel([*turns, "Three open."])
    # The host's own search and the three calls of the live request reach the wrap-up
    # share of five calls; the first declaration takes the last call.
    answer, events = run_answer(
        monkeypatch,
        "How many open?",
        agent_model=played,
        tools_answer=answered,
        reads=OFFERED,
        assistant_max_tool_calls=5,
    )
    refused = _shown(played, "call-1-2" if beside else "call-2-1")
    assert refused["error"]["code"] == "TOOL_BUDGET"
    assert "".join(answer.text) == "Three open."
    assert [c.title for c in answer.charts] == ["Open"] and answer.charts_dropped == []
    assert answer.state is not None and answer.state.calls_used == 5
    assert [e["trigger"] for e in _of(events, "loom.wrap_up")] == ["tool_calls"]
    (done,) = _of(events, "loom.done")
    assert done["completion"]["outcome"] == "ok_partial"


def test_declarations_beside_a_query_in_one_turn_chart_it_and_answer_in_call_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = [
        Turn(
            calls=[
                (CHART_TOOL, CHART),
                (QUERY, {"sql": SQL}),
                (CHART_TOOL, {**CHART, "receipt": UNKNOWN, "title": "Lost"}),
            ]
        ),
        TEXT,
    ]
    answer, _, played = _run(monkeypatch, turns)
    answered = [m["tool_call_id"] for m in played.requests[-1] if m["role"] == "tool"]
    assert answered[-3:] == ["call-1-0", "call-1-1", "call-1-2"]
    assert _shown(played, "call-1-0")["chart"]["title"] == TITLE
    assert _shown(played, "call-1-1")["sql_digest"] == SQL_DIGEST
    assert _shown(played, "call-1-2")["error"]["reason"] == "unknown_receipt"
    assert [c.title for c in answer.charts] == [TITLE]
    assert answer.charts_dropped == [ChartDropped(title="Lost", reason="unknown_receipt")]


def test_a_declaration_s_step_has_fixed_words_never_its_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = [
        Turn(calls=[(QUERY, {"sql": SQL})]),
        Turn(calls=[(CHART_TOOL, {**CHART, "receipt": UNKNOWN, "title": "Lost"})]),
        Turn(calls=[(CHART_TOOL, CHART)]),
        TEXT,
    ]
    _, events, _ = _run(monkeypatch, turns)
    (checked,) = _of(events, "loom.citations")
    steps = [s for s in checked["steps"] if s["op"] == CHART_TOOL]
    assert [(s["ok"], s["origin"], s["phase"], s["label"]) for s in steps] == [
        (False, "model_tool", "charting", "A chart was dropped"),
        (True, "model_tool", "charting", "Drawing a chart"),
    ]
    assert TITLE not in json.dumps(steps) and "Lost" not in json.dumps(steps)
