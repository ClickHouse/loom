"""A fake Loom chat route with the server's turn-key rules, served on a free port.

A turn key whose answer completed is answered 409 `completed`, one an open stream holds
409 `running`, each as the contract's `duplicate` refusal with that reason; any other key
is held while the contract's `ok` stream replays. The stream waits after its text until
the key's gate or the global gate opens. A disconnect, or a stream that stops before its
end, releases the key, and the stream's end marks it completed. A bot signs in at the
fake's token endpoint, which issues a token to any client assertion and records it.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import urllib.parse
from collections import Counter
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

STREAMS = Path(__file__).parent / "fixtures" / "streams"
_POLL_S = 0.05
_DUPLICATE: dict[str, Any] = json.loads((STREAMS / "duplicate.jsonl").read_text(encoding="utf-8"))
_MESSAGES = {
    "running": "an answer with this turn key is running",
    "completed": "an answer with this turn key completed",
}


def refusal(reason: str, run_id: str) -> tuple[int, dict[str, Any]]:
    """The contract's `duplicate` refusal with this reason and run id, as the status and
    detail `FakeLoom.errors` holds."""
    changed = {"message": _MESSAGES[reason], "reason": reason, "run_id": run_id}
    return _DUPLICATE["status"], {**_DUPLICATE["detail"], **changed}


def _replaced(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [_replaced(v, old, new) for v in value]
    if isinstance(value, dict):
        return {k: _replaced(v, old, new) for k, v in value.items()}
    return value


class FakeLoom:
    def __init__(self, stream: str = "ok") -> None:
        lines = (STREAMS / f"{stream}.jsonl").read_text(encoding="utf-8").splitlines()
        self.events: list[Any] = [json.loads(line) for line in lines if line]
        self.answers: dict[str, str] = {}  # question -> the answer text to send instead
        self.errors: dict[str, tuple[int, dict[str, Any]]] = {}  # question -> status, detail
        self.cut: set[str] = set()  # questions whose stream stops before `[DONE]`
        self.requests: list[str] = []  # the turn key of each request, in order
        self.bearers: list[str] = []  # the Authorization header of each request, in order
        self.token_forms: list[dict[str, str]] = []  # each token request's form
        self.questions: list[str] = []
        self.headers: list[dict[str, str]] = []  # the request id and person of each request
        # question -> an error event sent once the stream started
        self.stream_errors: dict[str, dict[str, Any]] = {}
        # "loom:first" and "loom:[DONE]" as each stream sends them; a test may add its
        # own calls to the same list to order them against the stream.
        self.trace: list[str] = []
        self.completions: Counter[str] = Counter()
        self.disconnects: Counter[str] = Counter()
        self.refused: Counter[str] = Counter()  # 409s by reason
        self.gate = threading.Event()  # the global gate
        self.gate.set()
        self._gates: dict[str, threading.Event] = {}
        self._open: dict[str, str] = {}  # key -> run id of the stream holding it
        self._completed: dict[str, str] = {}
        self._runs = 0
        self._lock = threading.Lock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.url = ""

    def key_gate(self, key: str) -> threading.Event:
        with self._lock:
            return self._gates.setdefault(key, threading.Event())

    def complete(self, key: str, run_id: str = "run-earlier") -> None:
        """An answer for `key` completed before this test asks."""
        with self._lock:
            self._completed[key] = run_id

    def open_keys(self) -> set[str]:
        with self._lock:
            return set(self._open)

    def _claim(self, key: str) -> tuple[str, str]:
        """('', run_id) for a key this request now holds, else (reason, run_id)."""
        with self._lock:
            if key in self._completed:
                return "completed", self._completed[key]
            if key in self._open:
                return "running", self._open[key]
            self._runs += 1
            run_id = f"run-{self._runs}"
            self._open[key] = run_id
            return "", run_id

    def _end(self, key: str, *, completed: bool) -> None:
        with self._lock:
            run_id = self._open.pop(key, "")
            if completed:
                self._completed[key] = run_id
                self.completions[key] += 1
            else:
                self.disconnects[key] += 1

    async def _chat(self, request: Request) -> Response:
        body = await request.json()
        key = str((body.get("loom") or {}).get("turn_key") or "")
        question = str(body["messages"][-1]["content"])
        request_id = request.headers.get("X-Request-Id", "")
        sent = {
            name: request.headers.get(name, "") for name in ("X-Request-Id", "X-Loom-On-Behalf-Of")
        }
        with self._lock:
            self.requests.append(key)
            self.bearers.append(request.headers.get("Authorization", ""))
            self.questions.append(question)
            self.headers.append(sent)
        if question in self.errors:
            status, detail = self.errors[question]
            return JSONResponse({"detail": detail}, status, {"X-Request-Id": request_id})
        reason, run_id = self._claim(key)
        if reason:
            with self._lock:
                self.refused[reason] += 1
            status, detail = refusal(reason, run_id)
            return JSONResponse({"detail": detail}, status, {"X-Request-Id": request_id})
        events = _replaced(self.events, "<run_id>", run_id)
        if question in self.stream_errors:
            events = [events[0], {"error": self.stream_errors[question]}]
        answer = self.answers.get(question)
        return StreamingResponse(
            self._stream(request, key, events, answer, request_id, cut=question in self.cut),
            media_type="text/event-stream",
            headers={"X-Request-Id": request_id},
        )

    async def _stream(
        self,
        request: Request,
        key: str,
        events: list[Any],
        answer: str | None,
        request_id: str,
        *,
        cut: bool,
    ) -> Any:
        completed = False
        gate = self.key_gate(key)
        try:
            self.trace.append("loom:first")
            for event in events:
                if event == "[DONE]":
                    if cut:
                        return
                    self.trace.append("loom:[DONE]")
                    yield "data: [DONE]\n\n"
                    continue
                if event.get("object") == "loom.text_done":
                    while not (self.gate.is_set() or gate.is_set()):
                        if await request.is_disconnected():
                            return
                        await asyncio.sleep(_POLL_S)
                if event.get("object") == "loom.done":
                    event["completion"]["request_id"] = request_id
                if answer is not None:
                    for choice in event.get("choices") or []:
                        if (choice.get("delta") or {}).get("content"):
                            choice["delta"]["content"] = answer
                yield f"data: {json.dumps(event)}\n\n"
            # A stream cut before its end left the answer unfinished.
            completed = "[DONE]" in events
        finally:
            self._end(key, completed=completed)

    async def _metadata(self, request: Request) -> Response:
        return JSONResponse({"issuer": self.url, "token_endpoint": f"{self.url}/oauth/token"})

    async def _token(self, request: Request) -> Response:
        form = dict(urllib.parse.parse_qsl((await request.body()).decode()))
        with self._lock:
            self.token_forms.append(form)
            issued = f"bot-token-{len(self.token_forms)}"
        return JSONResponse({"access_token": issued, "token_type": "Bearer", "expires_in": 3600})

    def start(self) -> FakeLoom:
        app = Starlette(
            routes=[
                Route("/v1/assistant/chat/completions", self._chat, methods=["POST"]),
                Route("/.well-known/oauth-authorization-server", self._metadata),
                Route("/oauth/token", self._token, methods=["POST"]),
            ]
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        config = uvicorn.Config(app, log_level="warning", lifespan="off")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("the fake Loom did not start")
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        if self._server is not None and self._thread is not None:
            self._server.should_exit = True
            self._thread.join(10)
