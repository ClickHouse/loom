"""The `loom` CLI run against Loom in this process: the command runs in a thread on its
own event loop, and each request the SDK's transport sends is answered by a coroutine on
the test's loop, so a store call keeps the loop its clients were opened on."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
import pytest

Answer = Callable[[httpx.Request], Coroutine[Any, Any, httpx.Response]]


def answer_here(
    answer: Answer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, token: str = "in-process"
) -> None:
    """Send every request the CLI makes to `answer`, run on the calling test's loop, with
    `token` as the CLI's key; no profile, stored credential or token file is read."""
    loop = asyncio.get_running_loop()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_API_KEY", token)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")

    def handle(request: httpx.Request) -> httpx.Response:
        return asyncio.run_coroutine_threadsafe(answer(request), loop).result(timeout=300)

    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handle)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)


async def run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    """`loom <argv>` in a thread: its exit code, standard output and standard error."""
    from loom import cli

    capsys.readouterr()
    code = await asyncio.to_thread(cli.main, argv, "loom")
    printed = capsys.readouterr()
    return code, printed.out, printed.err
