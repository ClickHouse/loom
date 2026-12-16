"""A client command of the server package sends each request to the address it was
given: a redirect is an answer with its status, and no request goes to the address it
names."""

from __future__ import annotations

import argparse
import ast
import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import server.cli
from server.cli import _client, _ingest_http, app
from tests.unit.login_session import empty_home, refreshes, sign_in

_TOKEN = "made-up-token"
_REDIRECTS = (301, 302, 303, 307, 308)
# One request as a server got it: its method, `Authorization` and declaration header.
_Got = tuple[str, str | None, str | None]


@dataclass
class _Stage:
    """Two servers on loopback ports. `first` answers every request `status` with a
    `Location` on `second` and a JSON body whose `detail` repeats it; `second` answers
    200 with a JSON object. Each keeps what reached it."""

    first: str = ""
    second: str = ""
    status: int = 302
    at_first: list[_Got] = field(default_factory=list)
    at_second: list[_Got] = field(default_factory=list)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def got(self) -> _Got:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        headers = self.headers
        return self.command, headers.get("Authorization"), headers.get("X-Loom-Session-Protection")

    def answer(self, status: int, body: bytes, location: str = "") -> None:
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Stage]:
    """The two servers, under an empty home; both are closed when the case ends."""
    held = _Stage()

    class First(_Handler):
        def redirect(self) -> None:
            held.at_first.append(self.got())
            there = f"{held.second}{self.path}"
            self.answer(held.status, json.dumps({"detail": there}).encode(), there)

        do_GET = do_POST = redirect

    class Second(_Handler):
        def keep(self) -> None:
            held.at_second.append(self.got())
            self.answer(200, b'{"stored": 1}')

        do_GET = do_POST = keep

    empty_home(monkeypatch, tmp_path)
    # The machine's own choices: a declaration the case did not make, and a proxy that
    # would stand between the case and its servers.
    monkeypatch.delenv("LOOM_SESSION_PROTECTION", raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), handler) for handler in (First, Second)]
    for one in servers:
        threading.Thread(target=one.serve_forever, daemon=True).start()
    held.first = f"http://127.0.0.1:{servers[0].server_port}"
    # Another host name and another port than the first.
    held.second = f"http://localhost:{servers[1].server_port}"
    try:
        yield held
    finally:
        for one in servers:
            one.shutdown()
            one.server_close()


def _headers() -> dict[str, str]:
    return {"Content-Type": "application/json", "Authorization": f"Bearer {_TOKEN}"}


def _status_alone(status: int) -> Any:
    return status, {"detail": ""}


def _line(status: int) -> str:
    return f"HTTP {status} {HTTPStatus(status).phrase}"


# Each sender: its method, the call, and what it answers a status that is not 200.
_SENDERS: dict[str, tuple[str, Callable[[str], Any], Callable[[int], Any]]] = {
    "_client.get_json": (
        "GET",
        lambda base: _client.get_json(f"{base}/v1/admin/workers.status", _TOKEN),
        _status_alone,
    ),
    "_client.post_json": (
        "POST",
        lambda base: _client.post_json(f"{base}/v1/run.list", {}, _TOKEN),
        _status_alone,
    ),
    "_client.post_bytes": (
        "POST",
        lambda base: _client.post_bytes(f"{base}/v1/knowledge.upload", b"text", _TOKEN),
        _status_alone,
    ),
    "_client.post_op": (
        "POST",
        lambda base: _client.post_op(base, "run.list", {}, _TOKEN),
        _status_alone,
    ),
    "_ingest_http.post_op": (
        "POST",
        lambda base: _ingest_http.post_op(base, _headers(), "run.list", {}, timeout=5.0),
        lambda status: _ingest_http.OpReply(status, {}, _line(status), 6),
    ),
    "_ingest_http.post_turn": (
        "POST",
        lambda base: _ingest_http.post_turn(
            base, _headers(), {}, use_import=False, thread_id="t", index=0, written=0
        ),
        lambda status: (6, {}),
    ),
}


@pytest.mark.parametrize("status", _REDIRECTS)
@pytest.mark.parametrize("sender", _SENDERS)
def test_a_sender_answered_a_redirect_sends_nothing_to_the_address_it_names(
    sender: str, status: int, stage: _Stage, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a sender answered a redirect sends a request to the address the
    redirect names, sends its own request more than once, reads the redirect as anything
    but its status, or keeps the redirect's `Location` or body in what it answers or
    prints."""
    method, send, answered = _SENDERS[sender]
    stage.status = status
    answer = send(stage.first)
    out = capsys.readouterr()
    assert stage.at_second == []
    assert stage.at_first == [(method, f"Bearer {_TOKEN}", None)]
    assert answer == answered(status)
    assert stage.second not in f"{answer!r}{out.out}{out.err}"
    if sender == "_ingest_http.post_turn":
        assert out.err == f"ERROR: thread t turn 0 failed: {_line(status)}\n"


def _exit_code(argv: list[str]) -> Any:
    """What the process of `loom <argv>` exits with."""
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for add in app._SUBCOMMAND_BUILDERS:
        add(sub)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SystemExit as stop:
        return stop.code


# Commands signed by the stored session: the op their line names, their words and the
# method of their request.
_SIGNED = {
    "workers.status": (["workers", "status"], "GET"),
    "knowledge.source.list": (
        ["knowledge", "source", "list", "--namespace", "docs", "--org", "acme"],
        "POST",
    ),
}


@pytest.mark.parametrize("op", _SIGNED)
def test_a_session_token_reaches_only_the_server_it_signed_in_to(
    op: str,
    stage: _Stage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a command signed by a stored session, whose server answers a redirect,
    sends the session's token or its declaration to the address the redirect names,
    prints that address's answer as the operation's, asks a refresh, or ends other than
    with exit 1 and the line of the redirect's status."""
    words, method = _SIGNED[op]
    sign_in(tmp_path, default=(stage.first, "T1"))
    asked = refreshes(monkeypatch)
    monkeypatch.setenv("LOOM_SESSION_PROTECTION", "v1")
    code = _exit_code(words)
    out = capsys.readouterr()
    assert code == 1
    assert f"{op} → HTTP 302 Found" in out.err
    assert "stored" not in out.out and stage.second not in out.out + out.err
    assert stage.at_second == [] and asked == []
    assert stage.at_first == [(method, "Bearer T1", "v1")]


def _called(tree: ast.Module) -> set[str]:
    """The last name of every call in `tree`: `urlopen` for `urllib.request.urlopen(...)`."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            names.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
    return names


def test_every_request_of_the_package_is_opened_by_the_one_opener() -> None:
    """Fails when a module of `server/cli` other than `lite.py`, whose requests go to
    the local stack and carry no token, calls `urlopen`, or when a module other than
    `_client.py` builds an opener: a request opened beside `open_request` follows a
    redirect."""
    root = Path(server.cli.__file__).parent
    found: dict[str, set[str]] = {"urlopen": set(), "build_opener": set()}
    for path in sorted(root.rglob("*.py")):
        called = _called(ast.parse(path.read_text(encoding="utf-8")))
        for name in found.keys() & called:
            found[name].add(path.relative_to(root).as_posix())
    assert found == {"urlopen": {"lite.py"}, "build_opener": {"_client.py"}}
