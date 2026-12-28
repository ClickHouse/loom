"""An OpenAI-compatible embeddings endpoint of a test's own, on a loopback port: it gathers
the inputs of the calls that arrive within `window_s` into one pass, as the regional content
embedder batches its callers, answers each call with its own inputs' vectors, and keeps
nothing between passes. An input's vector is derived from its text alone (`vector`). Each
answer names `model`, the model it serves, whatever the call named, as
text-embeddings-inference's does. `status` other than 200 answers every call with it and
`Retry-After: 1`, and runs no pass."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import socket
from collections.abc import AsyncIterator
from typing import Any

import uvicorn

DIMS = 1024
KEY = "content-embedder-test-key"
MODEL = "test/embed-1024@rev"


def vector(text: str) -> list[float]:
    """A unit vector of `DIMS` dims that depends on `text` alone."""
    seed = hashlib.sha256(text.encode()).digest()
    raw = [((seed[i % 32] + 7 * i) % 251) - 125.0 for i in range(DIMS)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


class BatchingEmbedder:
    def __init__(self, *, window_s: float = 0.2) -> None:
        self.window_s = window_s
        self.status = 200
        self.model = MODEL
        # The inputs of each pass, in arrival order; and every call's bearer key.
        self.passes: list[list[str]] = []
        self.keys: list[str] = []
        self._waiting: list[tuple[list[str], asyncio.Future[list[list[float]]]]] = []
        self._pass: asyncio.Task[None] | None = None
        self.url = ""

    async def _run_pass(self) -> None:
        await asyncio.sleep(self.window_s)
        calls, self._waiting, self._pass = self._waiting, [], None
        self.passes.append([t for texts, _ in calls for t in texts])
        for texts, answer in calls:
            answer.set_result([vector(t) for t in texts])

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = dict(scope["headers"])
        self.keys.append(headers.get(b"authorization", b"").decode())
        if self.status != 200:
            error = {"error": {"message": "unavailable"}}
            await _reply(send, self.status, error, ((b"retry-after", b"1"),))
            return
        texts = json.loads(body)["input"]
        answer: asyncio.Future[list[list[float]]] = asyncio.get_running_loop().create_future()
        self._waiting.append((texts, answer))
        if self._pass is None:
            self._pass = asyncio.create_task(self._run_pass())
        vectors = await answer
        data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
        usage = {"total_tokens": len(texts)}
        await _reply(send, 200, {"model": self.model, "data": data, "usage": usage})


async def _reply(
    send: Any, status: int, payload: dict[str, Any], extra: tuple[tuple[bytes, bytes], ...] = ()
) -> None:
    body = json.dumps(payload).encode()
    headers = [(b"content-type", b"application/json"), *extra]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


@contextlib.asynccontextmanager
async def serving(**kw: Any) -> AsyncIterator[BatchingEmbedder]:
    """A `BatchingEmbedder` listening on a loopback port the kernel picks; its `url` is its
    API root."""
    stub = BatchingEmbedder(**kw)
    server = uvicorn.Server(uvicorn.Config(stub, lifespan="off", log_level="warning"))
    with socket.create_server(("127.0.0.1", 0)) as bound:
        serve = asyncio.create_task(server.serve(sockets=[bound]))
        try:
            async with asyncio.timeout(10):
                while not server.started:  # noqa: ASYNC110 — uvicorn sets a flag
                    await asyncio.sleep(0.01)
            stub.url = f"http://127.0.0.1:{bound.getsockname()[1]}/v1"
            yield stub
        finally:
            server.should_exit = True
            await serve


def configure(monkeypatch: Any, stub: BatchingEmbedder) -> None:
    """Point the content embedder at `stub`, with its key."""
    from server.settings import settings

    monkeypatch.setattr(settings, "content_embedding_provider", "compatible")
    monkeypatch.setattr(settings, "content_embedding_base_url", stub.url)
    monkeypatch.setattr(settings, "content_embedding_model", MODEL)
    monkeypatch.setenv("LOOM_CONTENT_EMBEDDING_API_KEY", KEY)
