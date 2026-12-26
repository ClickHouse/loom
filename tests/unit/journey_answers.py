"""The deployment a journey test talks to: each request the `loom` command, or a source
worker, sends to `/v1/<op>` is answered from the answers the test queued for that op, in
order, and recorded with the host it went to.

    journey = journey_answers(monkeypatch, tmp_path, {"ops.capabilities": [served(...)]})
    journey.queue(served("knowledge.source.list", listing))
    assert journey.loom("call", "knowledge.source.list", "namespace=eng") == 0
    journey.done()

`served(op, body)` validates `body` with the op's output model (`OPERATIONS_BY_NAME`) when
the test builds it, so a shape change in the op fails every journey that reads it; a route
outside the registry (`/v1/admin/...`, `/v1/whoami`, `/v1/compliance/pack`) is answered as
built. `refused(op, error)` answers with a server error as the server renders it.

The SDK's commands reach the answers through `httpx` (both clients), the server package's
commands through their one sender, and a worker's `HttpLoom` through `journey.transport`.
Each call is sent once, with no retry, so one queued answer is one request. A request no
answer was queued for is recorded and answered 501, and `done()` fails on it and on an
answer left unasked.
"""

from __future__ import annotations

import base64
import json
import urllib.request
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom.retry import RetryPolicy

from server.core.errors import LoomServerError, classified
from server.operations.registry import OPERATIONS_BY_NAME

SERVER = "https://loom.example"


@dataclass(frozen=True)
class Answer:
    """One answer to a request of `op`: an op name, or a route's path after `/v1/`."""

    op: str
    status: int
    body: Any
    headers: Mapping[str, str] = field(default_factory=dict)

    def response(self) -> httpx.Response:
        if isinstance(self.body, bytes):
            return httpx.Response(self.status, content=self.body, headers=dict(self.headers))
        return httpx.Response(self.status, json=self.body, headers=dict(self.headers))


@dataclass(frozen=True)
class Sent:
    """One request as the deployment received it."""

    host: str
    op: str
    body: Any


def served(op: str, body: Any) -> Answer:
    """`op`'s answer `body`, valid for the op's output model when the op is registered."""
    if (spec := OPERATIONS_BY_NAME.get(op)) is not None:
        spec.output_model.model_validate(body)
    return Answer(op, 200, body)


def refused(op: str, error: LoomServerError) -> Answer:
    """`op` refused with `error`, its body and headers as the server's handler sends them."""
    detail = classified(error.to_detail(), error.status_code)
    return Answer(op, error.status_code, {"detail": detail}, error.headers() or {})


def token(subject: str, org: str = "acme", **claims: Any) -> str:
    """An unsigned bearer token naming `subject` in `org`: the client reads its claims, and
    the answers stand for what the server verified."""

    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'sub': subject, 'org': org, **claims})}.sig"


class Journey:
    def __init__(self, answers: Mapping[str, list[Answer]]) -> None:
        self._queued: dict[str, deque[Answer]] = {op: deque(a) for op, a in answers.items()}
        self.sent: list[Sent] = []
        self.unanswered: list[str] = []
        self.transport = httpx.MockTransport(self.respond)

    def queue(self, *answers: Answer) -> None:
        for answer in answers:
            self._queued.setdefault(answer.op, deque()).append(answer)

    def respond(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = request.content
        self.sent.append(Sent(request.url.host, op, body))
        queued = self._queued.get(op)
        if not queued:
            self.unanswered.append(op)
            return httpx.Response(501, json={"detail": {"code": "UNANSWERED", "message": op}})
        return queued.popleft().response()

    def bodies(self, op: str, host: str = "") -> list[Any]:
        """What each request of `op` sent, in order; to `host` alone when given."""
        return [s.body for s in self.sent if s.op == op and host in ("", s.host)]

    def loom(self, *argv: str) -> int:
        """`loom <argv>`, as the console command runs it."""
        from server.cli.app import main

        return main(list(argv))

    def done(self) -> None:
        """Every request was answered from the queue, and every queued answer asked for."""
        assert self.unanswered == []
        assert {op: len(q) for op, q in self._queued.items() if q} == {}


def journey_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answers: Mapping[str, list[Answer]]
) -> Journey:
    """A `Journey` over `answers`, answering every request this process sends to an `httpx`
    client or through the server package's commands; the session files and the working
    directory are under `tmp_path`, and the caller is `ana@example.com` until `as_caller`."""
    journey = Journey(answers)
    for name in ("LOOM_PROFILE", "LOOM_CLIENT_ID", "LOOM_API_KEY_FILE", "LOOM_SESSION_PROTECTION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", SERVER)
    as_caller(monkeypatch, "ana@example.com")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr("loom.transport.DEFAULT_RETRY_POLICY", RetryPolicy(max_attempts=1))
    monkeypatch.chdir(tmp_path)
    real_async, real_sync = httpx.AsyncClient, httpx.Client

    def async_client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw.pop("http2", None)
        return real_async(*args, **{**kw, "transport": journey.transport})

    def sync_client(*args: Any, **kw: Any) -> httpx.Client:
        kw.pop("http2", None)
        return real_sync(*args, **{**kw, "transport": journey.transport})

    def sent_once(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, Any]]:
        request = httpx.Request(
            req.get_method(), req.full_url, headers=dict(req.header_items()), content=req.data
        )
        answer = journey.respond(request)
        return answer.status_code, answer.json()

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    monkeypatch.setattr(httpx, "Client", sync_client)
    monkeypatch.setattr("server.cli._client._send_once", sent_once)
    return journey


def as_caller(monkeypatch: pytest.MonkeyPatch, subject: str, org: str = "acme") -> None:
    """The commands after this one run as `subject`."""
    monkeypatch.setenv("LOOM_API_KEY", token(subject, org))
