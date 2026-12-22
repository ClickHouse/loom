"""The SDK's bot login with a proof key (`dpop=True`, LOOM_DPOP): a DPoP proof at
/oauth/token, and, once the server binds the token, `Authorization: DPoP` with a fresh
proof on every request, each signed for the URL the server's metadata names and checked
here by the server's own proof check."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk" / "python"))

from loom import machine
from loom.errors import AuthInvalid

from server.auth import dpop

SERVER = "http://loom.svc:7777"  # where the bot reaches the server
ISSUER = "https://loom.example.com"  # the URL the server's metadata names


class Server:
    """A token endpoint answering `token_type`, and what it was sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, token_type: str = "DPoP") -> None:
        self.token_type = token_type
        self.proofs: list[str] = []
        monkeypatch.setattr(machine.httpx, "get", self.get)
        monkeypatch.setattr(machine.httpx, "post", self.post)
        monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "ci-token")
        for var in ("LOOM_WORKLOAD_TOKEN_FILE", "ACTIONS_ID_TOKEN_REQUEST_URL"):
            monkeypatch.delenv(var, raising=False)

    def get(self, url: str, timeout: float) -> httpx.Response:
        assert url == f"{SERVER}/.well-known/oauth-authorization-server"
        meta = {"issuer": f"{ISSUER}/", "token_endpoint": f"{ISSUER}/oauth/token"}
        return httpx.Response(200, json=meta, request=httpx.Request("GET", url))

    def post(
        self, url: str, *, data: dict[str, str], headers: dict[str, str], timeout: float
    ) -> httpx.Response:
        assert url == f"{SERVER}/oauth/token"
        if "DPoP" in headers:
            self.proofs.append(headers["DPoP"])
        n = len(self.proofs)
        body = {"access_token": f"t{n}", "token_type": self.token_type, "expires_in": 3600}
        return httpx.Response(200, json=body)


def _checked(proof: str, method: str, url: str, token: str | None) -> str:
    """The key that signed `proof`, as the server's check finds it."""
    target = dpop.normalized_url(url)
    assert target is not None
    return dpop.verify_proof(
        proof, method=method, targets={target}, access_token=token, now=machine.time.time()
    )


def test_a_bound_bots_requests_carry_a_proof_of_the_key_its_token_is_bound_to(
    monkeypatch,
) -> None:
    server = Server(monkeypatch)
    login = machine.MachineLogin(SERVER, "deploy", dpop=True)
    request = httpx.Request("POST", f"{SERVER}/v1/memory.search?limit=5")
    flow = login.sync_auth_flow(request)
    sent = next(flow)
    # The token request proved the key, signed for the token endpoint the metadata names.
    [at_token] = server.proofs
    key = _checked(at_token, "POST", f"{ISSUER}/oauth/token", None)
    # The request: the DPoP scheme and a proof of the same key, for this method, path and token.
    assert sent.headers["Authorization"] == "DPoP t1"
    assert _checked(sent.headers["DPoP"], "POST", f"{ISSUER}/v1/memory.search", "t1") == key
    # A 401 gets a new token and a new proof for it.
    again = flow.send(httpx.Response(401))
    assert again.headers["Authorization"] == "DPoP t2"
    assert _checked(again.headers["DPoP"], "POST", f"{ISSUER}/v1/memory.search", "t2") == key


async def test_the_async_flow_sends_a_proof_too(monkeypatch) -> None:
    Server(monkeypatch)
    login = machine.MachineLogin(SERVER, "deploy", dpop=True)
    flow = login.async_auth_flow(httpx.Request("GET", f"{SERVER}/v1/whoami"))
    sent = await flow.__anext__()
    assert sent.headers["Authorization"] == "DPoP t1"
    assert _checked(sent.headers["DPoP"], "GET", f"{ISSUER}/v1/whoami", "t1")


def test_a_server_that_binds_no_token_is_sent_a_bearer_token(monkeypatch) -> None:
    server = Server(monkeypatch, token_type="Bearer")
    login = machine.MachineLogin(SERVER, "deploy", dpop=True)
    sent = next(login.sync_auth_flow(httpx.Request("GET", f"{SERVER}/v1/whoami")))
    assert len(server.proofs) == 1
    assert sent.headers["Authorization"] == "Bearer t1" and "DPoP" not in sent.headers


def test_a_token_is_sent_as_it_was_issued_after_a_renewal_changed_the_binding(
    monkeypatch,
) -> None:
    """A request still sending the token a renewal replaced signs it as it was issued."""
    server = Server(monkeypatch)
    login = machine.MachineLogin(SERVER, "deploy", dpop=True)
    held = login.token()
    server.token_type = "Bearer"  # the server stopped binding meanwhile
    assert login.token(refused=held) == "t2"
    url = f"{SERVER}/v1/whoami"
    sent = login.authorization(held, "GET", url)
    assert sent["Authorization"] == "DPoP t1"
    assert _checked(sent["DPoP"], "GET", f"{ISSUER}/v1/whoami", "t1")
    assert login.authorization("t2", "GET", url) == {"Authorization": "Bearer t2"}


def test_without_dpop_no_proof_is_sent_and_a_bound_answer_is_refused(monkeypatch) -> None:
    server = Server(monkeypatch)
    with pytest.raises(AuthInvalid, match="DPoP token was answered"):
        machine.MachineLogin(SERVER, "deploy").token()
    assert server.proofs == []


@pytest.mark.parametrize(("value", "on"), [("1", True), ("on", True), ("", False), ("0", False)])
def test_loom_dpop_turns_the_proof_key_on(monkeypatch, value: str, on: bool) -> None:
    monkeypatch.setenv("LOOM_CLIENT_ID", "deploy")
    monkeypatch.setenv("LOOM_DPOP", value)
    for var in ("LOOM_CLIENT_KEY_FILE", "LOOM_CLIENT_KEY", "LOOM_CLIENT_KEY_SECRET"):
        monkeypatch.delenv(var, raising=False)
    login: Any = machine.machine_login(SERVER)
    assert (login._proof_key is not None) is on


def test_whoami_sends_a_bound_bots_token_with_a_proof(monkeypatch, tmp_path) -> None:
    from loom import credentials

    Server(monkeypatch)
    asked: list[httpx.Request] = []

    def whoami(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"authenticated": True, "subject": "sa:deploy"})

    real = httpx.Client
    monkeypatch.setattr(
        credentials.httpx,
        "Client",
        lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(whoami)}),
    )
    monkeypatch.setattr(credentials, "CREDENTIALS_FILE", tmp_path / "credentials")
    for var in ("LOOM_API_KEY", "LOOM_API_KEY_FILE", "LOOM_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", SERVER)
    monkeypatch.setenv("LOOM_CLIENT_ID", "deploy")
    monkeypatch.setenv("LOOM_DPOP", "1")
    assert credentials.whoami()["credential"] == "LOOM_CLIENT_ID"
    [request] = asked
    assert request.headers["Authorization"] == "DPoP t1"
    assert _checked(request.headers["DPoP"], "GET", f"{ISSUER}/v1/whoami", "t1")
