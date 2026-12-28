"""Every request the server CLI sends names its build in `X-Loom-SDK: loom-cli/<server
version>` (`server.cli._client.BUILD_HEADER`), so the server serves its reads the
per-item defaults of the release it was built for: the shared client's, and those of
the transcript ingest, the recall import and the native memory import's ledger reads,
which take its headers without the session protection declaration
(`_client.json_headers`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from server import __version__
from server.cli import _client, import_native_memory, import_recall, shell
from server.cli._ingest_off_record import LedgerRead
from server.cli._ingest_sessions import StatusLine
from server.cli.native_memory import NativeState
from tests.unit.transcript_fakes import Server as TranscriptServer
from tests.unit.transcript_source_fixtures import clean_client_env

BUILD = f"loom-cli/{__version__}"
# As urllib stores a header's name.
HEADER = "X-loom-sdk"


class _Answer:
    status = 200

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return b"{}"


def test_every_request_of_the_shared_client_names_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[Any] = []

    def urlopen(req: Any, timeout: float = 0) -> _Answer:
        sent.append(req)
        return _Answer()

    monkeypatch.setattr(_client, "open_request", urlopen)
    assert _client.json_headers("")["X-Loom-SDK"] == BUILD
    _client.get_json("http://x/v1/health", "t")
    _client.post_json("http://x/v1/a.b", {}, "t")
    _client.post_bytes("http://x/v1/knowledge.upload", b"x", "t")
    _client.post_op("http://x", "a.b", {}, "t")
    assert [req.get_header(HEADER) for req in sent] == [BUILD] * 4


def test_every_request_of_a_transcript_ingest_names_the_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clean_client_env(monkeypatch, tmp_path)
    server = TranscriptServer()
    monkeypatch.setattr(_client, "open_request", server.urlopen)
    chat = tmp_path / "chat.json"
    chat.write_text(json.dumps([{"role": "user", "content": "hi"}]))
    args = argparse.Namespace(
        server_url="http://x",
        token="t",
        org="o",
        namespace="n",
        agent="a",
        thread_id=None,
        file=str(chat),
        undo="",
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(args) == 0
    assert server.headers and [h[HEADER] for h in server.headers] == [BUILD] * len(server.headers)


async def test_every_request_of_a_recall_import_names_the_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clean_client_env(monkeypatch, tmp_path)
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    write, close = await import_recall._recall_make_writer(
        argparse.Namespace(base_url="http://x", token="t")
    )
    await write("conversation.append", {})
    await close()
    assert [r.headers.get("X-Loom-SDK") for r in sent] == [BUILD]


def test_every_ledger_read_of_a_native_memory_import_names_the_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clean_client_env(monkeypatch, tmp_path)
    sent: list[Any] = []
    ledgers: list[LedgerRead] = []

    def urlopen(req: Any, timeout: float = 0) -> _Answer:
        sent.append(req)
        return _Answer()

    def off_checker(*_: Any, ledger: LedgerRead, **__: Any) -> Any:
        ledgers.append(ledger)
        return lambda _entry: ""

    monkeypatch.setattr(_client, "open_request", urlopen)
    monkeypatch.setattr(import_native_memory, "off_checker", off_checker)
    target = import_native_memory._Target(
        base="http://x", token="t", org="o", namespace="n", agent="a", client="claude-code", me=""
    )
    state = NativeState("claude-code", True, True, "", "", None, 0, 0, False)
    import_native_memory._off_reason(target, state, tmp_path, [], StatusLine())
    [ledger] = ledgers
    ledger("s1")
    assert sent and [req.get_header(HEADER) for req in sent] == [BUILD] * len(sent)
