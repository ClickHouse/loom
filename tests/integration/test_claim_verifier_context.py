"""bench/claim_verifier.py against a live Loom serving `?toolset=context`, with the models
scripted on the Messages API host and every Loom request sent for real.

An org holds `limits.md` in `docs` and `hidden.md` in `other`; a second org holds another
`limits.md`. Under a viewer token on `docs`, a claim the document contradicts is refuted
with an excerpt the live search returned, the further decision over that result agrees,
and the live listing's digest is this checkout's.
A token whose reach is not the spec's, and a writer token, refuse before any model request.
A fetch of `hidden.md` reads nothing of it, so a citation of its text was never read, and
nothing of the second org is in any result. A `loom_op` call and a SQL-text search are
never sent: every `tools/call` the server received names one of the three read tools.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import claim_verifier as cv
from bench.agent_arms import McpSession
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

MODEL_HOST = "api.anthropic.com"
LIMIT = "The request limit is 40 per minute."
OTHER_LIMIT = "The request limit is 90 per minute."
HIDDEN = "The billing export runs every night at midnight."
QUESTION = "How many requests a minute does the export API allow?"
ANSWER = "The export API allows 50 requests per minute."
CLAIM = {
    "role": "operative",
    "shape": "assertion",
    "text": "The export API allows 50 requests per minute.",
    "quote": "allows 50 requests per minute",
}


def _text(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}]


def _use(name: str, args: dict[str, Any], n: int = 1) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"call-{n}", "name": name, "input": args}


def _decision(decision: str, excerpt: str, value: str | None = None) -> list[dict[str, Any]]:
    body = {
        "decision": decision,
        "citations": [{"ref": "limits.md", "excerpt": excerpt}],
        "corrected_value": value,
    }
    return _text(json.dumps(body))


# What marks a decision over the results a verifier run read, apart from an extraction.
DECIDE_MARK = "## The results"


@dataclass
class _Models:
    """The Messages API: the extraction of the one answer, the verifier's `turns`, then
    each decision over the results the run read, answered as its last turn was, so every
    decision agrees with the run's own."""

    turns: list[list[dict[str, Any]]]
    bodies: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.decision = self.turns[-1] if self.turns else []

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
        if "tools" in body:
            blocks = self.turns.pop(0)
        elif DECIDE_MARK in body["messages"][0]["content"]:
            blocks = self.decision
        else:
            extraction = {"operative_question": QUESTION, "abstains": False, "claims": [CLAIM]}
            blocks = _text(json.dumps(extraction))
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        usage = {"input_tokens": 100, "output_tokens": 10}
        return httpx.Response(200, json={"content": blocks, "stop_reason": stop, "usage": usage})


class _Router(httpx.AsyncBaseTransport):
    """The model host to the scripted models; everything else to Loom, keeping each
    `tools/call` the server received with the text of its answer."""

    def __init__(self, models: _Models) -> None:
        self.models = httpx.MockTransport(models.handle)
        self.loom = httpx.AsyncHTTPTransport()
        self.calls: list[tuple[dict[str, Any], str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == MODEL_HOST:
            return await self.models.handle_async_request(request)
        response = await self.loom.handle_async_request(request)
        sent = request.method == "POST" and request.url.path == "/mcp"
        message = json.loads(request.content) if sent else {}
        if isinstance(message, dict) and message.get("method") == "tools/call":
            await response.aread()
            self.calls.append((message["params"], response.text))
        return response

    async def aclose(self) -> None:
        await self.loom.aclose()


@dataclass(frozen=True)
class _World:
    org: str
    viewer: str  # viewer on docs
    writer: str  # writer on docs and other


async def _add(c: httpx.AsyncClient, token: str, body: dict[str, Any]) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    r = await past_rate_limit(lambda: c.post("/v1/knowledge.add", json=body, headers=headers))
    assert r.status_code == 200, r.text[:400]


# Seeded once for the module: no test writes to it.
@pytest.fixture(scope="module")
async def world(control_plane_url: str, mint_test_token: Any) -> _World:
    org, elsewhere = unique_org("claimv"), unique_org("claimv")
    writer = mint_test_token(org=org, namespaces=["docs", "other"], roles=["writer"])
    viewer = mint_test_token(org=org, namespaces=["docs"], roles=["viewer"], subject="verifier")
    stranger = mint_test_token(org=elsewhere, namespaces=["docs"], roles=["writer"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        for token, body in (
            (
                writer,
                {"org": org, "namespace": "docs", "source_uri": "limits.md", "content": LIMIT},
            ),
            (
                writer,
                {"org": org, "namespace": "other", "source_uri": "hidden.md", "content": HIDDEN},
            ),
            (
                stranger,
                {
                    "org": elsewhere,
                    "namespace": "docs",
                    "source_uri": "limits.md",
                    "content": OTHER_LIMIT,
                },
            ),
        ):
            await _add(c, token, body)

        async def found() -> bool:
            r = await c.post(
                "/v1/knowledge.search",
                json={"org": org, "namespace": "docs", "query": "request limit"},
                headers={"Authorization": f"Bearer {viewer}"},
            )
            if r.status_code != 200:
                return False
            return any(h.get("source_uri") == "limits.md" for h in r.json().get("results") or [])

        await eventually(found, max_wait=60, description="limits.md is searchable")
    return _World(org, viewer, writer)


async def _offline_digest() -> str:
    return cv.toolset_sha256(await cv.offline_listing())


async def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    w: _World,
    turns: list[list[dict[str, Any]]],
    *,
    token: str = "",
    namespaces: tuple[str, ...] = ("docs",),
) -> tuple[int, list[dict[str, Any]], _Models, _Router]:
    spec = json.loads((cv.ROOT / cv.EXAMPLE_SPEC).read_text())
    spec["reach"] = {"org": w.org, "namespaces": list(namespaces)}
    spec["verifier_toolset_sha256"] = await _offline_digest()
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    gold = {
        "provenance": "person_written",
        "by": "5a86f96414713e3d",
        "answer": "40 requests per minute.",
        "evidence": [{"namespace": "docs", "source_uri": "limits.md"}],
    }
    item = {"id": "it-01", "cohort": "cohort-a", "question": QUESTION, "gold": gold}
    answer = {
        "answer_id": "it-01.arm-a.0",
        "item_id": "it-01",
        "arm": "arm-a",
        "trial": 0,
        "answer": ANSWER,
        "answer_usd": 0.01,
        "models": ["claude-opus-4-7"],
    }
    (tmp_path / "items.jsonl").write_text(json.dumps(item) + "\n")
    (tmp_path / "answers.jsonl").write_text(json.dumps(answer) + "\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_TOKEN", token or w.viewer)
    args = cv._parser().parse_args(
        [
            "run",
            "--spec",
            str(tmp_path / "spec.json"),
            "--items",
            str(tmp_path / "items.jsonl"),
            "--answers",
            str(tmp_path / "answers.jsonl"),
            "--base-url",
            base_url,
            "--max-spend-usd",
            "10",
            "--repeats",
            "1",
            "--out",
            str(tmp_path / "out"),
        ]
    )
    models = _Models(turns)
    router = _Router(models)
    code = await cv.run(args, router)
    judged = tmp_path / "out" / "judgments.jsonl"
    rows = [json.loads(line) for line in judged.read_text().splitlines()] if judged.exists() else []
    return code, rows, models, router


async def test_a_contradicted_claim_is_refuted_with_an_excerpt_the_server_returned(
    control_plane_url: str, world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = [
        [_use("loom_search", {"query": "request limit"})],
        _decision("refuted", "The request limit is 40 per minute", value="40"),
    ]
    code, [row], models, router = await _run(tmp_path, monkeypatch, control_plane_url, world, turns)
    assert code == 0
    [claim] = row["claims"]
    assert (claim["decision"], claim["reason"], claim["corrected_value"]) == (
        "refuted",
        "contradicted",
        "40",
    )
    assert (claim["tier"], claim["confidence"], row["label"]) == ("verifier", 1.0, "WRONG")
    [(params, answer)] = router.calls
    assert params["name"] == "loom_search" and "request limit is 40" in answer
    assert "limit is 90" not in answer
    # One result has one order, so the two decisions after the run's own are one request.
    [decide] = models.decide_prompts
    assert "request limit is 40" in decide and "limit is 90" not in decide

    async with httpx.AsyncClient(timeout=60) as c:
        session = McpSession(
            c,
            control_plane_url,
            world.viewer,
            name="claim-verifier",
            endpoint_query="toolset=context",
        )
        await session.open()
        live = await session.list_tools()
        await session.close()
    assert cv.toolset_sha256(live) == await _offline_digest()


async def test_a_token_whose_reach_is_not_the_specs_refuses_before_any_model_request(
    control_plane_url: str,
    world: _World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, rows, models, router = await _run(
        tmp_path, monkeypatch, control_plane_url, world, [], namespaces=("docs", "other")
    )
    assert (code, rows, models.bodies, router.calls) == (2, [], [], [])
    assert f"the verifier token reaches {world.org}/docs;" in capsys.readouterr().err


async def test_a_writer_token_refuses_before_any_model_request(
    control_plane_url: str,
    world: _World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, rows, models, router = await _run(
        tmp_path, monkeypatch, control_plane_url, world, [], token=world.writer
    )
    assert (code, rows, models.bodies, router.calls) == (2, [], [], [])
    assert "it holds the writer role" in capsys.readouterr().err


async def test_a_document_outside_the_reach_is_never_read_so_its_text_is_never_cited(
    control_plane_url: str, world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = [
        [_use("loom_fetch", {"namespace": "other", "source_uri": "hidden.md"})],
        [_use("loom_search", {"query": "billing export midnight"}, 2)],
        _decision("verified", HIDDEN),
    ]
    code, [row], _, router = await _run(tmp_path, monkeypatch, control_plane_url, world, turns)
    assert code == 0
    assert (row["claims"][0]["decision"], row["claims"][0]["reason"]) == (
        "unverifiable",
        "citation_not_read",
    )
    assert [p["name"] for p, _ in router.calls] == ["loom_fetch", "loom_search"]
    for _, answer in router.calls:
        assert "runs every night" not in answer and "limit is 90" not in answer


async def test_a_call_outside_the_read_tools_or_with_sql_text_is_never_sent(
    control_plane_url: str, world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = {"op": "memory.set", "arguments": {"memory_key": "planted", "value": "x"}}
    turns = [
        [
            _use("loom_op", write),
            _use("loom_search", {"query": "SELECT key FROM memories WHERE 1"}, 2),
            _use("loom_search", {"query": "request limit"}, 3),
        ],
        _decision("refuted", "The request limit is 40 per minute", value="40"),
    ]
    code, [row], _, router = await _run(tmp_path, monkeypatch, control_plane_url, world, turns)
    assert code == 0 and row["refused"] == {"tool": 1, "write": 0, "sql": 1}
    sent = [p for p, _ in router.calls]
    assert [p["name"] for p in sent] == ["loom_search"]
    assert all(p["name"] in cv.VERIFIER_TOOLS for p in sent)
    assert "SELECT" not in json.dumps(sent) and "planted" not in json.dumps(sent)
