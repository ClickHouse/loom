"""An operator backfills a large source, sizes a reranker from the reranker operations
page, and returns to steady settings, step by step, through the Python SDK.

Each answer in `tests/fixtures/journeys/backfill/` is held to its op's output model, and
its request to the op's input model, before the scripted server serves it, and each step
reads the answer through that model: a field renamed or dropped by an op the journey
crosses fails here. So does a backfill setting that no longer changes live, the page's
endpoint entry refused by the settings, or a load report the harness no longer writes."""

from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent
from pydantic import ValidationError

from bench import documents_scale_load
from bench._gate import VERDICTS
from server.cli.knowledge_vector_search import status_lines
from server.core.evidence import Evidence
from server.core.read_envelope import rerank_leg
from server.core.settings_overrides import check_field
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import rerank_endpoints, rerank_unmatched, settings
from tests.unit._docs_tables import ROOT, section

FIXTURES = ROOT / "tests" / "fixtures" / "journeys" / "backfill"
PAGE = ROOT / "docs" / "operations" / "reranker.md"
RULES = ROOT / "deploy" / "helm" / "loom" / "rules" / "sources.rules.yaml"
LOOM = "http://loom.example.com"
# The journey's clock: the fixtures' dates are read against it, never the wall clock.
NOW = datetime(2030, 3, 1, tzinfo=UTC)
# The window a backfilling source lists first.
RECENT = timedelta(days=30)
# What the operator raises for the backfill with `loom settings set`.
BACKFILL = {"knowledge_source_sync_concurrency": 16, "knowledge_source_max_documents": 2_000_000}
# The settings the page's `## Configure an endpoint` sets, in the order
# `rerank_endpoints` takes them.
ENTRY = ("rerank_endpoints_json", "rerank_endpoint_options_json")
QUERY = {"query": "refund window", "sections": ["knowledge"]}

Step = tuple[str, dict[str, Any], dict[str, Any]]


def _page_entry() -> dict[str, str]:
    text = section(PAGE, "## Configure an endpoint")
    return {name: re.findall(rf"{name} '(\{{.*\}})'", text)[0] for name in ENTRY}


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The page's endpoint in force, as the operator stores it."""
    entry = _page_entry()
    for name, value in entry.items():
        monkeypatch.setattr(settings, name, check_field(name, value))
    return entry


def _steps(folder: Path = FIXTURES) -> list[Step]:
    """Each fixture's op, request and answer, in file order, each held to its op's models;
    a fixture naming an op the registry lacks raises KeyError."""
    steps = []
    for path in sorted(folder.glob("*.json")):
        fixture = json.loads(path.read_text(encoding="utf-8"))
        op = OPERATIONS_BY_NAME[fixture["op"]]
        op.input_model.model_validate(fixture["request"])
        op.output_model.model_validate(fixture["answer"])
        steps.append((fixture["op"], fixture["request"], fixture["answer"]))
    return steps


class _Server:
    """Answers each call with the next step's answer, once the call is that step's op and
    sends every field of the step's request."""

    def __init__(self) -> None:
        self.steps = deque(_steps())

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op, sent, answer = self.steps.popleft()
        body = json.loads(request.content)
        assert request.url.path == f"/v1/{op}"
        assert all(body.get(k) == v for k, v in sent.items()), (op, body)
        return httpx.Response(200, json=answer)


async def _journey(agent: Agent, entry: dict[str, str]) -> None:
    async def ask(op: str, **fields: Any) -> Any:
        return OPERATIONS_BY_NAME[op].output_model.model_validate(await agent.call(op, **fields))

    def hits(answer: Any) -> list[Evidence]:
        return [Evidence.model_validate(h) for h in answer.knowledge["results"]]

    # The backfill's settings change live, with no restart.
    for name, value in BACKFILL.items():
        assert check_field(name, value) == value

    # Health → Sources: the listing source's rate, and no full listing yet; an alert
    # fires for a source left behind its bound.
    listing, done = (await ask("knowledge.source.list_org")).sources
    assert listing.progress is not None and listing.progress.rate_per_hour
    assert listing.first_full_at == "" and done.first_full_at
    assert "alert: LoomSourceSyncBehind" in RULES.read_text(encoding="utf-8")

    # A search during the backfill reads the newest documents first.
    found = hits(await ask("search.query", **QUERY))
    assert found and all(NOW - datetime.fromisoformat(h.created_at or "") <= RECENT for h in found)

    # The graph index serves the whole namespace.
    status = await ask("knowledge.vector_search_status")
    lines = status_lines(status.model_dump(mode="json"))
    assert "  whole namespace: configured hnsw; serving hnsw; ready" in lines

    # The namespace's model budget is raised for the backfill's spend.
    budget = await ask("collection.budget_set", daily_cost_cap_usd=400.0)
    assert budget.changed and budget.daily_cost_cap_usd == 400.0

    # The page's endpoint, each value naming the other, reranks a search.
    assert rerank_unmatched(settings) == []
    [endpoint] = rerank_endpoints(*entry.values())
    reranked = await ask("search.query", **QUERY, rerank=endpoint)
    assert reranked.coverage.legs[0].rerank == rerank_leg(endpoint, "applied", None)
    assert all(
        h.ranked_by == f"rerank:{endpoint}" and h.rerank_score is not None for h in hits(reranked)
    )

    # A rerank past its timeout serves the fused order and says why.
    timed_out = await ask("search.query", **QUERY, rerank=endpoint)
    assert timed_out.coverage.legs[0].rerank == rerank_leg(endpoint, "skipped", "timeout")
    assert {h.ranked_by for h in hits(timed_out)} == {"fusion"}

    # Steady state: every source has finished a full listing.
    assert all(s.first_full_at for s in (await ask("knowledge.source.list_org")).sources)


def test_an_operator_backfills_a_source_and_sizes_a_reranker(
    configured: dict[str, str],
) -> None:
    server = _Server()

    async def run() -> None:
        agent = Agent(
            org="acme",
            namespace="docs",
            agent="ops",
            api_key="journey-token",
            base_url=LOOM,
            auto_run=False,
            mentor_brief=False,
            retry={"max_attempts": 1},
        )
        agent.transport._client = httpx.AsyncClient(
            base_url=LOOM, transport=httpx.MockTransport(server)
        )
        try:
            await _journey(agent, configured)
        finally:
            await agent.close()

    asyncio.run(run())
    assert not server.steps, "a step's answer was never read"


def test_the_load_report_carries_every_row_and_a_passing_verdict() -> None:
    report = json.loads((FIXTURES / "reports" / "load.json").read_text(encoding="utf-8"))
    rows = report["rows"]
    assert set(rows) == set(documents_scale_load.RUN_ROWS)
    assert {row["verdict"] for row in rows.values()} <= set(VERDICTS)
    assert rows["refusals"]["verdict"] == "pass"
    assert report["verdict"]["verdict"] == "pass"


def _fixture(folder: Path, **fields: Any) -> Path:
    """`folder` holding the journey's first fixture with `fields` replaced."""
    first = min(FIXTURES.glob("*.json"))
    fixture = json.loads(first.read_text(encoding="utf-8")) | fields
    (folder / first.name).write_text(json.dumps(fixture), encoding="utf-8")
    return folder


def test_a_fixture_off_its_ops_models_fails(tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        _steps(_fixture(tmp_path, op="knowledge.source.no_such_op"))
    with pytest.raises(ValidationError):
        _steps(_fixture(tmp_path, answer={"sources": [{"first_full_at": 3}]}))
