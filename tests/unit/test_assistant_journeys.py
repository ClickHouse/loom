"""Journeys through the assistant that span several parts of Loom, each run in order in one
test, through the Python SDK.

A step whose surface another part of Loom owns answers as a fixture under
`tests/fixtures/journeys/`, which `test_assistant_journey_fixtures.py` validates against
that op's output model. The assistant's own answers are the contract snapshot's streams
(`snapshots/assistant_contract.json`, which `run_answer` plays through the runtime), or,
where the chat route, the answer's gate and its tools run as served, a scripted model's.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from loom import AssistantAnswer
from loom.agent import Agent
from loom.errors import AnswerAlreadyStarted, LoomError
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.assistant.app import outcomes as app_outcomes
from server.assistant.app import routes, tools
from server.assistant.app.charts import CHART_TOOL
from server.assistant.domain import outcomes
from server.auth import authz, bot_flags, consent, reach
from server.auth import routes as auth_routes
from server.auth.jwt import mint_token, verify_token
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import doc_sets
from server.insights.domain import report
from server.knowledge.app import doc_set_resolve
from server.llm import agent as models
from server.observability.event_args import text_digest
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer, unlabelled
from tests.unit.delegation_tokens import BOT, delegation_token
from tests.unit.test_assistant_answer_set_app import fleet as fleet  # the fixture
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture
from tests.unit.test_assistant_citation_fields import HIT

HERE = Path(__file__).resolve().parent
CONTRACT = HERE / "snapshots" / "assistant_contract.json"
JOURNEYS = HERE.parent / "fixtures" / "journeys"
ROUTE = "/v1/assistant/chat/completions"
ORG, NS = "acme", "acme-handbook"
RUN = "assistant-" + "1" * 32
# The status each code of the outcome table is answered with; the codes MCP alone sends
# and the 401 have no server class to read it from.
STATUS = {
    "ANSWER_ALREADY_STARTED": 409,
    "ASSISTANT_SELF_CALL": 403,
    "ASSISTANT_UNAVAILABLE": 503,
    "ASSISTANT_UPSTREAM_FAILED": 503,
    "AUTH_INSUFFICIENT": 403,
    "AUTH_INVALID": 401,
    "BACKEND_UNAVAILABLE": 503,
    "INTERNAL_ERROR": 500,
    "MODEL_CALLS_DISABLED": 403,
    "NAMESPACE_NOT_ACCESSIBLE": 403,
    "ORG_MISMATCH": 403,
    "OVERLOADED": 503,
    "RATE_LIMITED": 429,
    "SCHEMA_PENDING": 503,
    "UNKNOWN_ARGUMENT": 422,
    "VALIDATION_FAILED": 422,
}

PUBLIC_DOCS, FINANCE = "acme-public-docs", "acme-finance"
REFUNDS = {**HIT, "source_uri": "kb://refunds.md", "section": "Refunds", "title": "Refunds"}
SHIPPING = {**HIT, "source_uri": "kb://shipping.md", "section": "Shipping", "title": "Shipping"}
ANSWER = (
    "Refunds take a week [doc:kb://refunds.md § Refunds]; orders ship in two days "
    "[doc:kb://shipping.md § Shipping]."
)


def _fixture(name: str) -> Any:
    return json.loads((JOURNEYS / name).read_text(encoding="utf-8"))["answer"]


def _sse(events: list[Any]) -> bytes:
    """The snapshot's stream as the chat route sends it, its masked run id a real one."""
    lines = []
    for event in events:
        data = event if isinstance(event, str) else json.dumps(event).replace("<run_id>", RUN)
        lines.append(f"data: {data}\n\n")
    return "".join(lines).encode()


def _rows() -> list[tuple[str, str | None]]:
    """A (code, reason) for each way the outcome table is reached: each pair it names,
    each code it maps whatever the reason, each reason it maps whatever the code, and a
    code it does not name."""
    pairs: list[tuple[str, str | None]] = list(outcomes._BY_REASON)
    pairs += [(code, None) for code in outcomes._BY_CODE]
    pairs += [("VALIDATION_FAILED", reason) for reason in outcomes._ANY_CODE]
    return [*pairs, ("INTERNAL_ERROR", None)]


class _Loom:
    """The chat route and `search.query` as the SDK reaches them; each request kept."""

    def __init__(self) -> None:
        self.sent: list[httpx.Request] = []
        self.stream = _sse(json.loads(CONTRACT.read_text(encoding="utf-8"))["streams"]["ok"])
        self.refusal: tuple[int, dict[str, Any]] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        if request.url.path == "/v1/search.query":
            return httpx.Response(200, json=_fixture("search_query.json"))
        assert request.url.path == ROUTE, request.url.path
        if self.refusal is not None:
            status, detail = self.refusal
            return httpx.Response(status, json={"detail": detail})
        headers = {"content-type": "text/event-stream"}
        return httpx.Response(200, content=self.stream, headers=headers)

    def refuse(self, code: str, reason: str | None, **extra: Any) -> dict[str, Any]:
        """Answer the next request with the error body the server sends for `code`."""
        detail = {"code": code, "message": "refused", **extra}
        if reason is not None:
            detail["reason"] = reason
        status = STATUS[code]
        self.refusal = (status, app_outcomes.with_outcome(detail, status))
        return self.refusal[1]


def test_a_bot_delegates_a_question_and_maps_every_outcome_by_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every outcome is told apart by typed fields alone: no answer text is read for it."""
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(authz, "bot_ended", AsyncMock(return_value=False))
    monkeypatch.setattr(consent, "creator_account_active", AsyncMock(return_value=True))
    # whoami reads the kind of client from the bot's row: one with no flag is confidential.
    monkeypatch.setattr(bot_flags, "for_subject", AsyncMock(return_value=bot_flags.NO_FLAGS))
    token = delegation_token(org=ORG, ns_roles={NS: "viewer"})
    loom = _Loom()
    agent = Agent(org=ORG, namespace=NS, agent="helpdesk", api_key=token, base_url="http://x")
    agent.transport._client = httpx.AsyncClient(
        base_url="http://x",
        headers={"Authorization": f"Bearer {token}"},
        timeout=120.0,
        transport=httpx.MockTransport(loom),
    )

    # The bot's token reads as the person, for the bot, under the person's consent.
    app = FastAPI()
    auth_routes.attach(app)
    me = TestClient(app).get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert (me["subject"], me["act"]) == ("ada", BOT)

    async def journey() -> None:
        # 1. The bot asks under the delegation token, with a turn key and a length hint.
        answer = await agent.assistant.ask(
            "When do deploys freeze?", turn_key="t-1", answer_chars=300
        )
        (asked,) = loom.sent
        assert asked.headers["Authorization"] == f"Bearer {token}"
        assert asked.headers["X-Request-Id"]
        assert json.loads(asked.content)["loom"] == {"turn_key": "t-1", "answer_chars": 300}

        # 2. The answer, its checked citations and how it ran, as the example sent them.
        assert (
            answer.text
            == "Deploys freeze from Friday noon [doc:handbook/deploys.md § Deploys > Freeze]."
        )
        assert answer.support == "supported" and answer.run_id == RUN
        (cited,) = answer.citations
        assert (cited.kind, cited.verified, cited.link) == (
            "doc",
            True,
            "https://wiki.example.com/handbook/deploys",
        )
        assert answer.searched == ("all sources", "team-wiki")
        assert answer.coverage is not None and answer.coverage["complete"] is True
        assert answer.completion is not None
        assert (answer.completion.run_id, answer.completion.cost_usd) == (RUN, 0.0)

        # 3. Every refusal reads as its row: a typed error, its code, reason and outcome.
        read: dict[tuple[str, str, str], str] = {}
        for code, reason in _rows():
            sent = loom.refuse(code, reason)
            with pytest.raises(LoomError) as refused:
                await agent.assistant.ask("When do deploys freeze?")
            err = refused.value
            assert (err.code, err.detail.get("reason")) == (code, sent.get("reason"))
            assert err.detail["outcome"] == sent["outcome"]
            assert err.detail["next_step"] == sent["next_step"]
            typed = (type(err).__name__, err.code, str(err.detail.get("reason") or ""))
            assert read.setdefault(typed, sent["outcome"]) == sent["outcome"], typed
        assert len(set(read.values())) == len({row.outcome for row in outcomes.ROWS.values()})
        # The same turn key again: the answer it named, never a second one.
        loom.refuse("ANSWER_ALREADY_STARTED", "completed", run_id=answer.run_id)
        with pytest.raises(AnswerAlreadyStarted) as again:
            await agent.assistant.ask("When do deploys freeze?", turn_key="t-1")
        assert (again.value.reason, again.value.run_id) == ("completed", answer.run_id)
        loom.refusal = None

        # 4. The bot searches itself and reads each hit's link and dates.
        found = await agent.call("search.query", {"query": "deploy freeze"})
        (hit,) = found["knowledge"]["results"]
        assert hit["source_link"] == "https://wiki.example.com/handbook/deploys"
        assert hit["created_at"] == "2025-11-20T14:00:00+00:00"

    asyncio.run(journey())


def _recorded(op: str, name: str) -> dict[str, Any]:
    """The answer `op` recorded as `name`, held to the op's output model so it cannot drift
    from it."""
    body = json.loads((JOURNEYS / f"{name}.json").read_text())
    assert body["op"] == op
    OPERATIONS_BY_NAME[op].output_model.model_validate(body["answer"])
    return dict(body["answer"])


def _agent(token: str, transport: httpx.AsyncBaseTransport, namespace: str = PUBLIC_DOCS) -> Agent:
    agent = Agent(org=ORG, namespace=namespace, agent="journey", api_key=token)
    agent.transport._client = httpx.AsyncClient(
        base_url="http://loom.test",
        headers={"Authorization": f"Bearer {token}"},
        transport=transport,
    )
    return agent


def _share_outside_the_org() -> None:
    """The collection's admin runs the public grant's dry run, then confirms it with the
    dry run's hash, as the collection's Share dialog does."""
    sent: list[dict[str, Any]] = []

    def recorded(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/grants.create"
        body = json.loads(request.content)
        sent.append(body)
        confirmed = bool(body.get("preview_sha256"))
        name = "public_grant_confirmed" if confirmed else "public_grant_dry_run"
        return httpx.Response(200, json=_recorded("grants.create", name))

    async def share() -> tuple[dict[str, Any], dict[str, Any]]:
        admin = _agent("admin-token", httpx.MockTransport(recorded))
        grant = {"namespace": PUBLIC_DOCS, "subject": "public", "role": "viewer"}
        try:
            dry = await admin.call("grants.create", {**grant, "dry_run": True})
            sha = dry["preview"]["preview_sha256"]
            return dry, await admin.call("grants.create", {**grant, "preview_sha256": sha})
        finally:
            await admin.close()

    dry, confirmed = asyncio.run(share())
    assert [b.get("dry_run", False) for b in sent] == [True, False]
    assert sent[1]["preview_sha256"] == dry["preview"]["preview_sha256"]
    assert dry["granted"] is False and confirmed["granted"] is True
    # The grant opened what its dry run said it would.
    preview, applied = dry["preview"], confirmed["applied"]
    assert confirmed["previewed"]["items_without_removals"] == preview["items_without_removals"]
    assert {k: v for k, v in preview.items() if k != "preview_sha256"} == applied


@pytest.mark.parametrize(
    "finance_grant",
    [None, Role.VIEWER],
    ids=["the bot cannot read it", "the public cannot read it"],
)
def test_a_public_answer_bot_cites_only_the_public_collection(
    client: Any,
    world: Any,
    fleet: list[int],
    monkeypatch: pytest.MonkeyPatch,
    finance_grant: Role | None,
) -> None:
    """A bot whose token reads the public collection answers the public, over that
    collection and one more it names: every citation comes from the public collection,
    and the other namespace reads as missing, whether the bot or only the public cannot
    read it."""
    _share_outside_the_org()

    # The bot enters as its token: viewer on the public collection alone.
    token = mint_token(
        subject="sa:public-answers",
        org=ORG,
        namespaces=[PUBLIC_DOCS],
        roles=["viewer"],
        is_service_account=True,
    )
    bot = verify_token(token)
    monkeypatch.setattr(routes, "verify_bearer_header", AsyncMock(return_value=bot))
    # Its grant on the one other namespace it names.
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=finance_grant))

    # The public principal reads the collection its grant names.
    async def public_reads(_org: str, audience: reach.Audience) -> frozenset[str]:
        assert audience.kind == "public"
        return frozenset({PUBLIC_DOCS})

    monkeypatch.setattr(reach, "_namespaces", public_reads)
    searched: list[dict[str, Any]] = []

    # Each read answers as one read for the public does: echoing it.
    async def request(_self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name != "loom_knowledge_search":
            return {"results": [], "audience": "public"}
        searched.append(args)
        hits = [{**hit, "namespace": PUBLIC_DOCS} for hit in (REFUNDS, SHIPPING)]
        return {"results": hits, "audience": "public"}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    monkeypatch.setattr(models, "model_for", lambda *_: ScriptedModel([ANSWER]))
    monkeypatch.setattr(settings, "assistant_price_model", "claude-haiku-4-5")

    http, rows = client
    asked: list[dict[str, Any]] = []

    async def record(request: httpx.Request) -> None:
        asked.append(json.loads(request.content))

    async def ask() -> AssistantAnswer:
        transport = httpx.ASGITransport(app=http.app)
        agent = _agent(token, transport)
        agent.transport._client.event_hooks["request"].append(record)
        try:
            return await agent.assistant.ask(
                "How long do refunds take, and how fast do orders ship?",
                namespaces=[PUBLIC_DOCS, FINANCE],
                audience="public",
            )
        finally:
            await agent.close()

    answer = asyncio.run(ask())
    (sent,) = asked
    assert sent["loom"] == {"namespaces": [PUBLIC_DOCS, FINANCE], "audience": "public"}
    # The answer token reads the public collection alone, for the public.
    assert world.minted.namespaces == [PUBLIC_DOCS] and world.minted.aud_principal == "public"
    assert searched and all(a["namespace"] == PUBLIC_DOCS for a in searched)
    assert all("namespaces" not in a for a in searched)
    assert [(c.ref, c.verified, c.namespace) for c in answer.citations] == [
        ("kb://refunds.md", True, PUBLIC_DOCS),
        ("kb://shipping.md", True, PUBLIC_DOCS),
    ]
    assert (answer.namespaces_read, answer.namespaces_unread_count, answer.audience) == (
        (PUBLIC_DOCS,),
        1,
        "public",
    )
    assert FINANCE not in repr(answer)
    (row,) = rows
    assert (row["turn"].bot, row["turn"].audience) == ("public-answers", "public")


QUERY = OPERATIONS_BY_NAME["insights.query"].mcp_tool_name
BY_MONTH = (
    "SELECT tag, toStartOfMonth(dated_at) AS month, count() AS n FROM documents "
    "ARRAY JOIN tags AS tag WHERE tag IN ('billing', 'login') GROUP BY tag, month "
    "ORDER BY month, tag"
)
# Each ticket counts under the first symptom set that holds it. Each symptom set takes the
# tickets set's filters, so its cap is spent on tickets alone; the recording cuts only the
# tickets set, so every count is at least the one shown.
BY_SYMPTOM = (
    "SELECT multiIf(source_uri IN docs_timeout, 'timeout', source_uri IN docs_crash, 'crash', "
    "source_uri IN docs_slow, 'slow', 'other') AS symptom, toStartOfMonth(dated_at) AS month, "
    "count() AS n FROM docs_tickets GROUP BY symptom, month ORDER BY month, symptom"
)
SYMPTOMS = {
    "tickets": {"tags": ["ticket"]},
    **{name: {"query": name, "tags": ["ticket"]} for name in ("crash", "slow", "timeout")},
}
FILTERED = "SELECT count() AS n FROM docs_billing"
BILLING = {"billing": {"tags": ["billing"]}}
# Each statement the journey sends to insights.query: the document sets sent with it, and
# the answer recorded for it.
RECORDED_QUERIES: dict[str, tuple[dict[str, Any] | None, str]] = {
    BY_MONTH: (None, "insights_query_by_month"),
    BY_SYMPTOM: (SYMPTOMS, "insights_query_doc_sets"),
    FILTERED: (BILLING, "insights_query_filter_only"),
}


def _query_answer(args: dict[str, Any]) -> dict[str, Any]:
    sets, name = RECORDED_QUERIES[args["sql"]]
    assert args.get("doc_sets") == sets
    return _recorded("insights.query", name)


def _sets_coverage(reports: list[dict[str, Any]], hits: int) -> dict[str, Any]:
    """The coverage insights.query answers for sets that resolved as `reports` say, in a
    namespace with no source, holding `hits` distinct documents between them, a count the
    per-set reports do not carry."""
    sets = {
        r["name"]: doc_set_resolve.Collected(
            rows=dict.fromkeys((f"{r['name']}/{i}" for i in range(r["documents"])), b""),
            more=r["cut"] == {"reason": "cap"},
            cut_off=r["cut"] == {"reason": "deadline"},
        )
        for r in reports
    }
    resolved = doc_set_resolve.Resolved(sets=sets, sources=[], withheld={}, mirror_unread=False)
    coverage = resolved.coverage().model_dump(mode="json")
    (leg,) = coverage["legs"]
    leg["hits"] = hits
    return coverage


@pytest.mark.parametrize("sql", list(RECORDED_QUERIES), ids=lambda sql: RECORDED_QUERIES[sql][1])
def test_every_statement_the_journey_sends_is_one_insights_query_reads(sql: str) -> None:
    """The journey answers insights.query from recordings, so a statement the op refuses
    would pass there unseen. Each one passes the checks the op makes before it reads
    anything: it parses as a report, names exactly the document sets sent with it, and
    each set's own fields pass. Its recording reports the statement, the digest, the
    columns and the coverage the op answers for it."""
    sets, name = RECORDED_QUERIES[sql]
    plan = report.parse(sql)
    specs = doc_sets.checked(
        InsightsQueryInput(org=ORG, namespace=NS, sql=sql, doc_sets=sets), plan
    )
    asyncio.run(doc_set_resolve.check(ORG, NS, specs))
    recorded = _recorded("insights.query", name)
    statement = doc_sets.statement_of(sql, specs)
    assert recorded["statement"] == (statement if specs else "")
    assert recorded["sql_digest"] == text_digest(statement)
    assert [c["name"] for c in recorded["columns"]] == [f.label() for f in plan.fields]
    assert tuple(c["counts"] for c in recorded["columns"]) == plan.counted
    reports = recorded["doc_sets"]
    if not reports:
        assert recorded["coverage"] is None
        return
    # A member of one set may be another's, so the sets hold between the largest set's
    # documents and the sum of them all.
    (leg,) = recorded["coverage"]["legs"]
    counts = [r["documents"] for r in reports]
    assert max(counts) <= leg["hits"] <= sum(counts)
    assert recorded["coverage"] == _sets_coverage(reports, leg["hits"])


def test_an_aggregate_over_document_sets_is_charted_from_its_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An analyst reads the catalog, counts documents by tag and month and, over named
    document sets, by symptom and month, then asks for a chart of each: every chart plots
    its result's rows as they came, and the one over a cut set says its counts are lower
    bounds."""
    stream: list[bytes] = []

    def loom(request: httpx.Request) -> httpx.Response:
        if request.url.path == ROUTE:
            headers = {"content-type": "text/event-stream"}
            return httpx.Response(200, content=stream[-1], headers=headers)
        if request.url.path == "/v1/insights.catalog":
            return httpx.Response(200, json=_recorded("insights.catalog", "insights_catalog"))
        assert request.url.path == "/v1/insights.query", request.url.path
        return httpx.Response(200, json=_query_answer(json.loads(request.content)))

    transport = httpx.MockTransport(loom)

    async def explore() -> tuple[dict[str, Any], ...]:
        agent = _agent("analyst-token", transport, NS)
        try:
            catalog = await agent.call("insights.catalog", {})
            by_month = await agent.call("insights.query", {"sql": BY_MONTH})
            by_symptom = await agent.call(
                "insights.query", {"sql": BY_SYMPTOM, "doc_sets": SYMPTOMS}
            )
            filtered = await agent.call("insights.query", {"sql": FILTERED, "doc_sets": BILLING})
            return catalog, by_month, by_symptom, filtered
        finally:
            await agent.close()

    catalog, by_month, by_symptom, filtered = asyncio.run(explore())
    # The columns the statements name are the catalog's.
    (table,) = catalog["tables"]
    assert table["name"] == "documents"
    assert {"tags", "dated_at"} <= {c["name"] for c in table["columns"]}
    kept_rows, kept_digest = by_month["rows"], by_month["sql_digest"]
    cut = [s["name"] for s in by_symptom["doc_sets"] if s["truncated"]]
    assert cut == ["tickets"] and by_symptom["coverage"]["complete"] is False
    (set_read,) = filtered["doc_sets"]
    assert filtered["rows"] == [[set_read["documents"]]]

    # The answer queries again and declares a bar chart over each result.
    monkeypatch.setattr(settings, "ch_analysis_enabled", True)
    text = f"Counts by tag and by symptom.\n\n```sql\n{BY_MONTH}\n```\n\n```sql\n{BY_SYMPTOM}\n```"
    month_chart = {"receipt": kept_digest, "mark": "bar", "x": "month", "y": "n"}
    symptom_chart = {"receipt": by_symptom["sql_digest"], "mark": "bar", "x": "month", "y": "n"}
    played = ScriptedModel(
        [
            Turn(
                calls=[
                    (QUERY, {"sql": BY_MONTH}),
                    (QUERY, {"sql": BY_SYMPTOM, "doc_sets": SYMPTOMS}),
                ]
            ),
            Turn(
                calls=[
                    (CHART_TOOL, {**month_chart, "color": "tag", "title": "Documents by tag"}),
                    (CHART_TOOL, {**symptom_chart, "color": "symptom", "title": "Symptoms"}),
                ]
            ),
            text,
        ]
    )

    def tools_answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return _query_answer(args) if name == QUERY else {"results": []}

    _, events = run_answer(
        monkeypatch,
        "How many documents per tag, and per symptom, each month?",
        agent_model=played,
        tools_answer=tools_answer,
    )
    stream.append(_sse(events))

    async def ask() -> AssistantAnswer:
        agent = _agent("analyst-token", transport, NS)
        try:
            return await agent.assistant.ask("Chart them.")
        finally:
            await agent.close()

    answer = asyncio.run(ask())
    assert answer.charts_dropped == ()
    month, symptoms = answer.charts
    # The by-month chart plots the rows the analyst read, one point per row, in order.
    assert (month.receipt, month.points, month.lower_bound) == (kept_digest, len(kept_rows), False)
    assert month.title == "Documents by tag"
    plotted = [[v["color"], v["x"], v["y"]] for v in month.spec["data"]["values"]]
    assert plotted == kept_rows
    # The chart over the cut set says its counts are at least those shown.
    assert symptoms.receipt == by_symptom["sql_digest"] and symptoms.lower_bound is True
    assert symptoms.title == "Symptoms (lower bound)" == symptoms.spec["title"]
