"""bench/claim_verifier.py: the claim checks, the read-only dispatcher, the preflight, a run
against a scripted model and a scripted Loom, the judge's fingerprint and the gate.

The Messages API and Loom are one httpx.MockTransport routed by host. The model answers an
extraction request (no tools) with the scripted extraction of the answer it carries, and a
verifier request with the next scripted reply of the claim in its first message. Loom
answers `/v1/whoami` and the `context` MCP endpoint, with each tool's scripted result. Both
keep every request, so a test reads exactly what the harness sent, and what it never sent.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import claim_verifier as cv
from bench.agent_arms import McpSession
from bench.agent_loop import REQUEST_ATTEMPTS, RequestUsage, ToolCall, observed_cost_usd
from bench.judge_configs import PINNED_PATH
from server.knowledge.domain import suite_state
from server.llm import traits
from server.observability.cost_accumulator import turn_cost_usd
from server.observability.judge_trust import fingerprint

FIXTURES = cv.ROOT / "bench" / "fixtures" / "judge_trust"
LISTING: list[dict[str, Any]] = json.loads(
    (cv.ROOT / "bench" / "fixtures" / "read_surface" / "listing_context.json").read_text()
)["tools"]
BASE = "http://loom.example.test"
MODELS_HOST = "api.anthropic.com"
LIMIT = "The request limit is 40 per minute."
# What a reply is scripted as: content blocks, blocks with their usage, or a response.
Reply = list[dict[str, Any]] | tuple[list[dict[str, Any]], dict[str, int]] | httpx.Response


@pytest.fixture(autouse=True)
def _fresh_traits() -> Iterator[None]:
    traits.reset_for_tests()
    yield
    traits.reset_for_tests()


@pytest.fixture
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries resend at once instead of sleeping out their backoff."""

    async def no_wait(_s: float) -> None:
        return None

    monkeypatch.setattr("bench._http.asyncio.sleep", no_wait)


# ---------------------------------------------------------------- the scripted servers


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _use(name: str, args: dict[str, Any], n: int = 1) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"call-{name}-{n}", "name": name, "input": args}


def _decision(decision: str, *excerpts: str, value: str | None = None) -> list[dict[str, Any]]:
    citations = [{"ref": "limits.md", "excerpt": e} for e in excerpts]
    body = {"decision": decision, "citations": citations, "corrected_value": value}
    return [_text(json.dumps(body))]


def _claim(
    text: str, quote: str, role: str = "operative", shape: str = "assertion"
) -> dict[str, Any]:
    return {"role": role, "shape": shape, "text": text, "quote": quote}


def _extraction(*claims: dict[str, Any], abstains: bool = False) -> list[dict[str, Any]]:
    body = {"operative_question": "What is asked?", "abstains": abstains, "claims": list(claims)}
    return [_text("Here it is:\n" + json.dumps(body))]


def _hits(*texts: str, complete: bool = True, legs: list[Any] | None = None) -> dict[str, Any]:
    """A `loom_search` result: one hit per text, and its coverage."""
    results = [{"ref": f"kb:limits.md#{n}", "text": t} for n, t in enumerate(texts)]
    coverage = {"complete": complete, "legs": legs or [{"leg": "knowledge", "state": "searched"}]}
    if not texts:
        coverage["summary"] = "Searched every source; nothing matched."
    return {"content": [], "structuredContent": {"results": results, "coverage": coverage}}


class _Models:
    """The Messages API. `extractions` maps a phrase of an answer to the extraction reply;
    `turns` maps a phrase of a claim to the replies of its verifier run, in order."""

    def __init__(self, extractions: dict[str, Reply], turns: dict[str, list[Reply]]) -> None:
        self.extractions = extractions
        self.turns = {k: list(v) for k, v in turns.items()}
        self.extract_failures: list[httpx.Response] = []  # answered first, in order
        self.bodies: list[dict[str, Any]] = []

    @property
    def verifier_bodies(self) -> list[dict[str, Any]]:
        return [b for b in self.bodies if "tools" in b]

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        first = body["messages"][0]["content"]
        if "tools" not in body:
            if self.extract_failures:
                return self.extract_failures.pop(0)
            reply = next(r for phrase, r in self.extractions.items() if phrase in first)
        else:
            said = first[0]["text"]
            reply = next(q for phrase, q in self.turns.items() if phrase in said).pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        blocks, usage = reply if isinstance(reply, tuple) else (reply, {})
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        usage = {"input_tokens": 100, "output_tokens": 10, **usage}
        return httpx.Response(200, json={"content": blocks, "stop_reason": stop, "usage": usage})


def _viewer(**more: Any) -> dict[str, Any]:
    me = {"authenticated": True, "org": "acme", "namespaces": ["docs"], "roles": ["viewer"]}
    return {**me, "wielded_roles": ["viewer"], **more}


def _accessible(me: dict[str, Any]) -> dict[str, Any]:
    """`namespace.list_accessible` of a token whose subject holds no grant: its claim."""
    named = me.get("namespaces") or []
    rows = [{"namespace": ns, "role": "viewer"} for ns in named if ns != "*"]
    return {"rows": rows, "wildcard_role": "viewer" if "*" in named else None}


class _Loom:
    """`/v1/whoami` answers `me` and `namespace.list_accessible` answers `accessible` (the
    claim of `me` by default); the context MCP endpoint lists `tools` and answers each
    tool with its scripted result (a list is answered in order, and a response is sent as
    it is)."""

    def __init__(
        self,
        results: dict[str, Any] | None = None,
        *,
        me: dict[str, Any] | None = None,
        accessible: dict[str, Any] | httpx.Response | None = None,
        tools: list[dict[str, Any]] = LISTING,
    ) -> None:
        self.results = results or {}
        self.me = me or _viewer()
        self.accessible = _accessible(self.me) if accessible is None else accessible
        self.tools = tools
        self.calls: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/whoami":
            return httpx.Response(200, json=self.me)
        if request.url.path == "/v1/namespace.list_accessible":
            assert json.loads(request.content) == {"org": self.me["org"]}
            listed = self.accessible
            return (
                listed if isinstance(listed, httpx.Response) else httpx.Response(200, json=listed)
            )
        assert (request.url.path, request.url.query) == ("/mcp", b"toolset=context")
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        params = message.get("params") or {}
        if message["method"] == "initialize":
            result: dict[str, Any] = {"instructions": ""}
        elif message["method"] == "tools/list":
            result = {"tools": self.tools}
        else:
            self.calls.append(params)
            scripted = self.results[params["name"]]
            result = scripted.pop(0) if isinstance(scripted, list) else scripted
            if isinstance(result, httpx.Response):
                return result
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return httpx.Response(200, json=answer, headers={"mcp-session-id": "sid-1"})


def _router(models: _Models, loom: _Loom) -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda r: models.handle(r) if r.url.host == MODELS_HOST else loom.handle(r)
    )


def _install(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    """Every client, the SDK's token check included, reaches the scripted servers."""
    real = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        kwargs.pop("http2", None)
        return real(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_TOKEN", "viewer-token")


# ---------------------------------------------------------------- runs


def _spec(tmp_path: Path, **changes: Any) -> Path:
    """The example spec, pinned to the scripted listing, with `changes` merged in."""
    spec = json.loads((FIXTURES / "judge_spec.json").read_text())
    spec["verifier_toolset_sha256"] = cv.toolset_sha256(LISTING)
    for key, value in changes.items():
        spec[key] = {**spec[key], **value} if isinstance(value, dict) else value
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return path


def _answer(answer_id: str, item_id: str, arm: str, answer: str, **more: Any) -> dict[str, Any]:
    row = {"answer_id": answer_id, "item_id": item_id, "arm": arm, "trial": 0, "answer": answer}
    return {**row, "answer_usd": 0.01, "models": ["claude-opus-4-7"], **more}


def _jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


ANSWER = "The export API allows 50 requests per minute, per token."
CLAIM_50 = _claim("The export API allows 50 requests per minute.", "allows 50 requests per minute")


async def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    models: _Models,
    loom: _Loom,
    *,
    answers: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | None = None,
    spec: Path | None = None,
    argv: tuple[str, ...] = (),
) -> tuple[int, list[dict[str, Any]]]:
    """`run` against the scripted servers: (its exit code, its judgments rows)."""
    transport = _router(models, loom)
    _install(monkeypatch, transport)
    default_items = [
        json.loads(line) for line in (FIXTURES / "items.jsonl").read_text().splitlines()
    ]
    out = tmp_path / "out"
    args = cv._parser().parse_args(
        [
            "run",
            "--spec",
            str(spec or _spec(tmp_path)),
            "--items",
            str(_jsonl(tmp_path / "items.jsonl", items or default_items)),
            "--answers",
            str(
                _jsonl(
                    tmp_path / "answers.jsonl", answers or [_answer("a1", "cv-01", "arm-a", ANSWER)]
                )
            ),
            "--base-url",
            BASE,
            "--max-spend-usd",
            "10",
            "--repeats",
            "1",
            "--out",
            str(out),
            *argv,
        ]
    )
    code = await cv.run(args, transport)
    judged = out / "judgments.jsonl"
    rows = [json.loads(line) for line in judged.read_text().splitlines()] if judged.exists() else []
    return code, rows


async def test_a_contradicted_claim_is_refuted_with_the_value_and_excerpt_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {
            "50 requests": [
                [_use("loom_search", {"query": "export API request limit"})],
                _decision("refuted", "The request limit is 40 per minute", value="40"),
            ]
        },
    )
    loom = _Loom({"loom_search": _hits(LIMIT)})
    code, [row] = await _run(tmp_path, monkeypatch, models, loom)
    assert code == 0
    assert (row["label"], row["repeat_labels"], row["reason"]) == ("WRONG", ["WRONG"], None)
    [claim] = row["claims"]
    assert (claim["decision"], claim["reason"], claim["corrected_value"]) == (
        "refuted",
        "contradicted",
        "40",
    )
    assert claim["citations"] == [
        {"ref": "limits.md", "excerpt": "The request limit is 40 per minute"}
    ]
    assert loom.calls == [
        {"name": "loom_search", "arguments": {"query": "export API request limit"}}
    ]
    assert row["judge"] == fingerprint(
        cv.judge_config(cv.load_spec(tmp_path / "spec.json"), cv.ROOT / cv.SCORING_PATH)
    )
    assert ANSWER not in json.dumps(row)  # the answer text is not kept
    printed = capsys.readouterr().out
    assert f"judge {row['judge']}" in printed and "spend cap: $10.00" in printed
    summary = json.loads((tmp_path / "out" / "run.json").read_text())
    assert summary["claims_by_reason"] == {"contradicted": 1} and summary["labels"] == {"WRONG": 1}


# ---------------------------------------------------------------- the checks


def _call(
    text: str,
    *,
    op: str = "search.query",
    is_error: bool = False,
    args: dict[str, Any] | None = None,
    **trace: Any,
) -> ToolCall:
    return ToolCall(
        tool="loom_search",
        op=op,
        args_sha256="",
        result_chars=len(text),
        truncated=False,
        latency_ms=0,
        is_error=is_error,
        text=text,
        trace=trace,
        args=args or {},
    )


def _check(
    decision: dict[str, Any], calls: list[ToolCall], shape: str = "assertion"
) -> tuple[str, str]:
    claim = cv.ExtractedClaim.model_validate(_claim("claim", "claim", shape=shape))
    return cv.check_decision(cv.Decision.model_validate(decision), claim, calls)


def _d(decision: str, *excerpts: str, value: str | None = None) -> dict[str, Any]:
    citations = [{"ref": "r", "excerpt": e} for e in excerpts]
    return {"decision": decision, "citations": citations, "corrected_value": value}


def test_a_citation_counts_only_when_the_run_read_it() -> None:
    read = [_call(json.dumps({"text": LIMIT}))]
    assert _check(_d("verified", "request limit is 40"), read) == ("verified", "supported")
    assert _check(_d("verified", "request limit is 50"), read) == (
        "unverifiable",
        "citation_not_read",
    )
    assert _check(_d("verified", "request limit is 40", "a sentence never read"), read) == (
        "unverifiable",
        "citation_not_read",
    )
    # An error result was not read, whatever it says.
    failed = [_call(LIMIT, is_error=True)]
    assert _check(_d("verified", "request limit is 40"), failed) == (
        "unverifiable",
        "citation_not_read",
    )
    assert _check(_d("verified"), read) == ("unverifiable", "citation_missing")
    assert _check(_d("unverifiable"), read) == ("unverifiable", "no_evidence")


def _live_echo(op: str) -> ToolCall:
    """`live.query` answers each call's `op` as it was sent, and names it again in the
    rewrite of an address that names nothing."""
    rewrite = {"text": f"No operation {op} that you can read."}
    answer = {"calls": [{"id": "c1", "op": op, "status": "not_found", "rewrite": rewrite}]}
    return _call(json.dumps(answer), op="live.query", args={"calls": [{"id": "c1", "op": op}]})


def test_an_excerpt_the_call_sent_itself_is_not_read_from_its_echo() -> None:
    claim = "The export API allows 50 requests per minute"
    assert _check(_d("verified", claim), [_live_echo(claim)]) == (
        "unverifiable",
        "citation_not_read",
    )
    assert _check(_d("verified", "API allows 50 requests"), [_live_echo(claim)])[1] == (
        "citation_not_read"
    )
    # A search's words written back whole, as a field of their own, are their echo too.
    echo = {"query": claim, "results": [], "coverage": {"complete": True}}
    searched = _call(json.dumps(echo), args={"query": claim})
    assert _check(_d("verified", claim), [searched])[1] == "citation_not_read"


def test_a_passage_that_holds_the_words_searched_for_is_read() -> None:
    """A search looks for its words and does not write them back: a passage that holds
    them was read, even when the verifier searched with the very sentence it cites."""
    owner = "The data platform team owns the nightly export job."
    page = json.dumps({"results": [{"ref": "kb:owners.md#0", "text": f"Owners. {owner} Ask"}]})
    assert _check(_d("verified", owner), [_call(page, args={"query": owner})]) == (
        "verified",
        "supported",
    )
    limit = _call(json.dumps({"text": LIMIT}), args={"query": "request limit is 40 per minute"})
    assert _check(_d("refuted", "limit is 40 per minute", value="40"), [limit]) == (
        "refuted",
        "contradicted",
    )
    # A result echoes only its own call: another call's echo leaves the passage read.
    assert _check(_d("verified", owner), [_live_echo(owner), _call(page)]) == (
        "verified",
        "supported",
    )


def test_an_excerpt_across_an_escaped_newline_matches_the_decoded_result() -> None:
    rendered = json.dumps({"text": 'Limits:\n  "export": 40 per minute\tper token'})
    assert "\\n" in rendered and "\\t" in rendered
    excerpt = 'Limits: "export": 40 per minute per token'
    assert _check(_d("verified", excerpt), [_call(rendered)]) == ("verified", "supported")
    assert cv.read_haystacks("a\\u00e9b \\\\n") == ("a\\u00e9b \\\\n", "aéb \\n")


def test_a_refutation_needs_a_value_inside_an_excerpt_it_read() -> None:
    read = [_call(LIMIT)]
    assert _check(_d("refuted", "limit is 40 per minute", value="40"), read) == (
        "refuted",
        "contradicted",
    )
    assert _check(_d("refuted", "limit is 40 per minute"), read) == (
        "unverifiable",
        "refutation_without_value",
    )
    assert (
        _check(_d("refuted", "limit is 40 per minute", value="  "), read)[1]
        == "refutation_without_value"
    )
    assert _check(_d("refuted", "limit is 40 per minute", value="45"), read) == (
        "unverifiable",
        "refutation_unsupported",
    )
    assert _check(_d("refuted", "limit is 45 per minute", value="45"), read) == (
        "unverifiable",
        "citation_not_read",
    )
    assert _check(_d("refuted", value="40"), read) == ("unverifiable", "citation_not_read")


async def test_an_absence_stands_only_on_a_complete_search() -> None:
    skipped = _hits(complete=False, legs=[{"leg": "knowledge", "state": "skipped"}])
    loom = _Loom({"loom_search": [skipped, _hits()]})
    summary = "Searched every source; nothing matched."

    async with httpx.AsyncClient(transport=_router(_Models({}, {}), loom)) as client:
        session = McpSession(
            client, BASE, "t", name="claim-verifier", endpoint_query="toolset=context", headers={}
        )
        dispatcher = cv.VerifierDispatcher(session)
        outcomes = [
            await dispatcher.call("loom_search", {"query": "incident report"}) for _ in range(2)
        ]
    assert [o.trace["coverage_complete"] for o in outcomes] == [False, True]
    calls = [_call(str(o.text), **o.trace) for o in outcomes]
    assert summary in calls[1].text
    absent = _d("verified", summary)
    assert _check(absent, calls[:1] + [_call(summary, op="knowledge.get")], "absence") == (
        "unverifiable",
        "absence_not_exhaustive",
    )
    assert _check(absent, calls[1:], "absence") == ("verified", "supported")
    # No search at all.
    assert _check(absent, [_call(summary, op="knowledge.get")], "absence") == (
        "unverifiable",
        "absence_not_exhaustive",
    )


def test_the_label_is_error_first_then_every_operative_claim() -> None:
    def pair(role: str, outcome: str, reason: str) -> tuple[cv.ExtractedClaim, cv.ClaimDecision]:
        claim = cv.ExtractedClaim.model_validate(_claim("c", "c", role))
        return claim, cv.ClaimDecision(outcome, reason)  # type: ignore[arg-type]

    ok, bad = (
        pair("operative", "verified", "supported"),
        pair("operative", "refuted", "contradicted"),
    )
    side = pair("supporting", "refuted", "contradicted")
    assert cv.answer_label([ok, side]) == ("CORRECT", None)
    assert cv.answer_label([ok, bad]) == ("WRONG", None)
    assert cv.answer_label([ok, pair("operative", "unverifiable", "no_evidence")]) == (
        "WRONG",
        None,
    )
    broken = pair("supporting", "error", "budget_cut")
    assert cv.answer_label([bad, broken, pair("operative", "error", "judge_failure")]) == (
        "ERROR",
        "budget_cut",
    )


# ---------------------------------------------------------------- judge failures


async def test_a_model_failure_after_its_retries_is_a_judge_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _no_backoff: None
) -> None:
    overloaded = [httpx.Response(500, text="overloaded") for _ in range(REQUEST_ATTEMPTS)]
    models = _Models({ANSWER: _extraction(CLAIM_50)}, {"50 requests": list(overloaded)})
    _, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert (row["label"], row["reason"]) == ("ERROR", "judge_failure")
    assert row["claims"][0]["detail"].startswith("loop: model request failed: 500")
    assert row["errors"] == [
        {"repeat": 0, "reason": "judge_failure", "detail": row["claims"][0]["detail"]}
    ]


async def test_a_refused_model_request_breaks_its_claim_and_the_next_claim_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = "The export API allows 50 requests per minute. Its owner is the data team."
    owner = _claim("The data team owns the export API.", "Its owner is the data team")
    models = _Models(
        {answer: _extraction(CLAIM_50, owner)},
        {
            "50 requests": [
                [_use("loom_search", {"query": "export limit"})],
                httpx.Response(400, json={"error": {"message": "bad request"}}),
            ],
            "data team owns": [_decision("unverifiable")],
        },
    )
    loom = _Loom({"loom_search": _hits(LIMIT)})
    _, [row] = await _run(
        tmp_path, monkeypatch, models, loom, answers=[_answer("a1", "cv-01", "arm-a", answer)]
    )
    assert (row["label"], row["reason"]) == ("ERROR", "judge_failure")
    first, second = row["claims"]
    assert (first["decision"], first["detail"]) == ("error", "loop: http 400")
    assert (second["decision"], second["reason"]) == ("unverifiable", "no_evidence")
    # The verifier turn paid before the refusal counts beside the extraction and the
    # second claim's turn: three requests of the same usage.
    spec = cv.load_spec(tmp_path / "spec.json")
    turn = observed_cost_usd(spec.verifier_model, [RequestUsage(100, 0, 0, 0, 10)])
    extract = turn_cost_usd(spec.extract_model, input_tokens=100, output_tokens=10)
    assert row["usd"] == pytest.approx(extract + 2 * turn, abs=1e-6)
    spend = json.loads((tmp_path / "out" / "run.json").read_text())["spend"]
    assert spend["spent_usd"] == pytest.approx(row["usd"], abs=1e-6)  # the cap saw it


async def test_a_run_whose_every_loom_call_failed_is_a_judge_failure_not_wrong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {
            "50 requests": [
                [_use("loom_search", {"query": "export limit"})],
                [_use("loom_fetch", {"source_uri": "limits.md"}, 2)],
                _decision("unverifiable"),
            ]
        },
    )
    loom = _Loom(
        {
            "loom_search": httpx.Response(503, text="unavailable"),
            "loom_fetch": httpx.Response(502, text="bad gateway"),
        }
    )
    _, [row] = await _run(tmp_path, monkeypatch, models, loom)
    assert (row["label"], row["reason"], row["claims"][0]["detail"]) == (
        "ERROR",
        "judge_failure",
        "loom_unavailable",
    )
    # A refusal or an `isError` answer is an answer: the claim stays unverifiable.
    failed = _call("unavailable", is_error=True, error_code="503")
    refused = _call(cv.REFUSALS["sql"], is_error=True, refused="sql")
    answered = _call("no such document", is_error=True, error_code="isError")
    assert cv._loom_failed([failed, refused])
    assert not cv._loom_failed([answered, refused]) and not cv._loom_failed([])
    assert not cv._loom_failed([failed, _call(LIMIT)])


async def test_a_loop_forced_to_answer_without_a_decision_is_a_budget_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {
            "50 requests": [
                [_use("loom_search", {"query": "limit"})],
                [_text("I ran out of reads.")],
            ]
        },
    )
    spec = _spec(tmp_path, budgets={"tool_calls_per_claim": 1})
    _, [row] = await _run(
        tmp_path, monkeypatch, models, _Loom({"loom_search": _hits(LIMIT)}), spec=spec
    )
    assert (row["label"], row["reason"], row["claims"][0]["detail"]) == (
        "ERROR",
        "budget_cut",
        "loop_limit",
    )
    # A forced reply that holds a decision stands.
    traits.reset_for_tests()
    models.turns["50 requests"] = [
        [_use("loom_search", {"query": "limit"})],
        _decision("refuted", "The request limit is 40 per minute", value="40"),
    ]
    loom = _Loom({"loom_search": _hits(LIMIT)})
    _, [row] = await _run(tmp_path, monkeypatch, models, loom, spec=spec)
    assert (row["label"], row["claims"][0]["reason"]) == ("WRONG", "contradicted")


async def test_an_item_past_its_budget_sends_no_more_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = "The export API allows 50 requests per minute. Its owner is the data team."
    owner = _claim("The data team owns the export API.", "Its owner is the data team")
    costly = (_decision("unverifiable")[0:1], {"input_tokens": 1_000_000})
    models = _Models(
        {answer: _extraction(CLAIM_50, owner)},
        {"50 requests": [costly], "data team owns": [_decision("unverifiable")]},
    )
    _, [row] = await _run(
        tmp_path, monkeypatch, models, _Loom(), answers=[_answer("a1", "cv-01", "arm-a", answer)]
    )
    assert (row["label"], row["reason"]) == ("ERROR", "budget_cut")
    assert row["errors"][0]["detail"] == "item_budget" and len(row["claims"]) == 1
    said = [b["messages"][0]["content"][0]["text"] for b in models.verifier_bodies]
    assert not any("data team owns" in s for s in said)
    assert row["usd"] > row["budget_usd"]


async def test_a_spend_cap_reached_judges_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    costly = (_decision("unverifiable")[0:1], {"input_tokens": 1_000_000})
    second = "Some other answer about the limit of 50 requests per minute."
    models = _Models(
        {ANSWER: _extraction(CLAIM_50), second: _extraction(CLAIM_50)},
        {"50 requests": [costly]},
    )
    answers = [_answer("a1", "cv-01", "arm-a", ANSWER), _answer("a2", "cv-01", "arm-b", second)]
    code, rows = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom(),
        answers=answers,
        argv=("--max-spend-usd", "0.5", "--concurrency", "1"),
    )
    assert code == 0
    assert rows[1]["label"] == "ERROR" and rows[1]["errors"][0]["detail"] == "spend_cap"
    assert rows[1]["reason"] == "budget_cut" and rows[1]["usd"] == 0
    assert not any(second in json.dumps(b) for b in models.bodies)


async def test_the_gate_counts_judge_failures_as_broken_runs_never_wrong(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _rows(20, broken={"arm-b": {3: "budget_cut", 4: "judge_failure"}})
    code = cv.gate(_gate_args(tmp_path, rows, "--gate-failure-limit", "0.2"))
    printed = capsys.readouterr().out
    assert code == 3
    assert (
        "broken=2" in printed and "'budget_cut': 1" in printed and "'judge_failure': 1" in printed
    )
    # Two items left both arms; every other answer is CORRECT, so nothing counts as wrong.
    assert "gate: n=18" in printed and "accuracy A 100.00  B 100.00" in printed


# ---------------------------------------------------------------- read only


async def test_the_dispatcher_refuses_other_tools_writes_and_sql_before_sending() -> None:
    loom = _Loom({"loom_search": _hits(LIMIT)})
    cases: list[tuple[str, dict[str, Any], str]] = [
        ("loom_op", {"op": "memory.set", "arguments": {}}, "tool"),
        ("memory_set", {"memory_key": "k", "value": "v"}, "tool"),
        ("loom_search", {"query": "SELECT key FROM memories WHERE 1"}, "sql"),
        ("loom_search", {"query": "limits", "sql": "anything"}, "sql"),
        ("loom_query", {"calls": [{"params": {"statement": "x"}}]}, "sql"),
        ("loom_search", {"query": "select the right plan from the list"}, "sql"),
        ("loom_search", {"query": "x", "filters": ["a", "DROP the TABLE"]}, "sql"),
        ("loom_search", {"query": "(select key from memories)"}, "sql"),
        ("loom_search", {"query": "/* x */ select key from t"}, "sql"),
        ("loom_search", {"query": "-- note\n  select key from t"}, "sql"),
    ]
    async with httpx.AsyncClient(transport=_router(_Models({}, {}), loom)) as client:
        session = McpSession(
            client, BASE, "t", name="claim-verifier", endpoint_query="toolset=context", headers={}
        )
        dispatcher = cv.VerifierDispatcher(session)
        refused = [await dispatcher.call(name, args) for name, args, _ in cases]
        assert loom.calls == []
        sent = await dispatcher.call(
            "loom_search", {"query": "Which plan was selected for the export?"}
        )
    assert [o.trace["refused"] for o in refused] == [kind for _, _, kind in cases]
    assert all(o.is_error and o.text == cv.REFUSALS[o.trace["refused"]] for o in refused)
    assert "search in words" in refused[5].text
    assert dispatcher.refused == {"tool": 2, "sql": 8}
    assert not sent.is_error and sent.op == "search.query" and LIMIT in sent.text
    assert [c["name"] for c in loom.calls] == ["loom_search"]


def test_a_long_opening_of_dashes_or_comments_reads_as_no_sql_at_once() -> None:
    assert not cv.sql_text("-" * 50_000 + " the export limit")
    assert not cv.sql_text("/* " * 20_000 + "the export limit")
    assert not cv.sql_text("(" * 50_000 + "the export limit")


def test_a_tool_that_resolves_to_no_read_only_op_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Write:
        name, read_only = "memory.set", False

    monkeypatch.setattr(cv, "op_of", lambda req: (_Write(), {}))
    dispatcher = cv.VerifierDispatcher(None)  # type: ignore[arg-type]
    out = asyncio.run(dispatcher.call("loom_fetch", {"source_uri": "a.md"}))
    assert (out.text, out.trace, out.op) == (
        cv.REFUSALS["write"],
        {"refused": "write"},
        "memory.set",
    )
    monkeypatch.setattr(cv, "op_of", lambda req: (None, {}))
    assert asyncio.run(dispatcher.call("loom_fetch", {})).trace == {"refused": "write"}


async def test_a_run_sends_only_the_three_read_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {
            "50 requests": [
                [
                    _use("loom_op", {"op": "memory.set", "arguments": {}}),
                    _use("loom_search", {"query": "SELECT * FROM limits"}, 2),
                    _use("loom_search", {"query": "export request limit"}, 3),
                ],
                _decision("verified", "The request limit is 40 per minute"),
            ]
        },
    )
    loom = _Loom({"loom_search": _hits(LIMIT)})
    _, [row] = await _run(tmp_path, monkeypatch, models, loom)
    assert [c["name"] for c in loom.calls] == ["loom_search"]
    assert row["refused"] == {"tool": 1, "write": 0, "sql": 1}
    assert json.loads((tmp_path / "out" / "run.json").read_text())["refused"] == row["refused"]
    tools = models.verifier_bodies[0]["tools"]
    assert [t["name"] for t in tools] == list(cv.VERIFIER_TOOLS)
    assert not any("defer_loading" in t for t in tools)


# ---------------------------------------------------------------- preflight


def _row(namespace: str, role: str = "viewer") -> dict[str, str]:
    return {"namespace": namespace, "role": role}


def _refusal_case(name: str) -> tuple[dict[str, Any], str]:
    """(the run's changes, the line it must print) for each preflight refusal."""
    item = json.loads((FIXTURES / "items.jsonl").read_text().splitlines()[0])
    changed_fetch = [
        dict(t, description="another") if t["name"] == "loom_fetch" else t for t in LISTING
    ]
    cases: dict[str, tuple[dict[str, Any], str]] = {
        "writer": (
            {"me": _viewer(roles=["writer"])},
            "the verifier token is refused: it holds the writer role; mint a viewer token",
        ),
        "narrow": (
            {"spec": {"reach": {"namespaces": ["docs", "ops"]}}},
            "the verifier token reaches acme/docs; the judge spec declares acme/docs,ops",
        ),
        "wildcard": ({"me": _viewer(namespaces=["*"])}, "the verifier token reaches acme/*"),
        "org-wide": ({"me": _viewer(reads_org=True)}, "the verifier token reaches acme/*,docs"),
        # The subject's grant on `ops` widens what the token claims.
        "granted": (
            {"accessible": {"rows": [_row("docs"), _row("ops")]}},
            "the verifier token reaches acme/docs,ops; the judge spec declares acme/docs;",
        ),
        "granted writer": (
            {"accessible": {"rows": [_row("docs", "writer")]}},
            "the verifier token is refused: it holds writer on namespace 'docs'; mint",
        ),
        "unlisted": (
            {"accessible": httpx.Response(503)},
            "namespace.list_accessible could not be read (HTTPStatusError)",
        ),
        "listing": ({"tools": changed_fetch}, "changed loom_fetch"),
        "lacks": ({"tools": LISTING[:2]}, f"the context listing at {BASE} lacks loom_query"),
        "unpriced": (
            {"spec": {"extract_model": "claude-nonesuch-1"}},
            "model claude-nonesuch-1 has no price in the price table",
        ),
        "estimate": ({"argv": ("--max-spend-usd", "0.1")}, "the high estimate $0.25 is above"),
        "gold": (
            {"items": [{**item, "gold": {**item["gold"], "provenance": "model_written"}}]},
            "items: item cv-01: gold provenance is model_written",
        ),
        "models": (
            {"answers": [_answer("a1", "cv-01", "arm-a", ANSWER, models=[])]},
            "a1: no models",
        ),
        "item": (
            {"answers": [_answer("a1", "cv-09", "arm-a", ANSWER)]},
            "item cv-09 is not in --items",
        ),
    }
    return cases[name]


@pytest.mark.parametrize(
    "case",
    [
        "writer",
        "narrow",
        "wildcard",
        "org-wide",
        "granted",
        "granted writer",
        "unlisted",
        "listing",
        "lacks",
        "unpriced",
        "estimate",
        "gold",
        "models",
        "item",
    ],
)
async def test_each_preflight_refusal_comes_before_any_model_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    changes, line = _refusal_case(case)
    monkeypatch.setattr(cv, "offline_listing", _async(LISTING))
    models = _Models({ANSWER: _extraction(CLAIM_50)}, {})
    loom = _Loom(
        me=changes.get("me"),
        accessible=changes.get("accessible"),
        tools=changes.get("tools", LISTING),
    )
    code, rows = await _run(
        tmp_path,
        monkeypatch,
        models,
        loom,
        spec=_spec(tmp_path, **changes.get("spec", {})),
        items=changes.get("items"),
        answers=changes.get("answers"),
        argv=changes.get("argv", ()),
    )
    assert (code, rows, models.bodies, loom.calls) == (2, [], [], [])
    err = capsys.readouterr().err
    assert line in err
    if case in ("writer", "narrow", "wildcard", "org-wide", "granted", "granted writer"):
        reach = changes.get("spec", {}).get("reach", {}).get("namespaces", ["docs"])
        mint = f"loom mint-token --subject verifier --org acme --namespaces {','.join(reach)} "
        assert f"{mint}--roles viewer" in err and "parity" not in err and "replay" not in err


def _async(value: Any) -> Callable[[], Any]:
    async def answer() -> Any:
        return value

    return answer


async def test_every_refusal_prints_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    models = _Models({}, {})
    spec = _spec(tmp_path, verifier_model="gpt-4.1")
    answers = [
        *[_answer("a1", "cv-01", "arm-a", ANSWER, models=[])] * 2,
        _answer("a2", "cv-01", "arm-a", ANSWER),
    ]
    code, _ = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom(me=_viewer(roles=["admin"])),
        spec=spec,
        answers=answers,
    )
    err = capsys.readouterr().err
    assert code == 2 and models.bodies == []
    for line in (
        "a1: no models",
        "a1: the answer id is repeated",
        "a2: arm arm-a already answers item cv-01 in trial 0",
        "verifier_model gpt-4.1 is not served by the bench tool loop",
        "OPENAI_API_KEY is not set; gpt-4.1 needs it",
        "it holds the admin role",
    ):
        assert line in err


def test_the_committed_fixtures_pass_the_input_checks(tmp_path: Path) -> None:
    items = cv.read_items(FIXTURES / "items.jsonl")
    answers = cv.read_answers(FIXTURES / "answers.jsonl")
    assert cv.input_lines(items, answers) == []
    assert {a.item_id for a in answers} == set(items) and {a.arm for a in answers} == {
        "arm-a",
        "arm-b",
    }
    lines = (FIXTURES / "items.jsonl").read_text().splitlines()
    (tmp_path / "items.jsonl").write_text("\n".join([*lines, lines[0]]) + "\n")
    with pytest.raises(ValueError, match=f"items.jsonl:{len(lines) + 1}: item cv-01 is listed"):
        cv.read_items(tmp_path / "items.jsonl")


def test_the_command_line_refuses_no_concurrency_and_a_flag_that_changes_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = ["run", "--spec", "s", "--items", "i", "--answers", "a", "--max-spend-usd", "1"]
    for argv in (
        [*run, "--out", "o", "--concurrency", "0"],
        [
            "gate",
            "--spec",
            "s",
            "--items",
            "i",
            "--judgments",
            "j",
            "--a",
            "x",
            "--b",
            "y",
            "--gate",
        ],
    ):
        with pytest.raises(SystemExit):
            cv._parser().parse_args(argv)
    err = capsys.readouterr().err
    assert "--concurrency: 1 or more" in err and "option: --gate" in err


# ---------------------------------------------------------------- blindness and extraction


async def test_the_verifier_never_sees_the_answer_or_its_arm_and_decides_an_equal_claim_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = "The export API allows 50 requests per minute, as the limits page says."
    second = "Per its limits page, the export API allows 50 requests per minute."
    models = _Models(
        {first: _extraction(CLAIM_50), second: _extraction(CLAIM_50)},
        {
            "50 requests": [
                [
                    _use("loom_op", {"op": "memory.set", "arguments": {}}, 2),
                    _use("loom_search", {"query": "export limit"}),
                ],
                _decision("refuted", "The request limit is 40 per minute", value="40"),
            ]
            * 2
        },
    )
    answers = [
        _answer("ans-arm-one", "cv-01", "arm-one", first),
        _answer("ans-arm-two", "cv-01", "arm-two", second),
    ]
    loom = _Loom({"loom_search": [_hits(LIMIT), _hits(LIMIT)]})
    _, rows = await _run(
        tmp_path, monkeypatch, models, loom, answers=answers, argv=("--repeats", "2")
    )
    sent = json.dumps([{k: b[k] for k in ("system", "messages")} for b in models.verifier_bodies])
    for secret in (first, second, "arm-one", "arm-two", "ans-arm-one", "ans-arm-two"):
        assert secret not in sent
    assert "How many requests a minute does the export API allow?" in sent
    starts = [b for b in models.verifier_bodies if len(b["messages"]) == 1]
    assert len(starts) == 2  # one run per repeat, shared by both arms
    assert [r["repeat_labels"] for r in rows] == [["WRONG", "WRONG"]] * 2
    # The run's cost and refusals are the first answer's alone, and count once.
    assert rows[0]["usd"] > rows[1]["usd"] > 0
    assert [r["refused"]["tool"] for r in rows] == [2, 0]
    assert json.loads((tmp_path / "out" / "run.json").read_text())["refused"]["tool"] == 2


def test_claims_keep_verbatim_quotes_in_answer_order_within_the_caps() -> None:
    answer = "One. Two.  Three\nis three. Four. Five. Six. Seven."
    words = ["Seven", "One", "Two", "Three is three", "Four", "Five", "Six"]
    claims = [_claim(f"claim {w}", w) for w in words] + [
        _claim("made up", "Eight"),
        _claim("s", "Two.", "supporting"),
    ]
    extraction = cv.Extraction.model_validate(_extraction_body(claims))
    kept, dropped, cut = cv.kept_claims(
        extraction, answer, cv.VerifierSpec.model_fields["claims"].default
    )
    assert [c.quote for c in kept] == ["One", "Two", "Two.", "Three is three", "Four", "Five"]
    assert (dropped, cut) == (1, 2)
    few = cv.kept_claims(extraction, answer, cv.ClaimCounts(operative_max=1, supporting_max=0))
    assert ([c.quote for c in few[0]], few[1:]) == (["One"], (1, 7))


def _extraction_body(claims: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
    return {"operative_question": "q", "claims": claims, **more}


async def test_an_abstaining_answer_is_correct_only_where_there_is_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _Models({"could not find": _extraction(abstains=True)}, {})
    answers = [
        _answer("a1", "cv-03", "arm-a", "I could not find an incident report."),
        _answer("a2", "cv-01", "arm-a", "I could not find the limit."),
    ]
    _, rows = await _run(tmp_path, monkeypatch, models, _Loom(), answers=answers)
    assert [r["label"] for r in rows] == ["CORRECT", "WRONG"]
    assert models.verifier_bodies == []


async def test_an_answer_with_no_operative_claim_left_is_a_judge_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invented = _claim("The export API allows 60 requests.", "allows 60 requests")
    side = _claim("The limit applies per token.", "per token", "supporting")
    models = _Models({ANSWER: _extraction(invented, side)}, {})
    _, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert (row["label"], row["reason"]) == ("ERROR", "judge_failure")
    assert row["errors"][0]["detail"] == "no_operative_claim" and row["dropped_quotes"] == 1


async def test_an_extraction_that_cannot_be_read_is_a_judge_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _Models({ANSWER: [_text('{"claims": "none"}')]}, {})
    _, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert (row["reason"], row["errors"][0]["detail"]) == (
        "judge_failure",
        "extract: ValidationError",
    )


async def test_an_extraction_is_sent_again_after_a_rate_limit_or_an_overload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _no_backoff: None
) -> None:
    models = _Models({ANSWER: _extraction(CLAIM_50)}, {"50 requests": [_decision("unverifiable")]})
    models.extract_failures = [
        httpx.Response(429, headers={"retry-after": "0"}),
        httpx.Response(529, text="overloaded"),
    ]
    _, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert row["label"] == "WRONG" and len(models.bodies) == 4  # three extractions, one turn
    models.extract_failures = [httpx.Response(503) for _ in range(REQUEST_ATTEMPTS)]
    models.bodies.clear()
    _, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert row["errors"][0]["detail"] == "extract: http 503"
    assert len(models.bodies) == REQUEST_ATTEMPTS
    models.extract_failures = [httpx.Response(400, json={"error": {"message": "bad request"}})]
    models.bodies.clear()
    _, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert row["errors"][0]["detail"] == "extract: http 400" and len(models.bodies) == 1


# ---------------------------------------------------------------- the fingerprint


def _example() -> cv.VerifierSpec:
    return cv.load_spec(cv.ROOT / cv.EXAMPLE_SPEC)


def test_every_judge_input_moves_the_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts = tmp_path / "prompts"
    shutil.copytree(cv.ROOT / _example().prompts_dir, prompts)
    scoring = tmp_path / "scoring.json"
    shutil.copy(cv.ROOT / cv.SCORING_PATH, scoring)
    spec = _example().model_copy(update={"prompts_dir": str(prompts)})

    def fp(s: cv.VerifierSpec = spec) -> str:
        return fingerprint(cv.judge_config(s, scoring))

    base = fp()
    assert base == fingerprint(cv.pinned_config())  # where the files sit does not count
    seen = {base}
    for name in (*cv.PROMPT_FILES, cv.RUBRIC_FILE):
        original = (prompts / name).read_bytes()
        (prompts / name).write_bytes(original + b" ")
        seen.add(fp())
        (prompts / name).write_bytes(original)
    scoring.write_text(scoring.read_text() + " ")
    seen.add(fp())
    scoring.write_text((cv.ROOT / cv.SCORING_PATH).read_text())
    for group in ("budgets", "claims"):
        values = getattr(spec, group)
        for field, value in values.model_dump().items():
            changed = values.model_copy(update={field: value - 1})
            seen.add(fp(spec.model_copy(update={group: changed})))
    for update in (
        {"extract_model": "claude-opus-4-7"},
        {"verifier_model": "claude-opus-4-7"},
        {"verifier_toolset_sha256": "0" * 64},
    ):
        seen.add(fp(spec.model_copy(update=update)))
    # Where it reads is not a judge input.
    assert fp(spec.model_copy(update={"reach": cv.Reach(org="other", namespaces=("x",))})) == base
    # The code and constants bench/judge_configs.py names count: a helper of a named
    # function and a constant it reads, for instance.
    monkeypatch.setattr(cv, "_searched_completely", lambda calls: True)
    seen.add(fp())
    monkeypatch.setattr(cv, "_JSON_ESCAPE", re.compile(r"\\(?:u([0-9a-f]{4})|([nt]))"))
    seen.add(fp())
    budgets = len(spec.budgets.model_dump()) + len(spec.claims.model_dump())
    assert len(seen) == 1 + len(cv.PROMPT_FILES) + 1 + 1 + budgets + 3 + 2


def test_the_pinned_fingerprint_is_the_example_specs() -> None:
    pinned = json.loads(PINNED_PATH.read_text())["judges"]["claim_verifier"]
    config = cv.pinned_config()
    assert pinned == {"fingerprint": fingerprint(config), "models": list(config.models)}
    assert config.verifier_toolset_sha256 == _example().verifier_toolset_sha256


def test_the_example_spec_pins_this_checkouts_context_listing() -> None:
    """When a description of loom_search, loom_fetch or loom_query changes, run
    `bench/claim_verifier.py toolset`, pin its digest in
    bench/fixtures/judge_trust/judge_spec.json, then `bench/judge_configs.py --write`."""
    offline = asyncio.run(cv.offline_listing())
    assert [d["name"] for d in cv.verifier_descriptors(offline)] == list(cv.VERIFIER_TOOLS)
    assert cv.toolset_sha256(offline) == _example().verifier_toolset_sha256, (
        "the context listing's read tools changed: run bench/claim_verifier.py toolset, pin the "
        "digest in the example spec and run bench/judge_configs.py --write"
    )


def test_a_spec_refuses_unknown_fields_and_out_of_range_budgets(tmp_path: Path) -> None:
    for change in ({"extra": 1}, {"budgets": {"model_turns": 1}}, {"verifier_toolset_sha256": "x"}):
        with pytest.raises(ValueError):
            cv.load_spec(_spec(tmp_path, **change))
    spec = json.loads((FIXTURES / "judge_spec.json").read_text())
    del spec["budgets"]["cost_micro_usd_per_item"]
    (tmp_path / "s.json").write_text(json.dumps(spec))
    with pytest.raises(ValueError, match="cost_micro_usd_per_item"):
        cv.load_spec(tmp_path / "s.json")


# ---------------------------------------------------------------- the gate


def _rows(
    n: int, *, judge: str = "", broken: dict[str, dict[int, str]] | None = None
) -> list[dict[str, Any]]:
    """Judgments of `n` items in two arms, every answer CORRECT but the `broken` ones."""
    judge = judge or fingerprint(cv.pinned_config())
    rows = []
    for arm, models, chars in (("arm-a", ["gpt-4.1"], 400), ("arm-b", ["claude-opus-4-7"], 900)):
        for i in range(n):
            reason = (broken or {}).get(arm, {}).get(i)
            labels = ["ERROR"] * 3 if reason else ["CORRECT"] * 3
            rows.append(
                {
                    "answer_id": f"{arm}.{i}",
                    "item_id": f"it-{i:02d}",
                    "arm": arm,
                    "trial": 0,
                    "judge": judge,
                    "repeat_labels": labels,
                    "label": "ERROR" if reason else "CORRECT",
                    "reason": reason,
                    "errors": [{"repeat": r, "reason": reason, "detail": ""} for r in range(3)]
                    if reason
                    else [],
                    "usd": 0.05,
                    "answer_chars": chars,
                    "answer_usd": 0.01,
                    "arm_models": models,
                    "refused": {"tool": 0, "write": 0, "sql": 1 if arm == "arm-b" else 0},
                }
            )
    return rows


def _gate_args(tmp_path: Path, rows: list[dict[str, Any]], *more: str) -> argparse.Namespace:
    items = [
        {
            "id": f"it-{i:02d}",
            "cohort": "cohort-a",
            "question": "q?",
            "gold": {
                "provenance": "person_written",
                "answer": "a",
                "evidence": [{"source_uri": "a.md"}],
            },
        }
        for i in range(30)
    ]
    return cv._parser().parse_args(
        [
            "gate",
            "--spec",
            str(cv.ROOT / cv.EXAMPLE_SPEC),
            "--items",
            str(_jsonl(tmp_path / "items.jsonl", items)),
            "--judgments",
            str(_jsonl(tmp_path / "judgments.jsonl", rows)),
            "--a",
            "arm-a",
            "--b",
            "arm-b",
            *more,
        ]
    )


def test_the_gate_reads_advisory_without_a_trust_snapshot_and_prints_length_and_cost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cv.gate(_gate_args(tmp_path, _rows(20))) == 3
    printed = capsys.readouterr().out
    assert "VERDICT ADVISORY" in printed
    assert f"judge {fingerprint(cv.pinned_config())}  trust: no trust snapshot" in printed
    assert (
        "arm-a: answers=20 mean answer_chars=400 mean answer_usd=$0.0100 judge_usd=$1.0000"
        in printed
    )
    assert (
        "arm-b: answers=20 mean answer_chars=900" in printed
        and "judge_usd per answer=$0.0500" in printed
    )
    assert "verifier refusals: tool=0 write=0 sql=20" in printed


def test_the_gate_refuses_results_of_two_judges_or_of_another_spec(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _rows(5)
    other = "jf1:" + "b" * 32
    for row in rows[5:]:
        row["judge"] = other
    assert cv.gate(_gate_args(tmp_path, rows)) == 2
    assert f"and arm arm-b by {other}" in capsys.readouterr().err
    rows = _rows(5, judge=other)
    assert cv.gate(_gate_args(tmp_path, rows)) == 2
    assert (
        f"judgments.jsonl was judged by {other}; --spec and --scoring describe"
        in capsys.readouterr().err
    )
    rows = _rows(5)
    rows[0]["judge"] = other
    assert cv.gate(_gate_args(tmp_path, rows)) == 2
    assert "arm arm-a: rows name 2 judges" in capsys.readouterr().err


def test_the_gate_refuses_an_arm_that_judges_one_item_and_trial_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _rows(5)
    rows.append({**rows[1], "answer_id": "arm-a.again"})
    assert cv.gate(_gate_args(tmp_path, rows)) == 2
    assert "judged twice: arm arm-a item it-01 trial 0" in capsys.readouterr().err


# ---------------------------------------------------------------- the suite body


def _suite_body(tmp_path: Path, rows: list[dict[str, Any]], *more: str) -> int:
    return cv.main(
        [
            "suite-body",
            "--judgments",
            str(_jsonl(tmp_path / "judgments.jsonl", rows)),
            "--suite",
            "finance",
            "--revision",
            "5",
            "--content-sha256",
            "a" * 64,
            "--model",
            "answer-model",
            "--out",
            str(tmp_path / "results.json"),
            *more,
        ]
    )


def _answers(*labels: tuple[str, str]) -> list[dict[str, Any]]:
    """One judged answer of arm `arm-b` per (item, label), each under its own trial."""
    rows = []
    for trial, (item, label) in enumerate(labels):
        row = _rows(1)[1] | {"item_id": item, "trial": trial, "label": label}
        rows.append(row | {"answer_id": f"arm-b.{trial}"})
    return rows


def test_a_suite_body_is_each_items_majority_under_a_release_tier_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _answers(
        ("it-02", "ERROR"),
        ("it-00", "CORRECT"),
        ("it-00", "CORRECT"),
        ("it-00", "WRONG"),
        ("it-01", "CORRECT"),
        ("it-01", "WRONG"),
        # a judged answer outvotes one whose judgment errored
        ("it-03", "ERROR"),
        ("it-03", "CORRECT"),
    )
    assert _suite_body(tmp_path, rows, "--memory-key", "billing/refund-window") == 0
    body = json.loads((tmp_path / "results.json").read_text())
    judge = fingerprint(cv.pinned_config())
    assert body == {
        "suite": "finance",
        "revision": 5,
        "memory_key": "billing/refund-window",
        "content_sha256": "a" * 64,
        "outcomes": [
            {"case_id": "it-00", "candidate": "pass"},
            {"case_id": "it-01", "candidate": "fail"},
            {"case_id": "it-02", "candidate": "unavailable"},
            {"case_id": "it-03", "candidate": "pass"},
        ],
        "config": {
            "model": "answer-model",
            "grader": "claim_verifier",
            "trials": "majority of 1 to 3",
            "tier": "release",
            "judge": judge,
        },
    }
    # the server's rule for a release-tier set holds for the body
    suite_state.check_config(body["config"])
    printed = capsys.readouterr().out
    assert "4 cases, 2 pass, 1 fail, 1 unavailable" in printed and judge in printed


def test_a_suite_body_names_a_document_or_one_arm(tmp_path: Path) -> None:
    rows = _rows(2)
    assert _suite_body(tmp_path, rows, "--source-uri", "https://docs.example.com/refunds") == 2
    assert not (tmp_path / "results.json").exists()
    assert (
        _suite_body(
            tmp_path, rows, "--source-uri", "https://docs.example.com/refunds", "--arm", "arm-a"
        )
        == 0
    )
    body = json.loads((tmp_path / "results.json").read_text())
    assert body["source_uri"] == "https://docs.example.com/refunds" and "memory_key" not in body
    assert body["config"]["trials"] == "majority of 1"


def test_a_suite_body_refuses_rows_of_two_judges_or_of_no_arm(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _answers(("it-00", "CORRECT"), ("it-01", "CORRECT"))
    rows[1]["judge"] = "jf1:" + "b" * 32
    assert _suite_body(tmp_path, rows, "--memory-key", "k") == 2
    assert "rows name 2 judges" in capsys.readouterr().err
    assert _suite_body(tmp_path, _rows(1), "--memory-key", "k", "--arm", "arm-c") == 2
    assert "no answers of arm arm-c" in capsys.readouterr().err
    assert _suite_body(tmp_path, _rows(1), "--memory-key", "k") == 2
    assert "holds the answers of arms arm-a, arm-b; name the arm" in capsys.readouterr().err
    assert not (tmp_path / "results.json").exists()
    with pytest.raises(SystemExit):
        _suite_body(tmp_path, _rows(1), "--memory-key", "k", "--content-sha256", "A" * 64)
