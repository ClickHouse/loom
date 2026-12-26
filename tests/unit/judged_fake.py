"""Test doubles for the parity replay's judged phase: what the parity fake server answers for
it, and a judge model that answers from a script.

`serve_judged` sets a `ParityServer`'s override: `/v1/health` answers a server with a real
embedder, and a `knowledge.get` of a document the token holds in the namespace (the answers
file's found addresses, and the addresses only its searches name) answers found, with the
document's text; `EDITED`, edited since its query's time, answers as a read at a past time
does, with no content and the passages of that time. `Judge` answers on the chat
completions wire and keeps every request it was sent; `install` routes the judged phase's
judge client to it and sends a failed call again with no wait.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from bench import baseline_judged
from tests.unit.parity_fake import COVERAGE, ParityServer

# Taken before a ParityServer installs itself over httpx.AsyncClient.
REAL_CLIENT = httpx.AsyncClient
JUDGE_URL = "https://judge.example.test/v1"
HEALTH = {
    "status": "ok",
    "embedding_model": "acme-embed-small",
    "embedding_dim_probed": 384,
    "build_commit": "0123abc",
}
# A sentence every document's text holds, which no report may.
BODY = "The acme handbook keeps this page current."
# A document edited since its query's time: its read answers the passages of then.
EDITED = "doc:s1-b"

Grader = Callable[[str], int | str | None]
Chooser = Callable[[str, str], str | None]


def text_of(address: str) -> str:
    return f"{address}. {BODY}"


def address_in(text: str) -> str:
    return text.split(". ", 1)[0]


def held(answers: dict[str, Any]) -> set[tuple[str, str, str]]:
    """(token, namespace, address) of every document the answers file says a token reads."""
    out: set[tuple[str, str, str]] = set()
    scripted: set[tuple[str, str, str]] = set()
    for token, by_namespace in answers["get"].items():
        for namespace, reads in by_namespace.items():
            out |= {(token, namespace, a) for a in reads.get("found", ())}
            scripted |= {(token, namespace, a) for a in (*reads["found"], *reads["missing"])}
    for token, by_namespace in answers["search"].items():
        for namespace, by_query in by_namespace.items():
            for answer in by_query.values():
                hits = {(token, namespace, r["source_uri"]) for r in answer["results"]}
                out |= hits - scripted
    return out


def serve_judged(srv: ParityServer, health: dict[str, Any] = HEALTH) -> None:
    holds = held(srv.answers)

    def override(path: str, body: dict[str, Any], token: str) -> httpx.Response | None:
        if path == "/v1/health":
            return httpx.Response(200, json=health)
        if path == "/v1/knowledge.get" and (token, body["namespace"], body["source_uri"]) in holds:
            uri = body["source_uri"]
            answer = {
                "found": True,
                "source_uri": uri,
                "content": text_of(uri),
                "history_coverage": COVERAGE,
            }
            if uri == EDITED:
                first, second = text_of(uri).split(" keeps ")
                passages = [
                    {"chunk_idx": 0, "content": first, "doc_version": 1},
                    {"chunk_idx": 1, "content": f"keeps {second}", "doc_version": 1},
                ]
                answer |= {"content": None, "as_recorded": "identified", "passages": passages}
            return httpx.Response(200, json=answer)
        return None

    srv.override = override


def by_suffix(address: str) -> int:
    """2 for a document ranked first upstream, 1 for the second, 0 otherwise."""
    return {"a": 2, "b": 1}.get(address.rsplit("-", 1)[-1], 0)


class Judge:
    """`grade(address)` gives the reply to a relevance request: a grade, a reply text, or
    None for a failed call; `better(first, second)` the reply to a comparison of two lists.
    `requests` holds (system prompt, user prompt) of every request."""

    def __init__(self, grade: Grader = by_suffix, better: Chooser | None = None) -> None:
        self.grade = grade
        self.better = better or (lambda first, second: "tie")
        self.requests: list[tuple[str, str]] = []

    def relevance(self) -> list[str]:
        """The address each relevance request judged, in arrival order."""
        return [
            address_in(user.split("Document:\n", 1)[1])
            for system, user in self.requests
            if system == baseline_judged.RELEVANCE_SYSTEM
        ]

    def comparisons(self) -> list[tuple[str, str]]:
        """(first list, second list) of each comparison request, in arrival order."""
        out = []
        for system, user in self.requests:
            if system == baseline_judged.PAIRWISE_SYSTEM:
                first, second = user.split("\n\nList 1:\n", 1)[1].split("\n\nList 2:\n", 1)
                out.append((first, second))
        return out

    async def handler(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(JUDGE_URL)
        assert "authorization" not in request.headers or "viewer" not in str(
            request.headers["authorization"]
        )
        messages = json.loads(request.content)["messages"]
        system, user = messages[0]["content"], messages[-1]["content"]
        self.requests.append((system, user))
        if system == baseline_judged.RELEVANCE_SYSTEM:
            got = self.grade(address_in(user.split("Document:\n", 1)[1]))
            reply = json.dumps({"grade": got}) if isinstance(got, int) else got
        else:
            first, second = user.split("\n\nList 1:\n", 1)[1].split("\n\nList 2:\n", 1)
            choice = self.better(first, second)
            reply = None if choice is None else json.dumps({"better": choice})
        if reply is None:
            return httpx.Response(500, json={"error": {"message": "judge unavailable"}})
        usage = {"prompt_tokens": 10, "completion_tokens": 3}
        return httpx.Response(
            200, json={"choices": [{"message": {"content": reply}}], "usage": usage}
        )

    def client(self) -> httpx.AsyncClient:
        return REAL_CLIENT(transport=httpx.MockTransport(self.handler))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Judge:
        monkeypatch.setenv("OPENAI_BASE_URL", JUDGE_URL)
        monkeypatch.setenv("OPENAI_API_KEY", "judge-key")
        monkeypatch.setattr(baseline_judged, "judge_client", self.client)
        monkeypatch.setattr(baseline_judged, "JUDGE_BACKOFF_S", 0.0)  # a failed call's resends
        return self
