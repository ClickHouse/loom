"""Journeys through the assistant that span several parts of Loom, each run in order in one
test, through the Python SDK, against the answers each step's op serves.

The assistant's own answers are the contract snapshot's streams
(`snapshots/assistant_contract.json`, which `run_answer` plays through the runtime); every
other op's answer is a fixture under `tests/fixtures/journeys/`, which
`test_assistant_journey_fixtures.py` validates against that op's output model.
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
from loom.agent import Agent
from loom.errors import AnswerAlreadyStarted, LoomError
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.assistant.app import outcomes as app_outcomes
from server.assistant.domain import outcomes
from server.auth import authz, consent
from server.auth import routes as auth_routes
from server.settings import settings
from tests.unit.delegation_tokens import BOT, delegation_token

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
