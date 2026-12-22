"""`--audience` on `loom call` and the `loom docs` commands, `LOOM_AUDIENCE` without it:
every request of the run carries `X-Loom-Audience`, a content answer that does not echo
it exits 1 as a field the server did not apply, and a printed command repeats it."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_output

from tests.unit.docs_cli import ScriptedServer, Wire, docs, wiring
from tests.unit.test_cli_docs_search import _answer, _hit

ECHOED = {"results": [], "audience": "group:g"}


class _Heard(ScriptedServer):
    """A scripted server that keeps the audience header of every request."""

    def __init__(self, **replies: Any) -> None:
        super().__init__(**replies)
        self.audiences: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.audiences.append(request.headers.get("X-Loom-Audience"))
        return super().__call__(request)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    monkeypatch.delenv("LOOM_AUDIENCE", raising=False)
    return wiring(monkeypatch, tmp_path)


def _call(capsys: pytest.CaptureFixture[str], *words: str) -> tuple[int, str]:
    code = cli.main(
        ["call", "search.query", "query=q", "--org", "acme", "--namespace", "team", *words]
    )
    return code, capsys.readouterr().err


def test_loom_call_sends_the_audience_and_requires_its_echo(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--audience` is left off the request, or an answer kept to the caller
    alone is printed as one kept to the audience."""
    server = wired(_Heard(search_query=[ECHOED, {"results": []}]))
    assert _call(capsys, "--audience", "group:g") == (0, "")
    assert _call(capsys, "--audience", "group:g") == (
        1,
        "loom call: not applied by this server: audience; try again after the upgrade\n",
    )
    assert server.audiences == ["group:g", "group:g"]


def test_loom_audience_is_the_default_and_the_flag_wins(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_AUDIENCE", "everyone")
    server = wired(_Heard(search_query=[{**ECHOED, "audience": "everyone"}, ECHOED]))
    assert _call(capsys)[0] == 0
    assert _call(capsys, "--audience", "group:g")[0] == 0
    assert server.audiences == ["everyone", "group:g"]


def test_without_an_audience_no_header_is_sent(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(_Heard(search_query=[{"results": []}]))
    assert _call(capsys) == (0, "")
    assert server.audiences == [None]


def test_loom_docs_sends_the_audience(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = wired(_Heard(knowledge_search=[_answer(_hit(), audience="group:g")]))
    code, out, err = docs(capsys, "search", "token validation", "--audience", "group:g")
    assert (code, err) == (0, "") and "a.md" in out
    assert server.sent("knowledge.search") and set(server.audiences) == {"group:g"}


def test_a_printed_command_repeats_the_audience() -> None:
    given = argparse.Namespace(org="acme", server=None, profile=None, audience="group:g")
    assert cli_output.session_words(given) == ["--org", "acme", "--audience", "group:g"]
    other = argparse.Namespace(org="acme", server=None, profile=None)
    assert cli_output.session_words(other) == ["--org", "acme"]
