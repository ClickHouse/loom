"""bench/claim_verifier.py: the claim checks, the read-only dispatcher, the preflight, a run
against a scripted model and a scripted Loom, the grounding checker, the cascade and its
abstention, the judge's fingerprint and the gate.

The Messages API, Loom, a chat completions API and a grounding checker are one
httpx.MockTransport routed by host. The model answers an extraction request (no tools) with
the scripted extraction of the answer it carries, a verifier request with the next scripted
reply of the claim in its first message, and a decision over a run's results with the next
scripted decision of that claim. Loom answers `/v1/whoami` and the `context` MCP endpoint,
with each tool's scripted result. The checker scores each pair by the rules of
bench/fixtures/judge_trust/checker_scores.json. Each keeps every request, so a test reads
exactly what the harness sent, and what it never sent.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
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
from bench.goal_records import JUDGE_FAILURE, RUN_FILES, TrialRecord, write_jsonl
from bench.judge_configs import PINNED_PATH
from server.core.hashing import sha256_text
from server.knowledge.domain import suite_state
from server.llm import traits
from server.observability.cost_accumulator import turn_cost_usd
from server.observability.judge_trust import TIERS, fingerprint

FIXTURES = cv.ROOT / "bench" / "fixtures" / "judge_trust"
LISTING: list[dict[str, Any]] = json.loads(
    (cv.ROOT / "bench" / "fixtures" / "read_surface" / "listing_context.json").read_text()
)["tools"]
BASE = "http://loom.example.test"
MODELS_HOST = "api.anthropic.com"
OPENAI_HOST = "api.openai.com"
CHECKER_HOST = "checker.example.test"
CHECKER_URL = f"http://{CHECKER_HOST}/score"
CHECKER = "checker:example@1"
LIMIT = "The request limit is 40 per minute."
LIMITS_DOC = "# Limits\n\nThe request limit is 40 per minute, counted per token."
# What a reply is scripted as: content blocks, blocks with their usage, or a response.
Reply = list[dict[str, Any]] | tuple[list[dict[str, Any]], dict[str, int]] | httpx.Response
_CLIENT = httpx.AsyncClient  # the class `_install` patches over


@pytest.fixture(autouse=True)
def _fresh_traits() -> Iterator[None]:
    traits.reset_for_tests()
    yield
    traits.reset_for_tests()


@pytest.fixture(autouse=True)
def _no_checker_or_chat_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test names the grounding checker and the chat completions host it reaches."""
    for name in (cv.GROUNDING_URL_ENV, "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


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


# What marks a decision over a verifier run's results, apart from an extraction.
DECIDE_MARK = "## The results"


class _Models:
    """The Messages API. `extractions` maps a phrase of an answer to the extraction reply;
    `turns` maps a phrase of a claim to the replies of its verifier run, in order;
    `decisions` maps a phrase of a claim to its decisions over the run's results."""

    def __init__(
        self,
        extractions: dict[str, Reply],
        turns: dict[str, list[Reply]],
        decisions: dict[str, list[Reply]] | None = None,
    ) -> None:
        self.extractions = extractions
        self.turns = {k: list(v) for k, v in turns.items()}
        self.decisions = {k: list(v) for k, v in (decisions or {}).items()}
        self.extract_failures: list[httpx.Response] = []  # answered first, in order
        self.bodies: list[dict[str, Any]] = []

    @property
    def verifier_bodies(self) -> list[dict[str, Any]]:
        return [b for b in self.bodies if "tools" in b]

    @property
    def decide_prompts(self) -> list[str]:
        return [
            b["messages"][0]["content"]
            for b in self.bodies
            if "tools" not in b and DECIDE_MARK in b["messages"][0]["content"]
        ]

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        first = body["messages"][0]["content"]
        if "tools" in body:
            said = first[0]["text"]
            reply = next(q for phrase, q in self.turns.items() if phrase in said).pop(0)
        elif DECIDE_MARK in first:
            reply = next(q for phrase, q in self.decisions.items() if phrase in first).pop(0)
        elif self.extract_failures:
            return self.extract_failures.pop(0)
        else:
            reply = next(r for phrase, r in self.extractions.items() if phrase in first)
        if isinstance(reply, httpx.Response):
            return reply
        blocks, usage = reply if isinstance(reply, tuple) else (reply, {})
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        usage = {"input_tokens": 100, "output_tokens": 10, **usage}
        return httpx.Response(200, json={"content": blocks, "stop_reason": stop, "usage": usage})


class _Chat:
    """A chat completions API: `decisions` maps a phrase of a claim to its decisions."""

    def __init__(self, decisions: dict[str, list[Reply]]) -> None:
        self.decisions = {k: list(v) for k, v in decisions.items()}
        self.bodies: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        prompt = body["messages"][-1]["content"]
        reply = next(q for phrase, q in self.decisions.items() if phrase in prompt).pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        blocks = reply[0] if isinstance(reply, tuple) else reply
        message = {"role": "assistant", "content": blocks[0]["text"]}
        usage = {"prompt_tokens": 100, "completion_tokens": 10}
        choice = {"message": message, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice], "usage": usage})


class _Checker:
    """A grounding checker reporting `identity` that scores each pair by the fixture's
    rules: the support of the first rule whose claim and passage phrases the pair holds,
    else the default. `fail` breaks every scoring request: "status" answers 500, "missing"
    leaves the last pair out, "range" answers a support of 1.3, "transport" never answers,
    "renamed" names another checker, as one restarted as another after the preflight.
    `status` answers every request, the identity request included."""

    def __init__(self, identity: str = CHECKER, *, fail: str = "", status: int = 200) -> None:
        rules = json.loads((FIXTURES / "checker_scores.json").read_text())
        self.identity, self.fail, self.status = identity, fail, status
        self.rules, self.default = rules["rules"], rules["default_support"]
        self.requests: list[dict[str, Any]] = []

    def support(self, pair: dict[str, str]) -> float:
        return next(
            (
                r["support"]
                for r in self.rules
                if r["claim"] in pair["claim"] and r["passage"] in pair["passage"]
            ),
            self.default,
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        pairs = body["pairs"]
        if self.status != 200 or (pairs and self.fail == "status"):
            return httpx.Response(self.status if self.status != 200 else 500)
        if pairs and self.fail == "transport":
            raise httpx.ConnectError("refused", request=request)
        scores = [{"id": p["id"], "support": self.support(p)} for p in pairs]
        if self.fail == "missing":
            scores = scores[:-1]
        if self.fail == "range":
            scores = [{**s, "support": 1.3} for s in scores]
        identity = "checker:other@2" if pairs and self.fail == "renamed" else self.identity
        return httpx.Response(200, json={"checker": identity, "scores": scores})


def _fetched(text: str) -> dict[str, Any]:
    """A `loom_fetch` result holding the document `text`."""
    return {"content": [], "structuredContent": {"found": True, "content": text}}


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


Handler = Callable[[httpx.Request], httpx.Response]


def _router(
    models: _Models, loom: _Loom, hosts: dict[str, Handler] | None = None
) -> httpx.MockTransport:
    """Each request to the handler of its host; Loom answers every other host."""
    handlers = {MODELS_HOST: models.handle, **(hosts or {})}
    return httpx.MockTransport(lambda r: handlers.get(r.url.host, loom.handle)(r))


def _install(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    """Every client, the SDK's token check included, reaches the scripted servers, the
    ones of the latest call when a test runs twice."""

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        kwargs.pop("http2", None)
        return _CLIENT(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_TOKEN", "viewer-token")


# ---------------------------------------------------------------- runs


def _spec(tmp_path: Path, **changes: Any) -> Path:
    """The example spec, pinned to the scripted listing, with `changes` merged in. A tier
    takes the tool loop's own decision alone unless `decision_repeats` asks for more."""
    spec = json.loads((FIXTURES / "judge_spec.json").read_text())
    spec["verifier_toolset_sha256"] = cv.toolset_sha256(LISTING)
    spec["decision_repeats"] = 1
    for key, value in changes.items():
        spec[key] = {**spec.get(key, {}), **value} if isinstance(value, dict) else value
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return path


HOLDOUT = {"seed": 0, "share": 0.5}
# Answer ids on either side of HOLDOUT's held-out half.
HELD, CHOOSING = "a1", "a2"


def _scoring(tmp_path: Path, **changes: Any) -> Path:
    """The scoring file with `changes` set."""
    scoring = {**json.loads((cv.ROOT / cv.SCORING_PATH).read_text()), **changes}
    path = tmp_path / "scoring.json"
    path.write_text(json.dumps(scoring))
    return path


def _confidence_run(tmp_path: Path) -> tuple[str, ...]:
    """The flags of a confidence run, under a scoring file with HOLDOUT."""
    return ("--record-confidence", "--scoring", str(_scoring(tmp_path, holdout=HOLDOUT)))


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
    hosts: dict[str, Handler] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """`run` against the scripted servers: (its exit code, its judgments rows)."""
    transport = _router(models, loom, hosts)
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
        cv.judge_config(cv.load_spec(tmp_path / "spec.json"), cv.ROOT / cv.SCORING_PATH)[0]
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
    # A claim no tier decided: a refuted one still makes the answer WRONG, and it outranks an
    # unverifiable one, which might have been decided either way.
    undecided = pair("operative", "undecided", "abstained")
    unverifiable = pair("operative", "unverifiable", "no_evidence")
    assert cv.answer_label([ok, undecided]) == ("UNDECIDED", None)
    assert cv.answer_label([undecided, bad]) == ("WRONG", None)
    assert cv.answer_label([unverifiable, undecided]) == ("UNDECIDED", None)
    assert cv.answer_label([undecided, broken]) == ("ERROR", "budget_cut")
    assert cv.answer_label([ok, pair("supporting", "undecided", "abstained")]) == (
        "CORRECT",
        None,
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


async def test_a_reply_that_is_not_json_fails_its_request_and_the_run_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway's error page answered with 200, to a verifier turn and to an extraction:
    each is that answer's judge failure, and the run still writes its judgments."""
    page = "<html>bad gateway</html>"
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)}, {"50 requests": [httpx.Response(200, text=page)]}
    )
    code, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert (code, row["label"], row["reason"]) == (0, "ERROR", "judge_failure")
    assert row["claims"][0]["detail"].startswith("loop: model request failed: DecodingError")
    models.extract_failures = [httpx.Response(200, text=page)]
    _, [row] = await _run(tmp_path, monkeypatch, models, _Loom())
    assert (row["reason"], row["errors"][0]["detail"]) == (
        "judge_failure",
        "extract: JSONDecodeError",
    )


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
    # A run with a checker, which reads and cites each gold evidence entry.
    checked = {"spec": {"grounding_checker": CHECKER}, "argv": ("--grounding-url", CHECKER_URL)}
    long_uri = {"namespace": "docs", "source_uri": "https://docs.example.com/" + "a" * 240}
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
        "checker-identity": (
            {
                "spec": {"grounding_checker": CHECKER},
                "argv": ("--grounding-url", CHECKER_URL),
                "checker": _Checker("checker:example@2"),
            },
            f"grounding checker at {CHECKER_URL} reports checker:example@2; the judge spec "
            f"names {CHECKER}; the fingerprint covers the checker",
        ),
        "checker-url": (
            {"spec": {"grounding_checker": CHECKER}},
            f"the judge spec names grounding checker {CHECKER}; pass --grounding-url or set "
            f"{cv.GROUNDING_URL_ENV}",
        ),
        "checker-unnamed": (
            {"argv": ("--grounding-url", CHECKER_URL)},
            "--grounding-url is set, but the judge spec names no grounding_checker",
        ),
        "checker-down": (
            {
                "spec": {"grounding_checker": CHECKER},
                "argv": ("--grounding-url", CHECKER_URL),
                "checker": _Checker(status=503),
            },
            f"grounding checker at {CHECKER_URL} could not be read (http 503)",
        ),
        "family": (
            {"spec": {"second_family": _second(verifier_family="family-b")}},
            "second_family: family-b is the verifier's family; the cascade needs another family",
        ),
        "provider": (
            {"spec": {"second_family": _second(model="claude-opus-4-7")}},
            "second_family: claude-opus-4-7 runs on anthropic, the verifier's provider",
        ),
        "evidence-entry": (
            {**checked, "items": [{**item, "gold": {**item["gold"], "evidence": ["limits.md"]}}]},
            "items: item cv-01: gold evidence 0 is not an object with a namespace, a source_uri "
            f"of at most {cv.REF_MAX} characters",
        ),
        "evidence-uri": (
            {**checked, "items": [{**item, "gold": {**item["gold"], "evidence": [long_uri]}}]},
            "items: item cv-01: gold evidence 0 is not an object",
        ),
        "held-out": ({"argv": ("--held-out",)}, "--held-out: "),
        "record-confidence": ({"argv": ("--record-confidence",)}, "--record-confidence: "),
    }
    return cases[name]


def _second(**changes: str) -> dict[str, str]:
    """A second family on another provider than the verifier's, with `changes`."""
    return {"model": "gpt-4.1", "family": "family-b", "verifier_family": "family-a", **changes}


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
        "checker-identity",
        "checker-url",
        "checker-unnamed",
        "checker-down",
        "family",
        "provider",
        "evidence-entry",
        "evidence-uri",
        "held-out",
        "record-confidence",
    ],
)
async def test_each_preflight_refusal_comes_before_any_model_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    changes, line = _refusal_case(case)
    monkeypatch.setattr(cv, "offline_listing", _async(LISTING))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    models = _Models({ANSWER: _extraction(CLAIM_50)}, {})
    loom = _Loom(
        me=changes.get("me"),
        accessible=changes.get("accessible"),
        tools=changes.get("tools", LISTING),
    )
    checker = changes.get("checker", _Checker())
    code, rows = await _run(
        tmp_path,
        monkeypatch,
        models,
        loom,
        spec=_spec(tmp_path, **changes.get("spec", {})),
        items=changes.get("items"),
        answers=changes.get("answers"),
        argv=changes.get("argv", ()),
        hosts={CHECKER_HOST: checker.handle},
    )
    assert (code, rows, models.bodies, loom.calls) == (2, [], [], [])
    assert all(r == {"pairs": []} for r in checker.requests)  # the identity, never a claim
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


@pytest.mark.parametrize("checked", [False, True])
async def test_the_verifier_never_sees_the_answer_or_its_arm_and_decides_an_equal_claim_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checked: bool
) -> None:
    """Both arms' answers are judged at once. With a checker, each cascade first waits on
    the gold document's fetch, and the second arm still reads the first arm's cascade."""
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
    loom = _Loom({"loom_search": [_hits(LIMIT), _hits(LIMIT)], "loom_fetch": _fetched(LIMITS_DOC)})
    checker = _Checker()
    argv = ("--repeats", "2", "--concurrency", "4")
    _, rows = await _run(
        tmp_path,
        monkeypatch,
        models,
        loom,
        answers=answers,
        spec=_spec(tmp_path, grounding_checker=CHECKER if checked else ""),
        argv=(*argv, "--grounding-url", CHECKER_URL) if checked else argv,
        hosts={CHECKER_HOST: checker.handle},
    )
    sent = json.dumps([{k: b[k] for k in ("system", "messages")} for b in models.verifier_bodies])
    for secret in (first, second, "arm-one", "arm-two", "ans-arm-one", "ans-arm-two"):
        assert secret not in sent
    assert "How many requests a minute does the export API allow?" in sent
    starts = [b for b in models.verifier_bodies if len(b["messages"]) == 1]
    assert len(starts) == 2  # one run per repeat, shared by both arms
    # One scoring request per repeat too: the checker found the claim unsupported once.
    assert len([r for r in checker.requests if r["pairs"]]) == (2 if checked else 0)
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


async def test_a_held_out_run_judges_only_the_answers_the_trust_snapshot_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    models = _Models({"could not find": _extraction(abstains=True)}, {})
    said = "I could not find an incident report."
    answers = [_answer(f"a{n}", "cv-03", "arm-a", said, trial=n) for n in range(8)]
    held = [a["answer_id"] for a in answers if cv.Holdout(**HOLDOUT).holds_out(a["answer_id"])]
    assert 0 < len(held) < len(answers)
    scoring = _scoring(tmp_path, holdout=HOLDOUT)
    code, rows = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom(),
        answers=answers,
        argv=("--held-out", "--scoring", str(scoring)),
    )
    assert code == 0 and [r["answer_id"] for r in rows] == held
    assert f"the held-out half: {len(held)} answers" in capsys.readouterr().out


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
    spec = cv.load_spec(tmp_path / "spec.json")
    extract = turn_cost_usd(spec.extract_model, input_tokens=100, output_tokens=10)
    assert row["usd"] == pytest.approx(extract, abs=1e-6), "the reply read was billed"


async def test_an_extraction_whose_send_fails_after_a_billed_reply_pays_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed extraction costs nothing: a reply billed before the send fails
    (a re-send refused, say) is spent all the same, and the spending cap has to see it."""

    async def achat(*args: Any, usage: dict[str, Any], **kwargs: Any) -> str:
        usage["tin"], usage["tout"] = 100, 10
        request = httpx.Request("POST", "https://models.invalid/v1/messages")
        response = httpx.Response(400, request=request)
        raise httpx.HTTPStatusError("bad request", request=request, response=response)

    monkeypatch.setattr(cv, "achat", achat)
    _, [row] = await _run(tmp_path, monkeypatch, _Models({}, {}), _Loom())
    assert (row["reason"], row["errors"][0]["detail"]) == ("judge_failure", "extract: http 400")
    spec = cv.load_spec(tmp_path / "spec.json")
    extract = turn_cost_usd(spec.extract_model, input_tokens=100, output_tokens=10)
    assert row["usd"] == pytest.approx(extract, abs=1e-6)
    spend = json.loads((tmp_path / "out" / "run.json").read_text())["spend"]
    assert spend["spent_usd"] == pytest.approx(row["usd"], abs=1e-6)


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
        return fingerprint(cv.judge_config(s, scoring)[0])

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
    second = cv.SecondFamily(model="gpt-4.1", family="family-b", verifier_family="family-a")
    updates: tuple[dict[str, Any], ...] = (
        {"extract_model": "claude-opus-4-7"},
        {"verifier_model": "claude-opus-4-7"},
        {"verifier_toolset_sha256": "0" * 64},
        {"decision_repeats": spec.decision_repeats + 1},
        {"second_family": second},
        {"second_family": second.model_copy(update={"model": "gpt-4.1-mini"})},
        {"grounding_checker": CHECKER},
    )
    for update in updates:
        seen.add(fp(spec.model_copy(update=update)))
    # The risk level, the confidence bound and each threshold, as the scoring file holds them.
    scorings = (
        {"alpha": 0.1},
        {"alpha": 0.1, "delta": 0.05},
        {"alpha": 0.1, "holdout": HOLDOUT, "abstain_thresholds": {"verifier": 0.8}},
        {"alpha": 0.1, "holdout": HOLDOUT, "abstain_thresholds": {"verifier": 0.85}},
        {"alpha": 0.1, "holdout": HOLDOUT, "abstain_thresholds": {"verifier": None}},
    )
    for changes in scorings:
        scoring.write_text(
            json.dumps({**json.loads((cv.ROOT / cv.SCORING_PATH).read_text()), **changes})
        )
        seen.add(fp())
    scoring.write_text((cv.ROOT / cv.SCORING_PATH).read_text())
    # Where it reads is not a judge input, nor are the families only the preflight reads.
    assert fp(spec.model_copy(update={"reach": cv.Reach(org="other", namespaces=("x",))})) == base
    renamed = second.model_copy(update={"family": "family-c", "verifier_family": "family-d"})
    assert fp(spec.model_copy(update={"second_family": renamed})) == fp(
        spec.model_copy(update={"second_family": second})
    )
    # The code and constants bench/judge_configs.py names count: a helper of a named
    # function and a constant it reads, for instance.
    monkeypatch.setattr(cv, "_searched_completely", lambda calls: True)
    seen.add(fp())
    monkeypatch.setattr(cv, "_JSON_ESCAPE", re.compile(r"\\(?:u([0-9a-f]{4})|([nt]))"))
    seen.add(fp())
    monkeypatch.setattr(cv, "stands", lambda tier, confidence, thresholds: True)
    seen.add(fp())
    # The key that seeds the orders the decisions read.
    monkeypatch.setattr(cv, "claim_key", lambda question, claim, repeat: question)
    seen.add(fp())
    # What the checker's windows read, when a slow checker sends the claim on, and the
    # words that choose a supported window's citation.
    monkeypatch.setattr(cv, "EVIDENCE_PAGES_MAX", cv.EVIDENCE_PAGES_MAX // 2)
    seen.add(fp())
    monkeypatch.setattr(cv, "CHECKER_TIMEOUT_S", cv.CHECKER_TIMEOUT_S * 2)
    seen.add(fp())
    monkeypatch.setattr(cv, "_WORD", re.compile(r"[a-z]+"))
    seen.add(fp())
    budgets = len(spec.budgets.model_dump()) + len(spec.claims.model_dump())
    logic = 7
    assert len(seen) == (
        1 + len(cv.PROMPT_FILES) + 1 + 1 + budgets + len(updates) + len(scorings) + logic
    )


def test_a_scoring_default_the_file_leaves_out_moves_the_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scoring = json.loads((cv.ROOT / cv.SCORING_PATH).read_text())
    del scoring["checker"]
    path = tmp_path / "scoring.json"
    path.write_text(json.dumps(scoring))
    before = fingerprint(cv.judge_config(_example(), path)[0])

    class Moved(cv.Scoring):
        checker: cv.CheckerScoring = cv.CheckerScoring(support_min=0.8)

    monkeypatch.setattr(cv, "Scoring", Moved)
    assert fingerprint(cv.judge_config(_example(), path)[0]) != before


def test_the_fingerprint_hashes_the_prompt_texts_a_run_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the fingerprint reads the prompt files apart from `load_prompts`: a run
    that reads other texts, from another directory or by another decoding, would keep the
    pinned fingerprint."""
    before = fingerprint(cv.pinned_config())
    texts = cv._prompt_files(_example())
    read = {**texts, "verify.md": texts["verify.md"] + "\n"}
    monkeypatch.setattr(cv, "_prompt_files", lambda spec: read)
    assert fingerprint(cv.pinned_config()) != before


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


def test_thresholds_need_the_risk_level_and_the_held_out_half_that_chose_them(
    tmp_path: Path,
) -> None:
    spec = _example()
    thresholds = {"abstain_thresholds": {"verifier": 0.8}}
    for changes, missing in (
        ({}, "alpha and holdout"),
        ({"alpha": 0.1}, "holdout"),
        ({"holdout": HOLDOUT}, "alpha"),
    ):
        with pytest.raises(ValueError, match=f"abstain_thresholds without {missing};"):
            cv.judge_config(spec, _scoring(tmp_path, **thresholds, **changes))
    _, scoring = cv.judge_config(spec, _scoring(tmp_path, **thresholds, alpha=0.1, holdout=HOLDOUT))
    assert scoring.holdout == cv.Holdout(**HOLDOUT)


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
                    # One operative claim, decided by the verifier on each judged repeat.
                    "tiers": {**dict.fromkeys(TIERS, 0), "verifier": 0 if reason else 3},
                }
            )
    return rows


def _gate_args(
    tmp_path: Path,
    rows: list[dict[str, Any]],
    *more: str,
    unjudged: dict[str, str] | None = None,
) -> argparse.Namespace:
    """`gate` of arm B against arm A, with an item of each item id the two arms judge, in
    its row's cohort, and of each `unjudged` item id, in its cohort there."""
    cohorts = {
        r["item_id"]: r.get("cohort") or "cohort-a" for r in rows if r["arm"] in ("arm-a", "arm-b")
    } | (unjudged or {})
    items = [
        {
            "id": item,
            "cohort": cohort,
            "question": "q?",
            "gold": {
                "provenance": "person_written",
                "answer": "a",
                "evidence": [{"source_uri": "a.md"}],
            },
        }
        for item, cohort in cohorts.items()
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


def test_the_gate_reads_only_the_two_arms_it_compares(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _rows(20)
    other = rows[0] | {"answer_id": "arm-c.0", "arm": "arm-c", "item_id": "it-99"}
    assert cv.gate(_gate_args(tmp_path, [*rows, other])) == 3
    assert "VERDICT ADVISORY" in capsys.readouterr().out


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


def _trusted(tmp_path: Path) -> str:
    """A passing trust snapshot of the pinned judge, from the committed one's figures."""
    snapshot = json.loads((FIXTURES / "snapshot.json").read_text())
    snapshot["fingerprint"] = fingerprint(cv.pinned_config())
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot))
    return str(path)


def test_the_gate_by_cohort_reports_a_small_cohort_and_exits_on_the_pooled_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 40 items both arms answer right, and 10 that arm B answers wrong.
    rows = _rows(50)
    for row in rows:
        in_small = int(row["item_id"].removeprefix("it-")) >= 40
        row["cohort"] = "cohort-small" if in_small else "cohort-large"
        if in_small and row["arm"] == "arm-b":
            row.update(label="WRONG", repeat_labels=["WRONG"] * 3)
    trusted = ("--trust-snapshot", _trusted(tmp_path))
    assert cv.gate(_gate_args(tmp_path, rows, *trusted)) == 1
    pooled = capsys.readouterr().out
    assert "VERDICT FAIL" in pooled and "cohort-large" not in pooled
    assert cv.gate(_gate_args(tmp_path, rows, *trusted, "--by", "cohort")) == 1
    printed = capsys.readouterr().out
    assert printed.startswith(pooled)
    by_cohort = printed[len(pooled) :].splitlines()
    assert by_cohort[0] == "by cohort, beside the pooled verdict, which alone sets the exit code:"
    large = by_cohort.index("cohort cohort-large: 40 items, gated")
    small = by_cohort.index("cohort cohort-small: 10 items, below 30: reported, not gated")
    # The large cohort's gate, under the few-cluster rule, reads its own verdict: the
    # pooled FAIL, not its UNRESOLVED, sets the exit code.
    assert "  gate: n=40 clusters=40 repeats A=3 B=3 (majority labels)" in by_cohort[large:small]
    assert any(line.startswith("    few clusters (G=40)") for line in by_cohort[large:small])
    assert by_cohort[small - 1].startswith("    VERDICT UNRESOLVED")
    # The small cohort prints its gate's lines but the verdict: run health and both
    # intervals, without the few-cluster rule, which confirms a verdict.
    reported = by_cohort[small + 1 :]
    assert reported[:2] == [
        "  run health: excluded=0 failure_limit=0.05",
        "    A: expected=10 unfinished=0 broken=0 share=0.0000 reasons={}",
    ]
    assert (
        "    accuracy A 100.00  B 0.00  delta -100.00 pp  95% CI [-100.00, -100.00]  W/T/L 0/0/10"
        in reported
    )
    assert any(line.startswith("    judge-calibrated (TPR 0.963") for line in reported)
    assert not any("few clusters" in line for line in reported)
    assert "VERDICT" not in "\n".join(by_cohort[small:])


def test_the_pooled_gate_reads_the_few_cluster_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arm B is right on 5 of 20 items arm A gets wrong: the bootstrap passes, and a
    # sign-flip test over 5 clusters that differ cannot reach p < 0.025.
    rows = _rows(20)
    for row in rows[:5]:
        row.update(label="WRONG", repeat_labels=["WRONG"] * 3)
    assert cv.gate(_gate_args(tmp_path, rows, "--trust-snapshot", _trusted(tmp_path))) == 3
    printed = capsys.readouterr().out
    assert "  judge-calibrated (TPR 0.963 FPR 0.061 J 0.901): delta +27.74 pp" in printed
    assert "VERDICT UNRESOLVED — few clusters (G=20): sign-flip p=" in printed


def _receipts(tmp_path: Path, *trials: TrialRecord) -> tuple[str, str]:
    """`--from-run` of a run folder whose trials.jsonl holds `trials`."""
    run = tmp_path / "run"
    run.mkdir()
    write_jsonl(run / RUN_FILES["trials"], trials)
    return "--from-run", str(run)


def test_the_gate_counts_a_runs_trials_that_broke_before_an_answer_as_broken_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Arm A has no answer to it-03, whose trial broke before an answer.
    rows = [r for r in _rows(20) if r["answer_id"] != "arm-a.3"]
    assert cv.gate(_gate_args(tmp_path, rows)) == 3
    assert "VERDICT WITHHELD — an arm has unfinished items" in capsys.readouterr().out
    receipts = _receipts(
        tmp_path,
        _trial("it-03", "arm-a", 0, "", broken="loom_unreachable"),
        # An answered trial and a trial of an arm the gate does not compare are no receipts.
        _trial("it-04", "arm-a", 0, "The platform team owns it."),
        _trial("it-05", "arm-c", 0, "", broken="loom_unreachable"),
    )
    assert cv.gate(_gate_args(tmp_path, rows, *receipts)) == 3
    printed = capsys.readouterr().out
    assert (
        "  A: expected=20 unfinished=0 broken=1 share=0.0500 reasons={'loom_unreachable': 1}"
        in printed
    )
    assert "  B: expected=20 unfinished=0 broken=0 share=0.0000 reasons={}" in printed
    assert "gate: n=19" in printed and "VERDICT ADVISORY" in printed


def test_a_reported_cohort_past_the_failure_limit_prints_its_run_health_and_no_interval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 40 items in one cohort and 10 in another, where arm B's trial of it-45 broke.
    rows = [r for r in _rows(50) if r["answer_id"] != "arm-b.45"]
    for row in rows:
        large = int(row["item_id"].removeprefix("it-")) < 40
        row["cohort"] = "cohort-large" if large else "cohort-small"
    receipts = _receipts(tmp_path, _trial("it-45", "arm-b", 0, "", broken="recording_miss: x"))
    assert cv.gate(_gate_args(tmp_path, rows, *receipts, "--by", "cohort")) == 3
    by_cohort = capsys.readouterr().out.split("by cohort, beside")[1].splitlines()
    small = by_cohort.index("cohort cohort-small: 10 items, below 30: reported, not gated")
    assert "    B: expected=40 unfinished=0 broken=0 share=0.0000 reasons={}" in by_cohort[:small]
    assert by_cohort[small + 1 :] == [
        "  run health: excluded=1 failure_limit=0.05",
        "    A: expected=10 unfinished=0 broken=0 share=0.0000 reasons={}",
        "    B: expected=10 unfinished=0 broken=1 share=0.1000 reasons={'recording_miss: x': 1}",
        f"    judge {fingerprint(cv.pinned_config())}  trust: withheld",
        "  no interval: withheld — an arm's broken-run share exceeds the failure limit",
    ]


def test_a_reported_cohort_with_an_unstable_item_prints_the_stable_interval_without_a_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 10 items in one cohort, where arm B's repeat labels of it-03 disagree.
    rows = _rows(10)
    for row in rows:
        row["cohort"] = "cohort-small"
    rows[13]["repeat_labels"] = ["CORRECT", "WRONG", "CORRECT"]
    assert cv.gate(_gate_args(tmp_path, rows, "--by", "cohort")) == 3
    by_cohort = capsys.readouterr().out.split("by cohort, beside")[1].splitlines()
    assert by_cohort[1] == "cohort cohort-small: 10 items, below 30: reported, not gated"
    assert [line for line in by_cohort if "stable items only" in line] == [
        "    stable items only (excl. 1 unstable within-run): n=9 delta +0.00 pp  "
        "CI [+0.00, +0.00]  discordance 0.0%"
    ]
    assert not any("VERDICT" in line for line in by_cohort)


def test_the_gate_by_cohort_counts_an_item_every_compared_trial_broke_on_in_its_cohort(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 29 items of one cohort and 10 of another are judged; both arms' trials of it-50, of
    # the first cohort, and of it-51, of a cohort no judgment names, broke before an answer.
    # So did arm C's trials of it-52, of the first cohort, and of it-53, of a cohort of its
    # own, which count nowhere: the gate does not compare arm C.
    rows = _rows(39)
    for row in rows:
        large = int(row["item_id"].removeprefix("it-")) < 29
        row["cohort"] = "cohort-large" if large else "cohort-small"
    receipts = _receipts(
        tmp_path,
        *(
            _trial(item, arm, 0, "", broken="loom_unreachable")
            for item, arms in (("it-50", "ab"), ("it-51", "ab"), ("it-52", "c"), ("it-53", "c"))
            for arm in (f"arm-{a}" for a in arms)
        ),
    )
    unjudged = {
        "it-50": "cohort-large",
        "it-51": "cohort-gone",
        "it-52": "cohort-large",
        "it-53": "cohort-arm-c",
    }
    args = _gate_args(tmp_path, rows, *receipts, "--by", "cohort", unjudged=unjudged)
    assert cv.gate(args) == 3
    by_cohort = capsys.readouterr().out.split("by cohort, beside")[1].splitlines()
    assert not any("cohort-arm-c" in line for line in by_cohort)
    large = by_cohort.index("cohort cohort-large: 30 items, gated")
    assert by_cohort[1:large] == [
        "cohort cohort-gone: 1 item, below 30: reported, not gated",
        "  run health: excluded=1 failure_limit=0.05",
        "    A: expected=1 unfinished=0 broken=1 share=1.0000 reasons={'loom_unreachable': 1}",
        "    B: expected=1 unfinished=0 broken=1 share=1.0000 reasons={'loom_unreachable': 1}",
        f"    judge {fingerprint(cv.pinned_config())}  trust: withheld",
        "  no interval: withheld — no usable paired items",
    ]
    assert by_cohort[large + 1 : large + 4] == [
        "  run health: excluded=1 failure_limit=0.05",
        "    A: expected=30 unfinished=0 broken=1 share=0.0333 reasons={'loom_unreachable': 1}",
        "    B: expected=30 unfinished=0 broken=1 share=0.0333 reasons={'loom_unreachable': 1}",
    ]
    assert "cohort cohort-small: 10 items, below 30: reported, not gated" in by_cohort[large:]


def test_the_gate_names_the_run_folder_it_cannot_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _rows(5)
    missing = tmp_path / "missing"
    assert cv.gate(_gate_args(tmp_path, rows, "--from-run", str(missing))) == 2
    assert capsys.readouterr().err == f"{missing}: trials.jsonl: No such file or directory\n"
    unlisted = _trial("it-09", "arm-b", 0, "", broken="loom_unreachable")
    flag, run = _receipts(tmp_path, unlisted)
    assert cv.gate(_gate_args(tmp_path, rows, flag, run)) == 2
    assert capsys.readouterr().err == (
        f"{run}: trial {unlisted.prompt_id}: item it-09 is not in --items\n"
    )


def test_the_gate_by_cohort_refuses_a_judgment_without_a_cohort(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cv.gate(_gate_args(tmp_path, _rows(5), "--by", "cohort")) == 2
    assert "a judgment has no cohort, which --by reads" in capsys.readouterr().err


def test_the_gate_by_cohort_refuses_a_judgment_in_another_cohort_than_its_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Both arms judged it-03 in cohort-b, which --items lists in cohort-a.
    rows = _rows(5)
    for row in rows:
        row["cohort"] = "cohort-a"
    by, pooled = _gate_args(tmp_path, rows, "--by", "cohort"), _gate_args(tmp_path, rows)
    for row in rows[3::5]:
        row["cohort"] = "cohort-b"
    _jsonl(tmp_path / "judgments.jsonl", rows)
    assert cv.gate(by) == 2
    assert capsys.readouterr().err == (
        f"{tmp_path / 'judgments.jsonl'}: a judgment's cohort is not its item's in --items: "
        "item it-03 judged in cohort-b, listed in cohort-a\n"
    )
    assert cv.gate(pooled) == 3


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
            str(tmp_path / "out" / "results.json"),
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
    body = json.loads((tmp_path / "out" / "results.json").read_text())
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
    assert not (tmp_path / "out" / "results.json").exists()
    assert (
        _suite_body(
            tmp_path, rows, "--source-uri", "https://docs.example.com/refunds", "--arm", "arm-a"
        )
        == 0
    )
    body = json.loads((tmp_path / "out" / "results.json").read_text())
    assert body["source_uri"] == "https://docs.example.com/refunds" and "memory_key" not in body
    assert body["config"]["trials"] == "majority of 1"


def test_a_suite_body_refuses_an_item_and_trial_judged_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A joined file's repeated row would vote twice: 1-1, a tie, would read 2-1."""
    rows = _answers(("it-00", "CORRECT"), ("it-00", "WRONG"))
    rows.append(rows[0] | {"answer_id": "arm-b.again"})
    assert _suite_body(tmp_path, rows, "--memory-key", "k") == 2
    assert "judged twice: arm arm-b item it-00 trial 0" in capsys.readouterr().err
    assert not (tmp_path / "out" / "results.json").exists()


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
    assert not (tmp_path / "out" / "results.json").exists()
    with pytest.raises(SystemExit):
        _suite_body(tmp_path, _rows(1), "--memory-key", "k", "--content-sha256", "A" * 64)


# ---------------------------------------------------------------- a read-surface run's answers

# A read-surface run folder's plan: its model answered every trial.
RUN_PLAN = cv.ROOT / "bench" / "fixtures" / "goal_report" / "run" / "plan.json"
RUN_ID = "rs-0123456789ab-run"


def _trial(case: str, arm: str, trial: int, answer: str, broken: str = "") -> TrialRecord:
    return TrialRecord(
        case_id=case,
        cohort="coding_agent",
        arm=arm,
        trial=trial,
        prompt_id=f"{RUN_ID}:{case}:{arm}:{trial}",
        answer_sha256=sha256_text(answer),
        error="",
        broken=broken,
        heads=(),
        calls=(),
        tool_search_calls=0,
        requests=(
            RequestUsage(input=900, cache_read=0, cache_write_5m=0, cache_write_1h=0, output=60),
        ),
        model_cost_usd=0.0123,
        answer_ms=1500,
        listing_sha256="",
        tools_sha256="",
    )


def _transcript(run: Path, trial: TrialRecord, *final: str) -> Path:
    """The system and messages a trial sent: a turn that calls a tool, its result, then a
    final turn of a thinking block and the `final` text blocks."""
    messages = [
        {"role": "user", "content": [_text("Who owns the billing export job?")]},
        {
            "role": "assistant",
            "content": [_text("Let me look."), _use("loom_search", {"query": "billing export"})],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call-loom_search-1", "content": "Owners"}
            ],
        },
        {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "It names a team."}]
            + [_text(t) for t in final],
        },
    ]
    path = run / RUN_FILES["transcripts"] / f"{trial.prompt_id}.json"
    path.write_text(json.dumps({"system": "Answer from the tools.", "messages": messages}))
    return path


def _run_folder(tmp_path: Path) -> tuple[Path, list[TrialRecord]]:
    """A run folder of a trial that answered, one only the label judge failed, one that
    broke before an answer and one of an item planned without gold, neither with a
    transcript; and the run's items beside it."""
    run = tmp_path / "run"
    (run / RUN_FILES["transcripts"]).mkdir(parents=True)
    shutil.copy(RUN_PLAN, run / RUN_FILES["plan"])
    trials = [
        _trial("rs-c01", "b", 1, "The data platform team owns it."),
        _trial("rs-c01", "a0", 1, "The platform team owns it.", broken=JUDGE_FAILURE),
        _trial("rs-c02", "a0", 2, "", broken="loom_unreachable"),
        _trial("rs-c05", "b", 1, "Nobody owns it."),
    ]
    write_jsonl(run / RUN_FILES["trials"], trials)
    _transcript(run, trials[0], "The data platform team ", "owns it.\n")
    _transcript(run, trials[1], "The platform team owns it.")
    gold = {"provenance": "person_written", "answer": "a", "evidence": [{"source_uri": "a.md"}]}
    items = [
        {"id": item, "cohort": "coding_agent", "question": "Who owns the billing export job?"}
        | {"gold": None if item == "rs-c05" else gold}
        for item in ("rs-c01", "rs-c02", "rs-c05")
    ]
    _jsonl(tmp_path / "items.jsonl", items)
    return run, trials


def _answers_from(run: Path, out: Path) -> int:
    items = run.parent / "items.jsonl"
    return cv.main(["answers", "--from-run", str(run), "--items", str(items), "--out", str(out)])


def test_a_run_folders_answers_are_rows_the_judge_reads_each_hashing_to_its_trial(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, trials = _run_folder(tmp_path)
    out = tmp_path / "out" / "answers.jsonl"
    assert _answers_from(run, out) == 0
    rows = cv.read_answers(out)
    assert [r.answer_id for r in rows] == [trials[0].prompt_id, trials[1].prompt_id]
    for row, trial in zip(rows, trials[:2], strict=True):
        assert sha256_text(row.answer) == trial.answer_sha256
        assert (row.item_id, row.arm, row.trial, row.answer_usd, row.models) == (
            trial.case_id,
            trial.arm,
            trial.trial,
            0.0123,
            ("model-a",),
        )
    assert rows[0].answer == "The data platform team owns it."
    assert capsys.readouterr().out.splitlines() == [
        f"wrote {out}: 2 answers; broken trials left out: 1; items not judged: 1",
        "  arm a0 item rs-c02 trial 2: loom_unreachable",
        "  item rs-c05: gold provenance is missing; a judged item's gold answer and evidence "
        "are written or verified by a person",
    ]
    # `run` takes the run's items file: no answer names the item without gold.
    assert cv.input_lines(cv.read_items(tmp_path / "items.jsonl"), rows) == []


def test_answers_refuse_a_trial_that_makes_no_answers_line_or_whose_item_is_not_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, trials = _run_folder(tmp_path)
    out = tmp_path / "answers.jsonl"
    long = _trial("rs-c01", "b", 2, "x" * (cv.ANSWER_MAX_CHARS + 1))
    write_jsonl(run / RUN_FILES["trials"], [*trials, long])
    _transcript(run, long, "x" * (cv.ANSWER_MAX_CHARS + 1))
    assert _answers_from(run, out) == 2
    err = capsys.readouterr().err
    assert err.startswith(f"{run}: trial {long.prompt_id}: 1 validation error for AnswerRow")
    assert f"String should have at most {cv.ANSWER_MAX_CHARS} characters" in err
    unlisted = _trial("rs-c09", "b", 1, "The platform team owns it.")
    write_jsonl(run / RUN_FILES["trials"], [*trials, unlisted])
    assert _answers_from(run, out) == 2
    assert capsys.readouterr().err == (
        f"{run}: trial {unlisted.prompt_id}: item rs-c09 is not in --items\n"
    )
    assert not out.exists()


def test_answers_refuse_a_transcript_that_does_not_hash_to_its_trial(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, trials = _run_folder(tmp_path)
    out = tmp_path / "answers.jsonl"
    path = _transcript(run, trials[1], "The billing team owns it.")
    assert _answers_from(run, out) == 2
    assert capsys.readouterr().err == (
        f"{run}: {path.name}: its answer does not hash to the answer_sha256 of trial "
        f"{trials[1].prompt_id}\n"
    )
    assert not out.exists()
    path.write_text(json.dumps({"system": "Answer from the tools."}))
    assert _answers_from(run, out) == 2
    assert (
        capsys.readouterr().err == f"{run}: {path.name}: not a transcript of a trial's messages\n"
    )
    path.unlink()
    assert _answers_from(run, out) == 2
    assert f"{run}: {path.name}: No such file or directory" in capsys.readouterr().err
    assert not out.exists()


# ---------------------------------------------------------------- the grounding checker


ANSWER_40 = "The export API allows 40 requests per minute, per token."
CLAIM_40 = _claim("The export API allows 40 requests per minute.", "allows 40 requests per minute")
SEARCH = [_use("loom_search", {"query": "export API request limit"})]
# Two reads in one turn: their results have two orders for a tier's decisions to read.
READS = [*SEARCH, _use("loom_fetch", {"namespace": "docs", "source_uri": "limits.md"}, 2)]
REFUTE = _decision("refuted", "The request limit is 40 per minute", value="40")
VERIFY = _decision("verified", "The request limit is 40 per minute")


async def test_a_claim_the_checker_supports_is_verified_with_no_verifier_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    models = _Models({ANSWER_40: _extraction(CLAIM_40)}, {})
    loom = _Loom({"loom_fetch": _fetched(LIMITS_DOC)})
    checker = _Checker()
    code, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        loom,
        answers=[_answer("a1", "cv-01", "arm-a", ANSWER_40)],
        spec=_spec(tmp_path, grounding_checker=CHECKER),
        argv=("--grounding-url", CHECKER_URL),
        hosts={CHECKER_HOST: checker.handle},
    )
    assert code == 0 and row["label"] == "CORRECT"
    [claim] = row["claims"]
    assert (claim["decision"], claim["reason"], claim["tier"], claim["confidence"]) == (
        "verified",
        "supported",
        "checker",
        0.95,
    )
    # The citation is a passage of the gold document, read under the verifier's token.
    assert claim["citations"] == [{"ref": "limits.md", "excerpt": LIMITS_DOC}]
    assert loom.calls == [
        {"name": "loom_fetch", "arguments": {"namespace": "docs", "source_uri": "limits.md"}}
    ]
    assert checker.requests == [
        {"pairs": []},
        {"pairs": [{"id": "w0", "claim": CLAIM_40["text"], "passage": LIMITS_DOC}]},
    ]
    assert models.verifier_bodies == [] and models.decide_prompts == []
    assert row["tiers"] == {"checker": 1, "verifier": 0, "second_family": 0, "undecided": 0}
    assert (row["checker_supported"], row["checker_failed"], row["grounding"]) == (True, 0, None)
    summary = json.loads((tmp_path / "out" / "run.json").read_text())
    assert (summary["grounding_checker"], summary["mode"], summary["coverage"]) == (
        CHECKER,
        "cascade",
        1.0,
    )
    assert summary["coverage_by_tier"]["checker"] == 1.0
    printed = capsys.readouterr().out
    assert "coverage 1.0000 (checker 1.0000, verifier 0.0000" in printed
    assert "no abstention" in printed


async def test_the_checker_reads_a_gold_document_whose_uri_reads_as_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SQL refusal guards what the verifier sends: a gold source URI is the operator's."""
    items = [json.loads(line) for line in (FIXTURES / "items.jsonl").read_text().splitlines()]
    items[0]["gold"]["evidence"] = [{"namespace": "docs", "source_uri": "create-table.md"}]
    loom = _Loom({"loom_fetch": _fetched(LIMITS_DOC)})
    code, [row] = await _run(
        tmp_path,
        monkeypatch,
        _Models({ANSWER_40: _extraction(CLAIM_40)}, {}),
        loom,
        answers=[_answer("a1", "cv-01", "arm-a", ANSWER_40)],
        items=items,
        spec=_spec(tmp_path, grounding_checker=CHECKER),
        argv=("--grounding-url", CHECKER_URL),
        hosts={CHECKER_HOST: _Checker().handle},
    )
    assert code == 0 and row["label"] == "CORRECT"
    [claim] = row["claims"]
    assert claim["tier"] == "checker"
    assert claim["citations"] == [{"ref": "create-table.md", "excerpt": LIMITS_DOC}]
    assert loom.calls == [
        {"name": "loom_fetch", "arguments": {"namespace": "docs", "source_uri": "create-table.md"}}
    ]


@pytest.mark.parametrize("fail", ["", "status", "missing", "range", "transport", "renamed"])
async def test_a_claim_the_checker_does_not_support_goes_on_to_the_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: str
) -> None:
    """Support below the bar (the checker never refutes), and a checker that fails, which
    is counted."""
    models = _Models({ANSWER: _extraction(CLAIM_50)}, {"50 requests": [SEARCH, REFUTE]})
    loom = _Loom({"loom_fetch": _fetched(LIMITS_DOC), "loom_search": _hits(LIMIT)})
    checker = _Checker(fail=fail)
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        loom,
        spec=_spec(tmp_path, grounding_checker=CHECKER),
        argv=("--grounding-url", CHECKER_URL),
        hosts={CHECKER_HOST: checker.handle},
    )
    [claim] = row["claims"]
    assert (row["label"], claim["decision"], claim["tier"]) == ("WRONG", "refuted", "verifier")
    assert len(checker.requests) == 2 and len(models.verifier_bodies) == 2
    assert row["checker_failed"] == (1 if fail else 0)
    summary = json.loads((tmp_path / "out" / "run.json").read_text())
    assert summary["checker_failed"] == row["checker_failed"]


async def test_the_run_counts_a_checker_failure_two_answers_share_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two answers with an equal claim read one cascade: each row counts its claim's
    checker failure, and the run counts the one failure."""
    second = "Per its limits page, the export API allows 50 requests per minute."
    models = _Models(
        {ANSWER: _extraction(CLAIM_50), second: _extraction(CLAIM_50)},
        {"50 requests": [SEARCH, REFUTE]},
    )
    loom = _Loom({"loom_fetch": _fetched(LIMITS_DOC), "loom_search": _hits(LIMIT)})
    _, rows = await _run(
        tmp_path,
        monkeypatch,
        models,
        loom,
        answers=[_answer("a1", "cv-01", "arm-a", ANSWER), _answer("a2", "cv-01", "arm-b", second)],
        spec=_spec(tmp_path, grounding_checker=CHECKER),
        argv=("--grounding-url", CHECKER_URL),
        hosts={CHECKER_HOST: _Checker(fail="status").handle},
    )
    assert [r["checker_failed"] for r in rows] == [1, 1]
    assert json.loads((tmp_path / "out" / "run.json").read_text())["checker_failed"] == 1


async def test_the_checker_never_scores_an_absence_and_a_spec_without_one_asks_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = "The export API has no other limit."
    absent = _claim("No other limit applies to the export API.", "has no other limit")
    absent["shape"] = "absence"
    models = _Models({answer: _extraction(absent)}, {"No other limit": [_decision("unverifiable")]})
    checker = _Checker()
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom(),
        answers=[_answer("a1", "cv-01", "arm-a", answer)],
        spec=_spec(tmp_path, grounding_checker=CHECKER),
        argv=("--grounding-url", CHECKER_URL),
        hosts={CHECKER_HOST: checker.handle},
    )
    assert checker.requests == [{"pairs": []}]
    assert row["claims"][0]["tier"] == "verifier" and row["checker_failed"] == 0
    # A spec that names no checker: the URL in the environment is never read.
    traits.reset_for_tests()
    models.turns["No other limit"] = [_decision("unverifiable")]
    checker.requests.clear()
    monkeypatch.setenv(cv.GROUNDING_URL_ENV, CHECKER_URL)
    code, _ = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom(),
        answers=[_answer("a1", "cv-01", "arm-a", answer)],
        hosts={CHECKER_HOST: checker.handle},
    )
    assert code == 0 and checker.requests == []


def _page(text: str, follow: dict[str, Any] | None = None) -> dict[str, Any]:
    """A `loom_fetch` page holding `text`; with `follow`, cut by the reply budget, its
    `cut.next` reading on with those arguments."""
    page: dict[str, Any] = {"found": True, "content": text, "complete": follow is None}
    if follow is not None:
        page["cut"] = {
            "reason": "reply_budget",
            "next": {"tool": "loom_fetch", "arguments": follow},
        }
    return {"content": [], "structuredContent": page}


async def test_the_checker_reads_a_long_gold_document_page_by_page_up_to_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The passage that supports the claim is on the document's second page: read through
    the first page's `cut.next`, and left unread past EVIDENCE_PAGES_MAX pages."""
    first = "# Limits\n\n" + "Each export runs in the background.\n" * 40
    follow = {"namespace": "docs", "source_uri": "limits.md", "reply_offset": len(first)}
    tiers = []
    for pages_max in (cv.EVIDENCE_PAGES_MAX, 1):
        traits.reset_for_tests()
        monkeypatch.setattr(cv, "EVIDENCE_PAGES_MAX", pages_max)
        models = _Models({ANSWER_40: _extraction(CLAIM_40)}, {"40 requests": [SEARCH, VERIFY]})
        loom = _Loom(
            {"loom_fetch": [_page(first, follow), _page(LIMITS_DOC)], "loom_search": _hits(LIMIT)}
        )
        _, [row] = await _run(
            tmp_path,
            monkeypatch,
            models,
            loom,
            answers=[_answer("a1", "cv-01", "arm-a", ANSWER_40)],
            spec=_spec(tmp_path, grounding_checker=CHECKER),
            argv=("--grounding-url", CHECKER_URL),
            hosts={CHECKER_HOST: _Checker().handle},
        )
        [claim] = row["claims"]
        fetches = [c["arguments"] for c in loom.calls if c["name"] == "loom_fetch"]
        tiers.append((claim["tier"], fetches[1:]))
        if claim["tier"] == "checker":
            assert "The request limit is 40 per minute" in claim["citations"][0]["excerpt"]
    assert tiers == [("checker", [follow]), ("verifier", [])]


def test_a_passage_is_cut_into_overlapping_windows_and_cited_by_its_best_span() -> None:
    text = "abcdefghij" * 280
    windows = cv.evidence_windows("limits.md", text, 1000, 200)
    assert [w.text for w in windows] == [text[s : s + 1000] for s in (0, 800, 1600, 2400)]
    assert {w.source_uri for w in windows} == {"limits.md"}
    assert cv.evidence_windows("a.md", "too short", 1000, 200) == []
    long = "word " * 300 + "The request limit is 40 per minute. " + "word " * 300
    span = cv.best_span(long.strip(), "The export API allows 40 requests per minute.")
    assert len(span) == cv.EXCERPT_MAX and "limit is 40 per minute" in span
    assert cv.best_span(LIMITS_DOC, "anything") == LIMITS_DOC


async def test_the_checker_sends_its_pairs_in_batches_and_refuses_what_it_cannot_read() -> None:
    seen: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        pairs = json.loads(request.content)["pairs"]
        seen.append(len(pairs))
        scores = [{"id": p["id"], "support": 0.5} for p in pairs]
        return httpx.Response(200, json={"checker": CHECKER, "scores": scores})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        checker = cv.GroundingChecker(client, CHECKER_URL, CHECKER, batch_pairs=2)
        pairs = [(f"w{n}", "claim", "passage") for n in range(5)]
        assert await checker.scores(pairs) == {f"w{n}": 0.5 for n in range(5)}
        assert await checker.reported() == CHECKER
        other = cv.GroundingChecker(client, CHECKER_URL, "checker:other@2", batch_pairs=2)
        with pytest.raises(cv.CheckerError, match=f"names checker '{CHECKER}'"):
            await other.scores(pairs)
    assert seen == [2, 2, 1, 0, 2]

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad)) as client:
        checker = cv.GroundingChecker(client, CHECKER_URL, CHECKER, batch_pairs=2)
        with pytest.raises(cv.CheckerError, match="not JSON"):
            await checker.scores([("w0", "c", "p")])


# ---------------------------------------------------------------- the cascade


def test_a_tier_takes_the_most_decided_outcome_and_a_tie_has_no_confidence() -> None:
    def d(outcome: str, reason: str = "supported") -> cv.ClaimDecision:
        return cv.ClaimDecision(outcome, reason)  # type: ignore[arg-type]

    refuted, unverifiable = d("refuted", "contradicted"), d("unverifiable", "no_evidence")
    decided, confidence = cv.vote([refuted, unverifiable, refuted])
    assert (decided, confidence) == (refuted, pytest.approx(2 / 3))
    assert cv.vote([d("verified")] * 3) == (d("verified"), 1.0)
    assert cv.vote([d("verified"), unverifiable]) == (unverifiable, 0.0)
    assert cv.vote([d("verified"), refuted]) == (refuted, 0.0)


def test_a_tier_stands_at_its_threshold_and_a_missing_one_decides_nothing() -> None:
    assert cv.stands("verifier", 0.0, {})  # no threshold: the tier never abstains
    assert cv.stands("second_family", 0.1, {"verifier": 0.9})
    assert not cv.stands("verifier", 0.79, {"verifier": 0.8})
    assert cv.stands("verifier", 0.8, {"verifier": 0.8})
    assert not cv.stands("verifier", 1.0, {"verifier": None})


def test_each_decision_reads_the_results_in_another_seeded_order() -> None:
    orders = cv.seeded_orders(3, 6, "seed")
    assert sorted(orders) == sorted(itertools.permutations(range(3)))
    assert cv.seeded_orders(3, 6, "seed") == orders
    assert cv.seeded_orders(4, 3, "seed") != cv.seeded_orders(4, 3, "other")
    # More decisions than orders: every order is used, then they repeat.
    assert len(set(cv.seeded_orders(2, 3, "seed"))) == 2
    assert cv.seeded_orders(0, 2, "seed") == [(), ()]


def _two_thirds() -> _Models:
    """A run that refutes the claim, a decision that agrees, and one that cites what the run
    never read and so stands as unverifiable: 2 of 3 refute."""
    return _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {"50 requests": [READS, REFUTE]},
        {"50 requests": [REFUTE, _decision("refuted", "a sentence never read", value="40")]},
    )


def _read_twice() -> _Loom:
    return _Loom({"loom_search": _hits(LIMIT), "loom_fetch": _fetched(LIMITS_DOC)})


@pytest.mark.parametrize(("threshold", "label"), [(0.8, "UNDECIDED"), (0.6, "WRONG")])
async def test_the_verifier_decides_at_its_threshold_or_the_claim_is_undecided(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    threshold: float,
    label: str,
) -> None:
    models = _two_thirds()
    scoring = _scoring(
        tmp_path, alpha=0.1, holdout=HOLDOUT, abstain_thresholds={"verifier": threshold}
    )
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        _read_twice(),
        spec=_spec(tmp_path, decision_repeats=3),
        argv=("--scoring", str(scoring)),
    )
    [claim] = row["claims"]
    assert row["label"] == label
    if label == "UNDECIDED":
        assert (claim["decision"], claim["reason"], claim["tier"], claim["citations"]) == (
            "undecided",
            "abstained",
            "undecided",
            [],
        )
        assert row["tiers"]["undecided"] == 1
        assert "coverage 0.0000" in capsys.readouterr().out
    else:
        assert (claim["decision"], claim["tier"]) == ("refuted", "verifier")
        assert claim["confidence"] == pytest.approx(2 / 3)
        assert "alpha 0.1" in capsys.readouterr().out
    # Two decisions beside the run's own, each over the run's results and blind to the answer.
    assert len(models.decide_prompts) == 2
    for prompt in models.decide_prompts:
        assert CLAIM_50["text"] in prompt and LIMIT in prompt and ANSWER not in prompt
    assert row["usd"] > 0


async def test_the_decisions_read_the_results_in_orders_a_rerun_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At temperature 0 one prompt asked again gives one answer again: each decision reads
    the run's results in another order, seeded by the claim, so a re-run asks the same."""
    prompts = []
    for _ in range(2):
        traits.reset_for_tests()
        models = _Models(
            {ANSWER: _extraction(CLAIM_50)},
            {"50 requests": [READS, REFUTE]},
            {"50 requests": [REFUTE, REFUTE]},
        )
        _, [row] = await _run(
            tmp_path, monkeypatch, models, _read_twice(), spec=_spec(tmp_path, decision_repeats=3)
        )
        assert row["claims"][0]["confidence"] == 1.0
        prompts.append(sorted(models.decide_prompts))
    first = [p.split("### Result 1 (")[1].split(")")[0] for p in prompts[0]]
    assert sorted(first) == ["loom_fetch", "loom_search"]
    assert prompts[0] == prompts[1]


async def test_an_order_that_comes_again_reuses_its_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that read one result has one order: each tier asks it once and counts that
    decision for every repeat, as a model at temperature 0 would answer it again, and the
    run pays only for the requests it sent."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {"50 requests": [SEARCH, REFUTE]},
        {"50 requests": [REFUTE]},
    )
    chat = _Chat({"50 requests": [_decision("unverifiable")]})
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom({"loom_search": _hits(LIMIT)}),
        answers=[_answer(CHOOSING, "cv-01", "arm-a", ANSWER)],
        spec=_spec(tmp_path, decision_repeats=3, second_family=_second()),
        argv=_confidence_run(tmp_path),
        hosts={OPENAI_HOST: chat.handle},
    )
    assert len(models.decide_prompts) == 1 and len(chat.bodies) == 1
    assert row["claims"][0]["tier_outcomes"] == [
        {"tier": "verifier", "outcome": "refuted", "confidence": 1.0},
        {"tier": "second_family", "outcome": "unverifiable", "confidence": 1.0},
    ]
    sent = [b["model"] for b in (*models.bodies, *chat.bodies)]
    paid = sum(turn_cost_usd(m, input_tokens=100, output_tokens=10) for m in sent)
    assert row["usd"] == pytest.approx(paid, abs=1e-6)


async def test_a_claim_the_verifier_leaves_goes_to_the_second_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verifier's run and one decision tie, so its confidence is 0; the second family
    decides over the same results, and when it ties too the claim is undecided."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    spec = _spec(tmp_path, decision_repeats=2, second_family=_second())
    thresholds = {"verifier": 0.8, "second_family": 0.8}
    scoring = _scoring(tmp_path, alpha=0.1, holdout=HOLDOUT, abstain_thresholds=thresholds)
    labels = []
    for second in ([REFUTE, REFUTE], [REFUTE, _decision("unverifiable")]):
        traits.reset_for_tests()
        models = _Models(
            {ANSWER: _extraction(CLAIM_50)},
            {"50 requests": [READS, REFUTE]},
            {"50 requests": [_decision("unverifiable")]},
        )
        chat = _Chat({"50 requests": list(second)})
        _, [row] = await _run(
            tmp_path,
            monkeypatch,
            models,
            _read_twice(),
            spec=spec,
            argv=("--scoring", str(scoring)),
            hosts={OPENAI_HOST: chat.handle},
        )
        [claim] = row["claims"]
        labels.append((row["label"], claim["tier"], claim["confidence"]))
        assert [b["model"] for b in chat.bodies] == ["gpt-4.1"] * 2
        assert all(LIMIT in b["messages"][-1]["content"] for b in chat.bodies)
        assert all(b["response_format"] == {"type": "json_object"} for b in chat.bodies)
        assert len(models.verifier_bodies) == 2  # one tool loop serves both tiers
    assert labels == [("WRONG", "second_family", 1.0), ("UNDECIDED", "undecided", None)]
    summary = json.loads((tmp_path / "out" / "run.json").read_text())
    assert summary["models"] == ["claude-haiku-4-5", "claude-sonnet-4-6", "gpt-4.1"]


async def test_an_error_in_a_tier_ends_the_cascade_as_a_judge_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _no_backoff: None
) -> None:
    overloaded = [httpx.Response(500, text="overloaded") for _ in range(REQUEST_ATTEMPTS)]
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {"50 requests": [SEARCH, REFUTE]},
        {"50 requests": list(overloaded)},
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    chat = _Chat({})
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom({"loom_search": _hits(LIMIT)}),
        spec=_spec(tmp_path, decision_repeats=2, second_family=_second()),
        hosts={OPENAI_HOST: chat.handle},
    )
    assert (row["label"], row["reason"]) == ("ERROR", "judge_failure")
    assert row["claims"][0]["detail"].startswith("decide: http 500")
    assert chat.bodies == []


async def test_a_decision_is_sent_again_after_an_overload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _no_backoff: None
) -> None:
    models = _Models(
        {ANSWER: _extraction(CLAIM_50)},
        {"50 requests": [SEARCH, REFUTE]},
        {"50 requests": [httpx.Response(529, text="overloaded"), REFUTE]},
    )
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom({"loom_search": _hits(LIMIT)}),
        spec=_spec(tmp_path, decision_repeats=2),
    )
    [claim] = row["claims"]
    assert (claim["decision"], claim["confidence"]) == ("refuted", 1.0)
    assert len(models.decide_prompts) == 2  # one order, sent again once


async def test_a_full_cascade_also_asks_the_verifier_and_counts_where_they_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _Models({ANSWER_40: _extraction(CLAIM_40)}, {"40 requests": [SEARCH, VERIFY]})
    loom = _Loom({"loom_fetch": _fetched(LIMITS_DOC), "loom_search": _hits(LIMIT)})
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        loom,
        answers=[_answer("a1", "cv-01", "arm-a", ANSWER_40)],
        spec=_spec(tmp_path, grounding_checker=CHECKER),
        argv=("--grounding-url", CHECKER_URL, "--full-cascade"),
        hosts={CHECKER_HOST: _Checker().handle},
    )
    [claim] = row["claims"]
    assert (row["label"], claim["tier"], claim["confidence"]) == ("CORRECT", "checker", 0.95)
    assert claim["verifier"] == {"tier": "verifier", "outcome": "verified", "confidence": 1.0}
    assert row["grounding"] == {"checked": 1, "agreed": 1}
    assert row["tiers"]["checker"] == 1 and "tier_outcomes" not in claim
    assert json.loads((tmp_path / "out" / "run.json").read_text())["mode"] == "full_cascade"


async def test_a_verifier_error_beside_the_checker_leaves_the_checkers_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a full cascade the checker decided first: the verifier erring beside it is
    recorded, counts neither as agreement nor as disagreement, and the claim stays
    verified."""
    refused = httpx.Response(400, json={"error": {"message": "bad request"}})
    models = _Models({ANSWER_40: _extraction(CLAIM_40)}, {"40 requests": [refused]})
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom({"loom_fetch": _fetched(LIMITS_DOC)}),
        answers=[_answer("a1", "cv-01", "arm-a", ANSWER_40)],
        spec=_spec(tmp_path, grounding_checker=CHECKER),
        argv=("--grounding-url", CHECKER_URL, "--full-cascade"),
        hosts={CHECKER_HOST: _Checker().handle},
    )
    [claim] = row["claims"]
    assert (row["label"], row["errors"]) == ("CORRECT", [])
    assert (claim["decision"], claim["tier"]) == ("verified", "checker")
    assert claim["verifier"] == {"tier": "verifier", "outcome": "error", "confidence": None}
    assert row["grounding"] == {"checked": 0, "agreed": 0}


async def test_a_confidence_run_records_every_tier_and_the_gate_refuses_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bench import judge_calibration as jc

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    models = _Models({ANSWER: _extraction(CLAIM_50)}, {"50 requests": [SEARCH, REFUTE]})
    chat = _Chat({"50 requests": [_decision("unverifiable")]})
    # The held-out answer is left to the held-out run, which measures trust.
    answers = [
        _answer(a, "cv-01", "arm-a", ANSWER, trial=n) for n, a in enumerate((HELD, CHOOSING))
    ]
    _, [row] = await _run(
        tmp_path,
        monkeypatch,
        models,
        _Loom({"loom_search": _hits(LIMIT)}),
        answers=answers,
        spec=_spec(tmp_path, second_family=_second()),
        argv=_confidence_run(tmp_path),
        hosts={OPENAI_HOST: chat.handle},
    )
    assert row["answer_id"] == CHOOSING
    [claim] = row["claims"]
    assert claim["tier_outcomes"] == [
        {"tier": "verifier", "outcome": "refuted", "confidence": 1.0},
        {"tier": "second_family", "outcome": "unverifiable", "confidence": 1.0},
    ]
    assert (row["label"], claim["tier"]) == ("WRONG", "verifier")
    # The thresholds mode reads each tier's label off these rows.
    assert jc.tier_label(row["claims"], "verifier", cv.DECIDED) == ("WRONG", 1.0)
    assert jc.tier_label(row["claims"], "checker", cv.DECIDED) is None
    assert json.loads((tmp_path / "out" / "run.json").read_text())["mode"] == "record_confidence"
    printed = capsys.readouterr().out
    assert "outside the held-out half: 1 answers" in printed
    assert "confidence run" in printed and "coverage" not in printed
    rows = _rows(5)
    rows[0]["claims"] = row["claims"]
    assert cv.gate(_gate_args(tmp_path, rows)) == 2
    assert "is a --record-confidence run" in capsys.readouterr().err


def test_the_gate_withholds_an_arm_past_the_undecided_cap_and_prints_its_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _rows(20)
    for row in rows[20:23]:
        row.update(label="UNDECIDED", repeat_labels=["UNDECIDED"] * 3)
        row["tiers"].update(verifier=0, undecided=3)
    assert cv.gate(_gate_args(tmp_path, rows)) == 3
    printed = capsys.readouterr().out
    assert "undecided=3 (0.1500)" in printed and "undecided_limit=0.1" in printed
    assert (
        "arm-b: coverage 0.8500 (checker 0.0000, verifier 0.8500, second_family 0.0000, "
        "undecided 0.1500); no abstention" in printed
    )
    # Under a wider cap the undecided items leave both arms and the rest is compared.
    assert cv.gate(_gate_args(tmp_path, rows, "--gate-undecided-limit", "0.2")) == 3
    assert "gate: n=17" in capsys.readouterr().out
