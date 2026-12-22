"""`loom whoami` and `loom.whoami()` with `--on-behalf-of`, `--audience` and `--server`:
the headers go as a call sends them and the server's answer is printed as it came. The
server is a MockTransport."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, credentials
from loom.errors import AuthInsufficient, LoomError, ValidationError

_SERVER = "https://loom.example"
# A strict bot's answer for a person, with a key no SDK knows.
_ANSWER = {
    "authenticated": True,
    "subject": "sa:helper",
    "effective_subject": "ana@example.com",
    "impersonated_by": "sa:helper",
    "act": "sa:helper",
    "acting_for_mode": "strict",
    "audience": "group:ops",
    "extra": 1,
}


class _Wire:
    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.answer = httpx.Response(200, json=_ANSWER)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return self.answer

    def headers(self) -> list[dict[str, str]]:
        """The acting-for, audience and credential headers of each request, by name."""
        names = ("x-loom-on-behalf-of", "x-loom-audience", "authorization")
        return [{n: r.headers[n] for n in names if n in r.headers} for r in self.seen]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Wire:
    for name in ("LOOM_PROFILE", "LOOM_BASE_URL", "LOOM_CLIENT_ID", "LOOM_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", "sk-madeup-key")
    monkeypatch.setattr(credentials, "CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    fake = _Wire()
    real = httpx.Client

    def client(*args: Any, **kw: Any) -> httpx.Client:
        kw["transport"] = httpx.MockTransport(fake)
        return real(*args, **kw)

    monkeypatch.setattr(credentials.httpx, "Client", client)
    return fake


def test_whoami_sends_the_acting_for_and_audience_headers_and_prints_the_answer_as_sent(
    wire: _Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom whoami` leaves out a header it was given, sends one it was not,
    or prints anything of the server's answer other than as the server sent it."""
    argv = ["whoami", "--server", _SERVER, "--on-behalf-of", "ana@example.com"]
    assert cli.main([*argv, "--audience", "group:ops"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"credential": "LOOM_API_KEY", "server": _SERVER, **_ANSWER}
    assert list(printed)[2:] == list(_ANSWER)
    assert [str(r.url) for r in wire.seen] == [f"{_SERVER}/v1/whoami"]
    assert wire.headers() == [
        {
            "x-loom-on-behalf-of": "ana@example.com",
            "x-loom-audience": "group:ops",
            "authorization": "Bearer sk-madeup-key",
        }
    ]
    assert cli.main(["whoami", "--server", _SERVER]) == 0
    assert wire.headers()[1] == {"authorization": "Bearer sk-madeup-key"}


def test_whoami_sends_the_headers_with_a_stored_session(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a session named with `--profile` asks without the headers, or the answer
    stops naming the profile."""
    monkeypatch.delenv("LOOM_API_KEY")
    tokens = {"access_token": "a1", "refresh_token": "r1", "expires_in": 3600}
    credentials._save("work", _SERVER, tokens, session="s")
    assert cli.main(["whoami", "--profile", "work", "--on-behalf-of", "ana@example.com"]) == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "work"
    assert wire.headers() == [
        {"x-loom-on-behalf-of": "ana@example.com", "authorization": "Bearer a1"}
    ]


@pytest.mark.parametrize(
    ("option", "argument"), [("--audience", "audience"), ("--on-behalf-of", "on_behalf_of")]
)
def test_whoami_refuses_a_value_no_header_can_carry_before_sending(
    wire: _Wire, capsys: pytest.CaptureFixture[str], option: str, argument: str
) -> None:
    """Fails when a value with a line break reaches the HTTP library, the refusal quotes
    it, or it names another input than the flag or the argument the caller gave."""
    with pytest.raises(SystemExit) as stopped:
        cli.main(["whoami", "--server", _SERVER, option, "group:a\nb"], "loom")
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert err.endswith(
        f"loom whoami: error: argument {option}: must be printable ASCII text with no space "
        "at either end\n"
    )
    assert "group:a" not in err and wire.seen == []
    with pytest.raises(LoomError) as refused:
        credentials.whoami(server=_SERVER, **{argument: "group:a\nb"})
    assert str(refused.value) == (
        f"/v1/whoami: not sent: {argument} must be printable ASCII text with no space at either end"
    )
    assert refused.value.category == "input" and wire.seen == []


@pytest.mark.parametrize(
    ("status", "detail", "error"),
    [
        (
            403,
            {"code": "AUTH_INSUFFICIENT", "message": "a trusted caller acts for a Loom subject"},
            AuthInsufficient,
        ),
        (
            422,
            {
                "code": "VALIDATION_FAILED",
                "message": "audience must be group:<id>, everyone, public or user:<person>",
                "reason": "audience_unresolved",
            },
            ValidationError,
        ),
    ],
)
def test_whoami_raises_the_servers_refusal_of_a_header_as_its_typed_error(
    wire: _Wire,
    capsys: pytest.CaptureFixture[str],
    status: int,
    detail: dict[str, str],
    error: type[LoomError],
) -> None:
    """Fails when the server's refusal of the acting-for subject or the audience is told
    as a refusal of the credential, or loses its reason."""
    wire.answer = httpx.Response(status, json={"detail": detail})
    with pytest.raises(error) as refused:
        credentials.whoami(server=_SERVER, on_behalf_of="group:staff", audience="x")
    assert refused.value.code == detail["code"]
    assert cli.main(["whoami", "--server", _SERVER, "--audience", "x"]) == 1
    first, *rest = capsys.readouterr().err.splitlines()
    assert first == f"loom whoami: [{detail['code']}] {detail['message']}"
    assert rest == (["  reason: audience_unresolved"] if "reason" in detail else [])
