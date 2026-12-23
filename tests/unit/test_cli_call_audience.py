"""`--audience` on `loom call` and the `loom docs` commands, `LOOM_AUDIENCE` without it
on those and every other command of the docs session: every request of the run carries
`X-Loom-Audience`, a content answer that does not echo it exits 1 as a field the server
did not apply, and a printed command repeats it, but for a printed `loom login`."""

from __future__ import annotations

import argparse
import json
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
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.audiences.append(request.headers.get("X-Loom-Audience"))
        self.requests.append(request)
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


ROUTE_WORDS = ["org=acme", "namespace=team", "query=q", "--audience", "group:g"]


def test_loom_call_by_the_op_route_sends_the_audience_and_requires_its_echo(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom call /v1/<op>` takes the audience off the op's call, which the op
    endpoint then answers for the caller alone, or prints an answer that does not echo it
    and exits 0, as `loom call <op>` never does. The body goes as given."""
    server = wired(_Heard(search_query=[ECHOED, {"results": []}]))
    assert cli.main(["call", "/v1/search.query", *ROUTE_WORDS]) == 0
    assert json.loads(capsys.readouterr().out) == ECHOED
    assert cli.main(["call", "/v1/search.query", *ROUTE_WORDS]) == 1
    assert capsys.readouterr() == (
        "",
        "loom call: not applied by this server: audience; try again after the upgrade\n",
    )
    assert server.audiences == ["group:g", "group:g"]
    assert server.sent("search.query") == [{"org": "acme", "namespace": "team", "query": "q"}] * 2


REFUSED_ROUTE = (
    "loom call: /v1/memory.frobnicate is no op this SDK knows, so its answer cannot be "
    "checked against the audience: upgrade the SDK, or call it with --audience ''\n"
)


@pytest.mark.parametrize("by", ["flag", "env"])
def test_loom_call_refuses_an_audience_for_an_op_route_the_sdk_does_not_know(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """Fails when an audience, from `--audience` or from `LOOM_AUDIENCE` alone, goes or is
    dropped on a call of an op the installed SDK lacks: no answer of it can be checked
    against the audience, so the line is refused before any request, as a usage error. A
    route outside the op endpoint is still called, with no audience."""
    server = wired(_Heard())
    words = ROUTE_WORDS if by == "flag" else ROUTE_WORDS[:-2]
    if by == "env":
        monkeypatch.setenv("LOOM_AUDIENCE", "group:g")
    assert cli.main(["call", "/v1/memory.frobnicate", *words]) == 2
    assert capsys.readouterr() == ("", REFUSED_ROUTE)
    assert server.audiences == []
    assert cli.main(["call", "/v1/me/service_accounts", *words]) == 1  # the 404 here
    assert server.audiences == [None]


def test_an_empty_audience_calls_an_op_route_the_sdk_does_not_know(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `--audience ''`, which names none over `LOOM_AUDIENCE`, does not let the
    route of an op the installed SDK lacks be called, or sends an audience with it."""
    monkeypatch.setenv("LOOM_AUDIENCE", "group:g")
    server = wired(_Heard())
    assert cli.main(["call", "/v1/memory.frobnicate", *ROUTE_WORDS[:-2], "--audience", ""]) == 1
    assert "loom call: [RESOURCE_NOT_FOUND]" in capsys.readouterr().err  # the 404 here
    assert server.audiences == [None]
    assert server.sent("memory.frobnicate") == [{"org": "acme", "namespace": "team", "query": "q"}]


def test_loom_call_by_the_op_route_without_an_audience_sends_the_body_as_given(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom call /v1/<op>` with no audience sends the header, changes the body,
    or does not print the answer."""
    server = wired(_Heard(search_query=[{"results": []}]))
    assert cli.main(["call", "/v1/search.query", *ROUTE_WORDS[:-2]]) == 0
    assert json.loads(capsys.readouterr().out) == {"results": []}
    assert server.audiences == [None]
    assert server.sent("search.query") == [{"org": "acme", "namespace": "team", "query": "q"}]


def test_loom_call_by_the_op_route_begins_no_ambient_run(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `LOOM_AUTO_RUN=1` changes what `loom call /v1/<op>` sends: a run begun
    or completed around it, a `run_id` stamped into the body or an `X-Loom-Run-Id` label,
    or a `namespace` of "" taken off the body."""
    monkeypatch.setenv("LOOM_AUTO_RUN", "1")
    server = wired(_Heard(memory_set=[{"written": True}]))
    words = ["memory_key=k", "value=v", "namespace="]
    assert cli.main(["call", "/v1/memory.set", *words]) == 0
    assert json.loads(capsys.readouterr().out) == {"written": True}
    assert server.bodies == {"memory.set": [{"memory_key": "k", "value": "v", "namespace": ""}]}
    assert [r.headers.get("X-Loom-Run-Id") for r in server.requests] == [None]


class _Download(_Heard):
    """A scripted server whose download answers the file with the audience header it was
    sent, or with no echo after `older` (a server that cannot keep a download to one)."""

    def __init__(self, *, older: bool) -> None:
        super().__init__()
        self.older = older

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/knowledge.download":
            return super().__call__(request)
        sent = request.headers.get("X-Loom-Audience")
        self.audiences.append(sent)
        echo = {} if self.older or not sent else {"X-Loom-Audience": sent}
        return httpx.Response(200, content=b"# Notes\n", headers=echo)


@pytest.mark.parametrize("older", [False, True])
def test_loom_call_requires_a_download_to_echo_the_audience(
    wired: Wire, capsysbinary: pytest.CaptureFixture[bytes], older: bool
) -> None:
    """Fails when `loom call` prints a file a server served for the caller alone as one
    kept to the audience the command named."""
    server = wired(_Download(older=older))
    route = "/v1/knowledge.download?org=acme&namespace=team&source_uri=repo://a.md"
    code = cli.main(["call", route, "--audience", "group:g"])
    printed = capsysbinary.readouterr()
    assert server.audiences == ["group:g"]
    if older:
        assert (code, printed.out) == (1, b"")
        assert b"not applied by this server: audience" in printed.err
    else:
        assert (code, printed.out, printed.err) == (0, b"# Notes\n", b"")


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


def test_loom_audience_reaches_a_command_without_the_flag(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a command that shares the docs session but takes no `--audience` leaves
    `LOOM_AUDIENCE` off its requests: a bot that must name an audience would meet a
    refusal that no flag of the command fixes."""
    monkeypatch.setenv("LOOM_AUDIENCE", "group:g")
    listed = {"items": [], "next_cursor": "", "audience": "group:g"}
    server = wired(_Heard(knowledge_source_held=[listed]))
    code = cli.main(["sources", "held", "--name", "wiki", "--namespace", "eng", "--org", "acme"])
    assert (code, capsys.readouterr().out) == (0, "No held values.\n")
    assert server.sent("knowledge.source.held") and set(server.audiences) == {"group:g"}


def test_loom_docs_sends_the_audience(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a `loom docs` command leaves `--audience` off a request of its run."""
    server = wired(_Heard(knowledge_search=[_answer(_hit(), audience="group:g")]))
    code, out, err = docs(capsys, "search", "token validation", "--audience", "group:g")
    assert (code, err) == (0, "") and "a.md" in out
    assert server.sent("knowledge.search") and set(server.audiences) == {"group:g"}
    got = {"found": True, "source_uri": "a.md", "content": "one", "audience": "group:g"}
    server = wired(_Heard(knowledge_get=[got]))
    assert docs(capsys, "cat", "a.md", "--audience", "group:g") == (0, "one\n", "")
    assert server.sent("knowledge.get") and set(server.audiences) == {"group:g"}


def test_a_loom_docs_follow_up_repeats_the_audience(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command a `loom docs` refusal says to run drops the run's
    `--audience`, so the listing it names is read for the caller alone."""
    wired(_Heard())
    assert docs(capsys, "confirm", "--row", "1", "--note", "x", "--audience", "group:g") == (
        2,
        "",
        "loom docs confirm: no row 1 in a listing from this server and org; run "
        "`loom docs stale --org acme --audience group:g` first\n",
    )


def test_a_printed_command_repeats_the_audience() -> None:
    """Fails when a printed command drops the run's `--audience`, or a printed
    `loom login`, which takes none, carries it."""
    given = argparse.Namespace(org="acme", server=None, profile=None, audience="group:g")
    assert cli_output.session_words(given) == ["--org", "acme", "--audience", "group:g"]
    other = argparse.Namespace(org="acme", server=None, profile=None)
    assert cli_output.session_words(other) == ["--org", "acme"]
    signed = argparse.Namespace(
        org="acme", server="https://l.example", profile="work", audience="group:g"
    )
    server = ["--server", "https://l.example", "--profile", "work"]
    assert cli_output.server_words(signed) == [*server, "--audience", "group:g"]
    assert cli_output.login_words(signed) == server
