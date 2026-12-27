"""The `loom` CLI run against Loom in this process: the command runs in a thread on its
own event loop, and each request it sends is answered by a coroutine on the test's loop,
so a store call keeps the loop its clients were opened on. `served_by` is that coroutine
for a client of the server in this process (`_in_process.served`)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
import pytest

Answer = Callable[[httpx.Request], Coroutine[Any, Any, httpx.Response]]
# The headers of an answer that describe its body as sent, which `served_by` passes on
# decoded and whole.
_SENT_AS = frozenset({"content-encoding", "content-length", "transfer-encoding"})
# The client class itself, which `send_here` makes each client with however often it runs.
_AsyncClient = httpx.AsyncClient


def answer_here(
    answer: Answer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, token: str = "in-process"
) -> None:
    """Send every request the SDK's CLI makes to `answer`, run on the calling test's loop,
    with `token` as the CLI's key; no profile, stored credential or token file is read."""
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_API_KEY", token)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    send_here(answer, monkeypatch)


def send_here(answer: Answer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Send each request of every `httpx.AsyncClient` made after this call to `answer`, run
    on the calling test's loop. The SDK's transport (`answer_here`) and the client of
    `loom export` and `loom import` (`server.cli.okf._Client`) make one for each command. A
    client made before the call, such as the one `served_by` sends through, is unchanged."""
    loop = asyncio.get_running_loop()

    def handle(request: httpx.Request) -> httpx.Response:
        return asyncio.run_coroutine_threadsafe(answer(request), loop).result(timeout=300)

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handle)
        kwargs.pop("http2", None)
        return _AsyncClient(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)


def served_by(client: httpx.AsyncClient) -> Answer:
    """An `Answer` that sends each request, with its own headers, to `client`, and passes
    its answer on."""

    async def answer(request: httpx.Request) -> httpx.Response:
        r = await client.request(
            request.method, request.url.path, content=request.content, headers=request.headers
        )
        headers = [(k, v) for k, v in r.headers.multi_items() if k.lower() not in _SENT_AS]
        return httpx.Response(r.status_code, content=r.content, headers=headers)

    return answer


async def run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    """`loom <argv>` in a thread: its exit code, standard output and standard error."""
    from loom import cli

    capsys.readouterr()
    code = await asyncio.to_thread(cli.main, argv, "loom")
    printed = capsys.readouterr()
    return code, printed.out, printed.err
