"""A Loom server for the parity replay's tests: answers `/v1/whoami`, `knowledge.get`,
`knowledge.search`, `search.query`, `ops.capabilities` and the checks' reads from an
answers file and records every request it was sent.

The answers file holds `whoami` by bearer token; `get` by token and namespace, as the
addresses found and those missing; `search` by token, namespace and query, each a search
answer without its coverage block, which the server adds; `capabilities`, the
`ops.capabilities` answer; and `checks` by token and op, each a list of `{match, answer}`
whose first entry with every `match` field in the request answers it, its coverage block
added when the request sent `known_as_of`. With `known_as_of`, a check's read answers as
the server's does for what it answers only for the present: `knowledge.get` without its
links and facets, naming `links` and `explain` in `ignored_args`, and `knowledge.search` 422
`PAST_TIME_UNSUPPORTED` for linked items, an order by date or a cursor. `search.query`
serves a `search` answer as its knowledge section, with `ignored_args` and the coverage
block around it. Any other request answers 500, so a test that sends one fails loudly.

The SDK wheel smoke (`scripts/gates/sdk_wheel_smoke.py`) serves the replay from this file in
a virtualenv holding only the wheel and its dependencies, so it imports nothing else when it
runs.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "parity"
# The variables a test sets and the tokens they hold, as the answers file names them.
TOKENS = {
    "BOT_TOKEN": "bot-viewer-token",
    "PERSON_TOKEN": "person-viewer-token",
    "REF_TOKEN": "reference-viewer-token",
    "DEFAULT_TOKEN": "default-viewer-token",
}
# The coverage block a time-asked answer carries.
COVERAGE = {"complete": True, "clock": "record"}
# The keys of a scripted search answer that `search.query` carries around its sections.
ENVELOPE = ("ignored_args", "coverage")
# The answer field that holds an op's coverage block for another time.
COVERAGE_FIELD = {"knowledge.get": "history_coverage"}
# What `knowledge.get` leaves out of an answer for another time: links are read as they
# stand now, and so are facets.
NOW_ONLY_FIELDS = ("graph", "facets", "facet_explain")

# (path, body, token) -> a response that replaces the scripted answer, or None.
Override = Callable[[str, dict[str, Any], str], httpx.Response | None]


class ParityServer:
    """The fake server. `requests` holds (path, body, headers) of every request in arrival
    order; `peak` the most requests it held at once."""

    def __init__(self, answers: Path | dict[str, Any] = FIXTURES / "answers.json") -> None:
        self.answers = answers if isinstance(answers, dict) else json.loads(answers.read_text())
        self.requests: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self.override: Override | None = None
        self.in_flight = 0
        self.peak = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> ParityServer:
        """Point the SDK transport's HTTP client at this server."""
        real_client = httpx.AsyncClient

        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(self.handler)
            kwargs.pop("http2", None)
            return real_client(*args, **kwargs)

        monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
        return self

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.requests]

    def sent(self, path: str) -> list[dict[str, Any]]:
        return [body for p, body, _ in self.requests if p == path]

    def tokens_checked(self) -> list[str]:
        return [token_of(h) for p, _, h in self.requests if p == "/v1/whoami"]

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.requests.append((path, body, dict(request.headers)))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0)  # the other workers send theirs meanwhile
            token = token_of(request.headers)
            replaced = self.override(path, body, token) if self.override else None
            return replaced or self.answer(path, body, token)
        finally:
            self.in_flight -= 1

    def answer(self, path: str, body: dict[str, Any], token: str) -> httpx.Response:
        if path == "/v1/whoami" and token in self.answers["whoami"]:
            return httpx.Response(200, json=self.answers["whoami"][token])
        if path == "/v1/ops.capabilities" and "capabilities" in self.answers:
            return httpx.Response(200, json=self.answers["capabilities"])
        op = path.removeprefix("/v1/")
        for entry in self.answers.get("checks", {}).get(token, {}).get(op, ()):
            if entry["match"].items() <= body.items():
                if "known_as_of" in body:
                    return past_time(op, body, entry["answer"])
                return httpx.Response(200, json=entry["answer"])
        if path == "/v1/knowledge.get":
            held = self.answers["get"].get(token, {}).get(body["namespace"], {})
            uri = body["source_uri"]
            if uri in held.get("found", ()) or uri in held.get("missing", ()):
                found = uri in held["found"]
                answer = {"found": found, "source_uri": uri, "history_coverage": COVERAGE}
                return httpx.Response(200, json=answer)
        if path in ("/v1/knowledge.search", "/v1/search.query"):
            by_query = self.answers["search"].get(token, {}).get(body["namespace"], {})
            if body["query"] in by_query:
                answer = {"reranked_by": "", "coverage": COVERAGE, **by_query[body["query"]]}
                if path == "/v1/search.query":
                    envelope = {k: answer.pop(k) for k in ENVELOPE if k in answer}
                    answer = {**envelope, "knowledge": answer}
                return httpx.Response(200, json=answer)
        return httpx.Response(500, json={"detail": {"code": "UNSCRIPTED", "message": path}})


def past_time(op: str, body: dict[str, Any], scripted: dict[str, Any]) -> httpx.Response:
    """A check's scripted answer for another time, with its coverage block, as the server
    answers it: what the read serves only for the present is left out or refused."""
    expand = body.get("expand") or {}
    if op == "knowledge.search" and (
        expand.get("links") is not None or body.get("order") == "recent" or body.get("cursor")
    ):
        detail = {"code": "PAST_TIME_UNSUPPORTED", "message": "with known_as_of"}
        return httpx.Response(422, json={"detail": detail})
    answer = {COVERAGE_FIELD.get(op, "coverage"): COVERAGE, **scripted}
    if op == "knowledge.get":
        answer = {k: v for k, v in answer.items() if k not in NOW_ONLY_FIELDS}
        if ignored := [k for k in ("links", "explain") if body.get(k) is not None]:
            answer["ignored_args"] = ignored
    return httpx.Response(200, json=answer)


def token_of(headers: httpx.Headers | dict[str, str]) -> str:
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    return auth.removeprefix("Bearer ")
