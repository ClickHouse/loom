"""An operator backfills a large source, sizes a reranker from the reranker operations
page, returns to steady settings once every source is listed in full, and waits for the
graph index to warm on every replica before the load test, step by step, through the
`loom` CLI and the Python SDK against a scripted server.

Each op answer a step reads is a fixture under `tests/fixtures/journeys/backfill/` with
the request it answers, held to the op's models
(`test_assistant_journey_fixtures.problems`) before the scripted server serves it, and
each SDK step reads its answer through the op's output model. `loom settings set` and
`loom rechunk` hold the deployment's stores themselves: here the settings store is a dict
and the re-chunk's counts are given. A field renamed or dropped by an op the journey
crosses fails here; so does a backfill setting that no longer changes live, or no longer
resets to the value the deployment started with, a CLI line a step reads that changed,
the page's endpoint entry refused by the settings, a backfill report field the worker
backfill leg no longer reports, or a load report row or verdict the load harness no
longer names."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent

from bench import documents_scale, documents_scale_load
from bench._gate import VERDICTS
from server.auth import machines
from server.cli import app as cli_app
from server.cli import knowledge_source, ops, settings_cmd
from server.core import runtime_overrides as ro
from server.core import settings_overrides as so
from server.core.evidence import Evidence
from server.core.read_envelope import rerank_leg
from server.insights.app.admin_models import RatelimitSetInput, RatelimitSetOutput
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import Settings, rerank_endpoints, rerank_unmatched, settings
from tests.unit import test_bench_documents_scale as worker_leg
from tests.unit._docs_tables import ROOT
from tests.unit.test_assistant_journey_fixtures import problems
from tests.unit.test_reranker_operations_page import ENTRY, page_entry

FIXTURES = ROOT / "tests" / "fixtures" / "journeys" / "backfill"
LOAD_REPORT = ROOT / "tests" / "fixtures" / "backfill_load_report.json"
WORKER_REPORT = ROOT / "tests" / "fixtures" / "backfill_worker_report.json"
RULES = ROOT / "deploy" / "helm" / "loom" / "rules" / "sources.rules.yaml"
LOOM = "http://loom.example.com"
RATELIMIT = "/v1/admin/ratelimit.set"
# The journey's clock: the fixtures' dates are read against it, never the wall clock.
NOW = datetime(2030, 3, 1, tzinfo=UTC)
# The window a backfilling source lists first.
RECENT = timedelta(days=30)
# The live settings the operator raises for the backfill with `loom settings set`.
BACKFILL = {"knowledge_source_sync_concurrency": 16, "knowledge_source_max_documents": 2_000_000}
# Read once at startup, so it is set in the environment before a restart.
TURNS = "knowledge_source_worker_turn_concurrency"
# The org's bucket the worker fleet's writes draw from, raised for the backfill and
# cleared after it.
WORKER = "source.worker.write"
BUCKET = ("org=acme", f"op_class={WORKER}")
RAISED = ("capacity:=600", "rate:=60")
# The documents an hour a backfill stores at least: the worker-backfill leg's bar.
_FULL = documents_scale.SIZES["full"]
BACKFILL_PER_HOUR = _FULL.worker_docs * 3600 / _FULL.worker_bar_s
EMBEDDER = "acme-embed"
QUERY = {"query": "refund window", "sections": ["knowledge"]}
USAGE = {"from_date": "2030-02-27", "to_date": "2030-03-01", "group_by": ["source", "model"]}
# What `loom rechunk --source wiki` finds after the window settings changed: the changed
# documents keep the vectors of their unchanged windows.
RECHUNKED = ops.ClassCounts(documents=40, windows=820, re_embedded=60, reused=760, cost_usd=0.0012)

Step = tuple[str, dict[str, Any], dict[str, Any]]


def _steps() -> deque[Step]:
    """Each fixture's op, request and answer, in file order; AssertionError naming every
    fixture off its op's models."""
    paths = sorted(FIXTURES.glob("*.json"))
    assert not (wrong := [p for path in paths for p in problems(path)]), wrong
    held = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    return deque((h["op"], h["request"], h["answer"]) for h in held)


class _Server:
    """The deployment the SDK and the CLIs call: each op call answered with the next
    step's answer once the call is that step's op and sends every field of the step's
    request, and the rate-limit route answered as its handler answers an org override
    installed or cleared. `sent` is the body of the last call."""

    def __init__(self) -> None:
        self.steps = _steps()
        self.sent: dict[str, Any] = {}

    def answer(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.sent = body
        if path == RATELIMIT:
            sent = RatelimitSetInput.model_validate(body)
            limit = {"capacity": sent.capacity, "rate": sent.rate}
            stored = {"ok": True, "scope": "org", "key": sent.org, "op_class": sent.op_class}
            stored |= {"cleared": True} if sent.clear else limit
            return RatelimitSetOutput.model_validate(stored).model_dump(mode="json")
        op, request, answer = self.steps.popleft()
        assert path == f"/v1/{op}", (path, op)
        assert all(body.get(k) == v for k, v in request.items()), (op, body)
        return answer

    def http(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        return httpx.Response(200, json=self.answer(request.url.path, body))

    def post_op(
        self, base_url: str, op: str, body: dict[str, Any], token: str, timeout: float = 90.0
    ) -> tuple[int, dict[str, Any]]:
        return 200, self.answer(f"/v1/{op}", body)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, ...], Any]:
    """The deployment's live overrides as `loom settings set` stores them, each applied to
    this process's settings and undone after the test."""
    for state in ("_started_with", "_applied", "_left_out"):
        monkeypatch.setattr(so, state, {})
    for state in ("_derived", "_warned"):
        monkeypatch.setattr(so, state, set())
    monkeypatch.setattr(so, "_adopted", so._adopted)
    for name in (*BACKFILL, *ENTRY):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    rows: dict[tuple[str, ...], Any] = {}

    async def put(kind: str, key: tuple[str, ...], value: Any, **_: Any) -> None:
        rows[key] = value

    async def clear(kind: str, key: tuple[str, ...], **_: Any) -> None:
        del rows[key]

    async def load(**_: Any) -> ro.Snapshot:
        return {so.KIND: dict(rows)}

    async def emit(event: str, **_: Any) -> str:
        return ""

    async def fleet_at(ch: Any, migration: int) -> bool:
        return True  # every live process runs this release

    monkeypatch.setattr(ro, "put", put)
    monkeypatch.setattr(ro, "clear", clear)
    monkeypatch.setattr(ro, "load", load)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(settings_cmd, "run_connected", lambda run, **_: asyncio.run(run(None)))
    return rows


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    """`_Server` behind every client the SDK and the CLIs build, with the session the
    `loom` CLI reads pointed at it."""
    scripted = _Server()
    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        return real(*args, **{**kw, "transport": httpx.MockTransport(scripted.http)})

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(knowledge_source, "post_op", scripted.post_op)
    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("journey-token", "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setenv("LOOM_BASE_URL", LOOM)
    monkeypatch.setenv("LOOM_API_KEY", "journey-token")
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.chdir(tmp_path)
    return scripted


@pytest.fixture
def rechunked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The runs `loom rechunk` asks for, each answering `RECHUNKED`."""
    runs: list[dict[str, Any]] = []

    async def rechunk_documents(org: str, namespace: str, **kw: Any) -> ops.RechunkCounts:
        runs.append({"org": org, "namespace": namespace, **kw})
        return ops.RechunkCounts(
            org,
            namespace,
            namespace,
            source=kw["source"],
            documents=900,
            unchanged=860,
            rewritten=RECHUNKED.documents,
            classes={"prose": RECHUNKED},
            dry_run=kw["dry_run"],
            model=EMBEDDER,
        )

    monkeypatch.setattr(ops, "rechunk_documents", rechunk_documents)
    monkeypatch.setattr(ops, "run_connected", lambda run, **_: asyncio.run(run(None)))
    return runs


def _ask(op: str, **fields: Any) -> Any:
    """`op` called through the Python SDK, its answer read through the op's output model."""

    async def call() -> Any:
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
        try:
            return await agent.call(op, **fields)
        finally:
            await agent.close()

    return OPERATIONS_BY_NAME[op].output_model.model_validate(asyncio.run(call()))


def _hits(answer: Any) -> list[Evidence]:
    return [Evidence.model_validate(h) for h in answer.knowledge["results"]]


def _worker_row() -> dict[str, Any]:
    """A row the worker-backfill leg of `bench/documents_scale.py` reports, from a short
    run against the scripted server of that leg's tests: the fields a backfill report
    holds."""
    with pytest.MonkeyPatch.context() as mp:
        return worker_leg.backfill_row(worker_leg.worker_server(mp))


def test_an_operator_backfills_at_scale_and_returns_to_steady_settings(
    server: _Server,
    stored: dict[tuple[str, ...], Any],
    rechunked: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def loom(*argv: str) -> tuple[int, str, str]:
        rc = cli_app.main(list(argv))
        printed = capsys.readouterr()
        return rc, printed.out, printed.err

    # 1. The backfill's settings change live, with no restart. The worker turns are read
    # at startup, so the CLI refuses them and names the environment variable to set. The
    # worker fleet's org bucket is raised.
    steady = {name: getattr(settings, name) for name in BACKFILL}
    for name, value in BACKFILL.items():
        applied = f"✓ set: {name} = {value} (override)\n"
        assert loom("settings", "set", name, str(value)) == (0, applied, "")
        assert stored[(name,)] == getattr(settings, name) == value
    rc, _, err = loom("settings", "set", TURNS, "4")
    assert rc == 2 and f"LOOM_{TURNS.upper()}" in err and (TURNS,) not in stored
    monkeypatch.setenv(f"LOOM_{TURNS.upper()}", "4")
    assert getattr(Settings(_env_file=None), TURNS) == 4
    rc, out, _ = loom("call", RATELIMIT, *BUCKET, *RAISED)
    raised = RatelimitSetOutput.model_validate_json(out)
    assert rc == 0 and (raised.scope, raised.key) == ("org", "acme")
    assert (raised.op_class, raised.capacity, raised.rate) == (WORKER, 600, 60)

    # 2. Health → Sources: the listing source's rate, and no full listing yet; an alert
    # fires for a source left behind its bound.
    listing, done = _ask("knowledge.source.list_org").sources
    assert listing.progress is not None and listing.progress.rate_per_hour
    assert listing.first_full_at == "" and done.first_full_at
    assert "alert: LoomSourceSyncBehind" in RULES.read_text(encoding="utf-8")

    # 3. A search during the backfill reads the newest documents first.
    found = _hits(_ask("search.query", **QUERY))
    assert found and all(NOW - datetime.fromisoformat(h.created_at or "") <= RECENT for h in found)

    # 4. The sync's embedding spend is booked to the source under the embedding model, an
    # unchanged re-sync books none, and a re-chunk's dry run reports the vectors of the
    # unchanged windows it would reuse.
    def spend() -> dict[str, int]:
        rows = _ask("cost.summary", **USAGE).rows
        return {r.model: r.embed_tokens for r in rows if r.source_name == "wiki" and r.embed_tokens}

    synced = spend()
    assert set(synced) == {EMBEDDER} and spend() == synced
    rc, out, _ = loom("rechunk", "--org", "acme", "--namespace", "docs", "--source", "wiki")
    [total] = [line.split() for line in out.splitlines() if line.startswith("total ")]
    assert rc == 0 and int(total[4]) == RECHUNKED.reused
    assert [(r["source"], r["dry_run"]) for r in rechunked] == [("wiki", True)]

    # 5. The namespace's model budget, spent by the backfill, is raised, and the next
    # answer refuses nothing for the cap.
    assert _ask("cost.budget_status").over_cap
    budget = _ask("collection.budget_set", daily_cost_cap_usd=400.0)
    assert budget.changed and budget.daily_cost_cap_usd == 400.0
    after = _ask("cost.budget_status")
    assert not after.over_cap and after.cap_usd == 400.0

    # 6. The page's endpoint entry, stored as written, reranks a search; a rerank past its
    # timeout serves the fused order and says why.
    for name, written in page_entry().items():
        rc, out, _ = loom("settings", "set", name, written)
        assert rc == 0 and out.startswith(f"✓ set: {name} = ")
        assert stored[(name,)] == getattr(settings, name) == so.check_field(name, written)
    assert rerank_unmatched(settings) == []
    [endpoint] = rerank_endpoints(*(getattr(settings, name) for name in ENTRY))
    # A fixture's request holds no `rerank`: the name is valid only once the entry is stored.
    reranked = _ask("search.query", **QUERY, rerank=endpoint)
    assert server.sent["rerank"] == endpoint
    assert reranked.coverage.legs[0].rerank == rerank_leg(endpoint, "applied", None)
    assert all(
        h.ranked_by == f"rerank:{endpoint}" and h.rerank_score is not None for h in _hits(reranked)
    )
    timed_out = _ask("search.query", **QUERY, rerank=endpoint)
    assert server.sent["rerank"] == endpoint
    assert timed_out.coverage.legs[0].rerank == rerank_leg(endpoint, "skipped", "timeout")
    assert {h.ranked_by for h in _hits(timed_out)} == {"fusion"}

    # 7. Every source has finished a full listing, so the backfill's overrides are reset
    # to the values the deployment started with, and the org's bucket is cleared back to
    # its default.
    complete = _ask("knowledge.source.list_org").sources
    assert all(s.first_full_at for s in complete)
    for name, value in steady.items():
        rc, out, _ = loom("settings", "reset", name)
        assert rc == 0 and out.startswith(f"✓ reset: {name} = {json.dumps(value)} (")
        assert "(override)" not in out and (name,) not in stored
        assert getattr(settings, name) == value
    rc, out, _ = loom("call", RATELIMIT, *BUCKET, "clear:=true")
    cleared = RatelimitSetOutput.model_validate_json(out)
    assert rc == 0 and cleared.cleared and (cleared.key, cleared.op_class) == ("acme", WORKER)

    # 8. Graph builds start once the sources' first full listings are done, and reads take
    # the ivf copy until they finish: the load test waits for the graph index to serve the
    # whole namespace, warm on every replica.
    rc, out, _ = loom(
        "knowledge", "vector-search", "status", "--org", "acme", "--namespace", "docs"
    )
    lines = [line.strip() for line in out.splitlines()]
    assert rc == 0 and "whole namespace: configured hnsw; serving hnsw; ready" in lines
    assert "cold" not in out
    warm = [line.partition(": warm since ") for line in lines if line.startswith("Replica ")]
    assert [replica for replica, _, _ in warm] == ["Replica 1", "Replica 2"]
    listed = max(datetime.fromisoformat(s.first_full_at) for s in complete)
    assert all(datetime.fromisoformat(since.rstrip(".")) > listed for _, _, since in warm)

    # Outcome: the worker-backfill leg stored the backfill rate and met its bars, and the
    # load test beside the search load refused nothing with a 429 and passed.
    assert not server.steps, "a step's answer was never read"
    backfilled = json.loads(WORKER_REPORT.read_text(encoding="utf-8"))
    assert backfilled.keys() == _worker_row().keys()
    assert backfilled["misses"] == [] and backfilled["docs_per_hour"] >= BACKFILL_PER_HOUR
    report = json.loads(LOAD_REPORT.read_text(encoding="utf-8"))
    rows = report["rows"]
    assert set(rows) == set(documents_scale_load.RUN_ROWS)
    assert {row["verdict"] for row in rows.values()} <= set(VERDICTS)
    assert rows["refusals"]["verdict"] == "pass" and rows["refusals"]["by_tier"] == {}
    assert report["verdict"]["verdict"] == "pass"
