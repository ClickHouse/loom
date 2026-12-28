"""The deployment a journey test talks to: each request the `loom` command, or a source
worker, sends to `/v1/<op>` is answered from the answers the test queued for that op, in
order, and recorded with the host it went to and the caller its token names.

    journey = journey_answers(monkeypatch, tmp_path, capsys)
    journey.queue(served("knowledge.source.list", listing))
    printed = journey.loom("call", "knowledge.source.list", "namespace=eng")
    journey.done()

`served(op, body)` validates `body` when the test builds it, with the model `op` answers
with: a registered op's output model (`OPERATIONS_BY_NAME`), or for a route outside the
registry (`/v1/admin/...`, `/v1/whoami`) its model in `ROUTE_MODELS`. So a change to the
shape of an op's answer, or of the answer of a route whose model has fields, fails every
journey that reads it. `admin/bots.disable` and `admin/revoke_subject` declare their
answer as any mapping, so their answers are checked only as one, and the evidence pack's
stream, whose route declares no model, is answered as built. `refused(op, error)` answers
with a server error as the server renders it.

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
from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest
from loom.cli_compliance import window_of
from loom.retry import RetryPolicy
from pydantic import TypeAdapter

from server.auth.route_models import WhoamiAnswer
from server.core.errors import LoomServerError, classified, error_help_link
from server.insights.app.admin_models import SettingSetOutput, SettingsListOutput
from server.insights.domain.compliance import MANIFEST_SENTENCES
from server.operations.registry import OPERATIONS_BY_NAME

ORG = "acme"
SERVER = "https://loom.example"
# Who the commands run as until `as_caller` names another.
CALLER = "ana@example.com"
# The answer model of each route outside the registry a journey answers, by its path after
# `/v1/`: its pinned contract's (`ROUTE_CONTRACTS`), else the one the route declares, which
# `test_journey_answers.py` holds each entry to. The routes are not read from the app here:
# importing it installs the server's log handler on standard output.
ROUTE_MODELS: Mapping[str, Any] = {
    "whoami": WhoamiAnswer,
    "admin/settings.list": SettingsListOutput,
    "admin/settings.set": SettingSetOutput,
    "admin/bots.disable": dict[str, Any],
    "admin/revoke_subject": dict[str, Any],
}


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
    # The subject of the bearer token it carried, as `token` builds one; '' for another.
    caller: str


class Printed(NamedTuple):
    """What one `loom` command did: its exit code and what it printed."""

    code: int
    out: str
    err: str


def served(op: str, body: Any) -> Answer:
    """`op`'s answer `body`, valid for the model `op` answers with."""
    spec = OPERATIONS_BY_NAME.get(op)
    model = spec.output_model if spec is not None else ROUTE_MODELS[op]
    TypeAdapter(model).validate_python(body)
    return Answer(op, 200, body)


def refused(op: str, error: LoomServerError) -> Answer:
    """`op` refused with `error` as the server's handler answers a call no mirror marked:
    its status, its body, and its headers with the help link of its code."""
    detail = classified(error.to_detail(), error.status_code)
    headers = {**(error.headers() or {}), "Link": error_help_link(detail["code"])}
    return Answer(op, error.status_code, {"detail": detail}, headers)


def whoami(subject: str) -> Answer:
    """`/v1/whoami` for a token the server verified as `subject`."""
    return served("whoami", {"authenticated": True, "subject": subject})


def evidence_pack(section: str, pack: bytes, days: tuple[str, str]) -> tuple[Answer, Answer]:
    """What `loom compliance export --from <days[0]> --to <days[1]> --sections <section>`
    reads as the org admin: the plan of `section` over the days the command asks for, and
    `pack` as the zip the plan's stream answers."""
    since, until = (at.strftime("%Y-%m-%dT%H:%M:%SZ") for at in window_of(*days))
    body = {"org": ORG, "since": since, "until": until, "sections": [section]}
    plan = {
        "org": ORG,
        "since": since,
        "until": until,
        "role": "org_admin",
        "scope": "caller_reach",
        "scope_statement": MANIFEST_SENTENCES["org_admin"],
        "sections": [{"section": section, "bytes": len(pack)}],
        "estimated_bytes": len(pack),
        "max_bytes": 2 * 1024**3,
        "key_id": "ak-1",
        "stream": {"path": "/v1/compliance/pack", "body": body},
    }
    zipped = {"content-type": "application/zip"}
    return served("compliance.export", plan), Answer("compliance/pack", 200, pack, zipped)


def token(subject: str) -> str:
    """An unsigned bearer token naming `subject` in the org: the client reads its claims,
    and the answers stand for what the server verified."""

    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'sub': subject, 'org': ORG})}.sig"


def _caller(request: httpx.Request) -> str:
    """The subject of the request's bearer token as `token` builds one; '' for another."""
    parts = request.headers.get("authorization", "").removeprefix("Bearer ").split(".")
    if len(parts) != 3:
        return ""
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return ""
    return str(claims.get("sub", "")) if isinstance(claims, dict) else ""


class Journey:
    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys
        self._queued: defaultdict[str, deque[Answer]] = defaultdict(deque)
        self.sent: list[Sent] = []
        self.unanswered: list[str] = []
        self.transport = httpx.MockTransport(self.respond)

    def queue(self, *answers: Answer) -> None:
        for answer in answers:
            self._queued[answer.op].append(answer)

    def respond(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = request.content
        self.sent.append(Sent(request.url.host, op, body, _caller(request)))
        queued = self._queued.get(op)
        if not queued:
            self.unanswered.append(op)
            return httpx.Response(501, json={"detail": {"code": "UNANSWERED", "message": op}})
        return queued.popleft().response()

    def bodies(self, op: str, host: str = "") -> list[Any]:
        """What each request of `op` sent, in order; to `host` alone when given."""
        return [s.body for s in self.sent if s.op == op and host in ("", s.host)]

    def callers(self, op: str) -> list[str]:
        """The caller each request of `op` was sent as, in order."""
        return [s.caller for s in self.sent if s.op == op]

    def loom(self, *argv: str, exits: int = 0) -> Printed:
        """`loom <argv>` as the console command runs it, which must exit with `exits`."""
        from server.cli import main

        code = main(list(argv))
        printed = Printed(code, *self._capsys.readouterr())
        assert code == exits, printed.err
        return printed

    def done(self) -> None:
        """Every request was answered from the queue, and every queued answer asked for."""
        assert self.unanswered == []
        assert {op: len(q) for op, q in self._queued.items() if q} == {}


def journey_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Journey:
    """A `Journey` with nothing queued, answering every request this process sends to an
    `httpx` client or through the server package's commands; the session files and the
    working directory are under `tmp_path`, and the caller is `CALLER` until `as_caller`."""
    journey = Journey(capsys)
    for name in ("LOOM_PROFILE", "LOOM_CLIENT_ID", "LOOM_API_KEY_FILE", "LOOM_SESSION_PROTECTION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", SERVER)
    as_caller(monkeypatch, CALLER)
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


def as_caller(monkeypatch: pytest.MonkeyPatch, subject: str) -> None:
    """The commands after this one run as `subject`."""
    monkeypatch.setenv("LOOM_API_KEY", token(subject))
