"""`Transport.request` to a route outside the op registry sends the caller's request id
and headers, and a caller's header never replaces one the SDK sets or a client default.
CH-free: a MockTransport stands in for Loom."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest
from loom.agent import Agent
from loom.errors import LoomError


def _agent(sent: list[httpx.Request]) -> Agent:
    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, json={"authenticated": True})

    a = Agent(org="acme", namespace="handbook", agent="bot", api_key="k", base_url="http://x")
    a.transport._client = httpx.AsyncClient(
        base_url="http://x",
        headers={"Authorization": "Bearer k", "X-Client-Default": "kept"},
        transport=httpx.MockTransport(handler),
    )
    return a


def _sent(**kw: Any) -> httpx.Request:
    sent: list[httpx.Request] = []
    body = asyncio.run(_agent(sent).transport.request_json("GET", "/v1/whoami", **kw))
    assert body == {"authenticated": True}
    [request] = sent
    return request


def test_the_request_id_is_sent_as_given_and_one_the_server_would_not_keep_is_replaced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert _sent(request_id="chat-0123456789abcdef01234567").headers["X-Request-Id"] == (
        "chat-0123456789abcdef01234567"
    )
    with caplog.at_level(logging.WARNING, logger="loom"):
        made = _sent(request_id="not a token!").headers["X-Request-Id"]
    assert made != "not a token!" and len(made) == 36
    assert "not a token!" not in caplog.text
    assert len(_sent().headers["X-Request-Id"]) == 36


@pytest.mark.parametrize("case", [str, str.lower])
def test_a_callers_header_is_sent_and_never_replaces_the_sdks_own_or_a_client_default(
    case: Any,
) -> None:
    spoofed = ("User-Agent", "X-Request-Id", "X-Client-Default", "X-Loom-Session-Protection")
    request = _sent(
        request_id="rid-1",
        params={"ceiling_access": "true"},
        headers={"X-Loom-On-Behalf-Of": "person@example.com", **{case(n): "x" for n in spoofed}},
    )
    headers = request.headers
    assert headers["X-Loom-On-Behalf-Of"] == "person@example.com"
    assert all(len(headers.get_list(name)) <= 1 for name in spoofed)
    assert headers["X-Request-Id"] == "rid-1"
    assert headers["X-Client-Default"] == "kept"
    assert headers["User-Agent"].startswith("loom-")
    assert "X-Loom-Session-Protection" not in headers
    assert headers["Authorization"] == "Bearer k"
    assert request.url.params["ceiling_access"] == "true"


@pytest.mark.parametrize(
    ("headers", "named"),
    [
        ({"X-Trace": "caf\u00e9"}, "printable ASCII"),
        ({"authorization": "Bearer other"}, "cannot carry a credential"),
    ],
)
def test_a_header_a_request_cannot_carry_or_a_credential_is_refused_before_sending(
    headers: dict[str, str], named: str
) -> None:
    sent: list[httpx.Request] = []
    with pytest.raises(LoomError) as refused:
        asyncio.run(_agent(sent).transport.request("GET", "/v1/whoami", headers=headers))
    assert named in str(refused.value) and "other" not in str(refused.value)
    assert refused.value.category == "input" and refused.value.retryable is False
    assert sent == []
