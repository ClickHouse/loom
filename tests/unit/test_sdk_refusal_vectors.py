"""The Python, TypeScript, Ruby, Go and Rust SDKs map an error answer to its class by one
rule, held to `sdk/testdata/refusal_vectors.json`: the reason first, then the code, then
the HTTP status. This runs the Python side of it, vector by vector, and holds the file to
the refusal table it is generated from. The TypeScript, Ruby, Rust and Go suites read the
same file."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk" / "python"))

from loom import delegation, machine
from loom.errors import (
    ERROR_CODES,
    BackendUnavailable,
    DelegationRequired,
    LabelRefused,
    LoomError,
    delegation_required,
    from_response,
)

from scripts.codegen import refusal_vectors

VECTORS = Path(__file__).resolve().parents[2] / "sdk" / "testdata" / "refusal_vectors.json"
VECTOR_KEYS = {"name", "kind", "status", "body", "expect"}
EXPECT_KEYS = {"class", "reason", "code", "consent_link", "namespaces", "terminal"}
_OWN_CLASSES: dict[str, type[LoomError]] = {
    "DelegationRequired": DelegationRequired,
    "LabelRefused": LabelRefused,
}


def _file() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(VECTORS.read_text(encoding="utf-8"))
    return loaded


def _vectors(kind: str) -> list[dict[str, Any]]:
    return [v for v in _file()["vectors"] if v["kind"] == kind]


def test_the_file_is_well_formed_and_current() -> None:
    file = _file()
    assert VECTORS.read_text(encoding="utf-8") == refusal_vectors.build(), (
        f"stale: run {refusal_vectors.COMMAND}"
    )
    names = [v["name"] for v in file["vectors"]]
    assert len(names) == len(set(names)), "a vector name repeats"
    for vector in file["vectors"]:
        assert set(vector) == VECTOR_KEYS, vector["name"]
        assert set(vector["expect"]) == EXPECT_KEYS, vector["name"]
    assert {v["kind"] for v in file["vectors"]} == {"http", "oauth"}


@pytest.mark.parametrize("vector", _vectors("http"), ids=lambda v: str(v["name"]))
def test_each_answer_raises_its_class(vector: dict[str, Any]) -> None:
    expect = vector["expect"]
    err = from_response(vector["body"], vector["status"])
    if expect["class"]:
        assert type(err) is _OWN_CLASSES[expect["class"]]
    else:
        assert not isinstance(err, tuple(_OWN_CLASSES.values()))
        coded = ERROR_CODES.get(expect["code"], LoomError)
        assert isinstance(err, BackendUnavailable if vector["status"] >= 500 else coded)
    assert (err.reason, err.code, err.status) == (
        expect["reason"],
        expect["code"],
        vector["status"],
    )
    assert getattr(err, "consent_link", "") == expect["consent_link"]
    assert list(getattr(err, "namespaces", ())) == expect["namespaces"]
    link = vector["body"]["detail"].get("consent_link")
    if link:
        assert link not in str(err) and link not in repr(err)


def test_a_reason_under_another_code_is_another_refusal() -> None:
    """Fails when a reason under a code its class does not extend picks that class, or
    ends a 401 that a fresh token can pass."""
    body = {"detail": {"code": "AUTH_INSUFFICIENT", "reason": "delegation_required"}}
    err = from_response(body, 403)
    assert not isinstance(err, DelegationRequired)
    assert err.reason == "delegation_required"
    assert not delegation_required(json.dumps(body).encode())
    assert delegation_required(json.dumps(_terminal()["body"]).encode())
    err = from_response({"detail": {"code": "BAD_CONFIG", "reason": "label_too_wide"}}, 422)
    assert not isinstance(err, LabelRefused)


def test_the_kept_limit_refusal_is_a_label_refusal_with_its_cause_and_step() -> None:
    """Fails when the server's refusal past `kept_label_max_items` reaches a client as a
    plain ValidationError, without the cause and next step its body names."""
    from server.core.errors import PerItemLabelOverLimitError

    detail = PerItemLabelOverLimitError(cause="kept_limit").to_detail()
    err = from_response({"detail": detail}, 422)
    assert type(err) is LabelRefused and err.reason == "per_item_label_over_limit"
    assert (err.detail["cause"], err.detail["next_step"]) == ("kept_limit", detail["next_step"])
    assert err.namespaces == ()


def test_namespaces_that_are_not_a_list_read_as_none() -> None:
    detail = {"code": "VALIDATION_FAILED", "reason": "label_too_wide", "namespaces": "ns-a"}
    err = from_response({"detail": detail}, 422)
    assert isinstance(err, LabelRefused)
    assert err.namespaces == ()


@pytest.mark.parametrize("vector", _vectors("oauth"), ids=lambda v: str(v["name"]))
def test_the_token_route_form_reads_as_its_class(vector: dict[str, Any]) -> None:
    answer = httpx.Response(vector["status"], json=vector["body"])
    assert delegation._required(answer, vector["body"]) is vector["expect"]["terminal"]
    assert delegation._link_of(vector["body"]) == vector["expect"]["consent_link"]


def _terminal() -> dict[str, Any]:
    return next(v for v in _vectors("http") if v["expect"]["terminal"])


@pytest.mark.parametrize("how", ["post", "blocking"])
async def test_a_terminal_401_is_sent_once_and_renews_no_token(monkeypatch, how: str) -> None:
    """Fails when a bot's login renews its token or resends the call after a 401 whose
    reason only the person can clear."""
    vector = _terminal()
    issued: list[str] = []

    def post(
        url: str, *, data: dict[str, str], headers: dict[str, str], timeout: float
    ) -> httpx.Response:
        issued.append(url)
        return httpx.Response(200, json={"access_token": f"t{len(issued)}", "expires_in": 3600})

    monkeypatch.setattr(machine.httpx, "post", post)
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "made-up-proof")
    bearers: list[str] = []

    def op(request: httpx.Request) -> httpx.Response:
        bearers.append(request.headers.get("authorization", ""))
        return httpx.Response(vector["status"], json=vector["body"])

    login = machine.MachineLogin("https://loom.example", "deploy")
    if how == "blocking":

        def get() -> httpx.Response:
            with httpx.Client(
                base_url="https://loom.example", transport=httpx.MockTransport(op)
            ) as c:
                return c.get("/v1/ping", auth=login)

        assert (await asyncio.to_thread(get)).status_code == 401
    else:
        import loom.transport as tmod

        t = tmod.Transport("https://loom.example", auth=login)
        t._client._transport = httpx.MockTransport(op)
        try:
            with pytest.raises(DelegationRequired) as refused:
                await t.post("/v1/memory.set", {"key": "k", "value": "v"})
        finally:
            await t.close()
        assert refused.value.consent_link == vector["expect"]["consent_link"]
        assert vector["expect"]["consent_link"] not in str(refused.value)
    assert bearers == ["Bearer t1"]
    assert len(issued) == 1


async def test_a_terminal_401_is_not_resent_by_a_policy_that_lists_401() -> None:
    """Fails when a retry policy that lists 401 resends a call refused for a consent only
    the person can give."""
    import loom.transport as tmod

    vector = _terminal()
    sent: list[str] = []

    def op(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(vector["status"], json=vector["body"])

    retry = {"max_attempts": 3, "backoff_s": 0.0, "statuses": {401}}
    t = tmod.Transport("https://loom.example", api_key="k", retry=retry)
    t._client._transport = httpx.MockTransport(op)
    try:
        with pytest.raises(DelegationRequired):
            await t.post("/v1/memory.get", {"memory_key": "k"})
    finally:
        await t.close()
    assert sent == ["/v1/memory.get"]
