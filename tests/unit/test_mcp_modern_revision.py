"""`/mcp` serves the stateless 2026-07-28 revision beside the session-based ones, on the
same tools.

A request's era is read from that request alone. A stateless request names its revision,
client and capabilities in its own `_meta`, its standard headers repeat what its body
says, and it opens no session; the session methods are unknown to it. Its listings and
tool results are the session's, its ledger rows name the client its `_meta` names and the
run it declares, and a resource that is not there answers in its revision's code.

Hermetic: the primer render is stubbed and the probe ops run behind the real endpoint.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel

import server.transport.mcp as mcp
from server.observability.run_context import claimed_run, current_ledger_run
from server.settings import settings
from server.transport import mcp_call, mcp_modern
from server.transport.mcp_config import (
    HEADER_MISMATCH,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    RESOURCE_NOT_FOUND,
    SERVER_INFO,
    UNSUPPORTED_PROTOCOL_VERSION,
    served_versions,
)
from server.transport.mcp_identity import _client_name_to_agent, modern_client_of
from server.transport.mcp_modern import header_refusal, is_modern, request_revision
from server.transport.request_scope import HTTPApplication
from tests.unit.nesting_transports import IDENT, probe, tool, wire

MODERN = "2026-07-28"
VERSION = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
CLIENT = "io.modelcontextprotocol/clientInfo"
SERVER = "io.modelcontextprotocol/serverInfo"
ACME = {"name": "Acme Agent", "version": "1.2.0"}
RUN = "run-acme-1"


def _meta(client: dict[str, Any] | None = ACME, **extra: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {VERSION: MODERN, CAPABILITIES: {}, **extra}
    return meta if client is None else {**meta, CLIENT: client}


def _rpc(method: str, params: dict[str, Any] | None = None, rid: Any = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}


def _headers(method: str, params: dict[str, Any] | None = None) -> dict[str, str]:
    """The standard headers that repeat a stateless request's body."""
    headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    named = (params or {}).get("uri" if method == "resources/read" else "name")
    if method in ("tools/call", "prompts/get", "resources/read") and isinstance(named, str):
        headers["Mcp-Name"] = named
    return headers


def _stateless(
    client: TestClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    meta: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    rid: Any = 1,
) -> Any:
    """`POST /mcp` with a stateless request: `_meta` and the matching headers, each
    replaced where the case says."""
    body = _rpc(method, {**(params or {}), "_meta": _meta() if meta is None else meta}, rid)
    sent = _headers(method, params) if headers is None else headers
    return client.post("/mcp", json=body, headers=sent)


async def _no_primer(*_a: Any, **_k: Any) -> str:
    return ""


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_primer)
    app = HTTPApplication()
    mcp.attach(app)
    return TestClient(app)


# ---------------------------------------------------------------- the era


def test_the_era_is_read_from_the_request_alone() -> None:
    named = _rpc("tools/list", {"_meta": _meta()})
    bare = _rpc("tools/list")
    assert is_modern(named, None)
    assert is_modern(bare, MODERN) and is_modern(bare, f" {MODERN}\t")
    assert not is_modern(bare, "2025-11-25") and not is_modern(bare, None)
    assert not is_modern([named], MODERN)


def test_the_revision_a_request_speaks_is_a_built_one_or_other() -> None:
    initialize = _rpc("initialize", {"protocolVersion": "2025-06-18"})
    assert request_revision(_rpc("tools/list", {"_meta": _meta()}), None, modern=True) == MODERN
    assert request_revision(_rpc("tools/list"), "2025-11-25", modern=False) == "2025-11-25"
    assert request_revision(initialize, None, modern=False) == "2025-06-18"
    assert request_revision(_rpc("tools/list"), None, modern=False) == "2025-03-26"
    assert request_revision(_rpc("tools/list"), "2099-01-01", modern=False) == "other"


def test_a_stateless_client_is_named_by_its_own_meta() -> None:
    def named(info: Any) -> tuple[str, str]:
        return modern_client_of(_rpc("tools/list", {"_meta": _meta(info)}))

    assert named(ACME) == ("Acme Agent", "1.2.0")
    assert named(None) == ("unknown", "")
    assert named({"name": "  ", "version": "1.0"}) == ("unknown", "1.0")
    assert named({"name": "Acme Agent", "version": "1.0\n"}) == ("Acme Agent", "")
    assert named({"name": "Acme Agent", "version": "v" * 100}) == ("Acme Agent", "v" * 64)


@pytest.mark.parametrize("method", ["initialize", "ping", "logging/setLevel"])
def test_a_session_method_is_unknown_to_a_stateless_request(client: Any, method: str) -> None:
    answer = _stateless(client, method)
    assert answer.status_code == 404
    assert answer.json()["error"]["code"] == METHOD_NOT_FOUND


def test_an_initialized_notification_is_accepted_and_ignored_as_every_notification(
    client: Any,
) -> None:
    method = "notifications/initialized"
    body = {"jsonrpc": "2.0", "method": method, "params": {"_meta": _meta()}}
    answer = client.post("/mcp", json=body, headers=_headers(method))
    assert answer.status_code == 202 and answer.content == b""


def test_a_session_ping_is_still_answered(client: Any) -> None:
    answer = client.post("/mcp", json=_rpc("ping"))
    assert answer.status_code == 200 and answer.json()["result"] == {}


# ---------------------------------------------------------------- the checks


def test_a_meta_that_names_no_revision_or_capabilities_is_invalid_params(client: Any) -> None:
    for meta in ({VERSION: MODERN}, {CAPABILITIES: {}}, {VERSION: MODERN, CAPABILITIES: []}):
        answer = _stateless(client, "tools/list", meta=meta)
        assert answer.status_code == 400
        assert answer.json()["error"]["code"] == INVALID_PARAMS
    bare = client.post("/mcp", json=_rpc("tools/list"), headers=_headers("tools/list"))
    assert bare.status_code == 400 and bare.json()["error"]["code"] == INVALID_PARAMS


def _b64(value: str) -> str:
    return "=?base64?" + base64.b64encode(value.encode()).decode() + "?="


@pytest.mark.parametrize(
    "replaced, what",
    [
        ({"MCP-Protocol-Version": None}, "MCP-Protocol-Version is missing"),
        ({"MCP-Protocol-Version": "2025-11-25"}, "MCP-Protocol-Version does not match"),
        ({"Mcp-Method": None}, "Mcp-Method is missing"),
        ({"Mcp-Method": "tools/list"}, "Mcp-Method does not match"),
        ({"Mcp-Name": None}, "Mcp-Name is missing"),
        ({"Mcp-Name": "loom_other"}, "Mcp-Name does not match"),
        ({"Mcp-Name": "=?base64?not base64!?="}, "Mcp-Name is not valid Base64"),
        ({"Mcp-Name": _b64("loom_other")}, "Mcp-Name does not match"),
    ],
)
def test_a_standard_header_that_differs_from_the_body_is_refused(
    client: Any, replaced: dict[str, str | None], what: str
) -> None:
    params = {"name": "loom_op", "arguments": {"op": "help"}}
    headers = {
        k: v for k, v in {**_headers("tools/call", params), **replaced}.items() if v is not None
    }
    answer = _stateless(client, "tools/call", params, headers=headers, rid="h-1")
    assert answer.status_code == 400
    assert answer.json()["id"] == "h-1"
    error = answer.json()["error"]
    assert error["code"] == HEADER_MISMATCH
    assert error["message"].startswith(f"Header mismatch: {what}")


@pytest.mark.parametrize("method", [["tools/list"], {"name": "tools/list"}])
def test_a_method_that_is_no_string_is_a_header_mismatch(client: Any, method: Any) -> None:
    body = {"jsonrpc": "2.0", "id": "h-2", "method": method, "params": {"_meta": _meta()}}
    answer = client.post("/mcp", json=body, headers=_headers("tools/list"))
    assert answer.status_code == 400
    error = answer.json()["error"]
    assert error["code"] == HEADER_MISMATCH
    assert error["message"].startswith("Header mismatch: Mcp-Method does not match")


def test_a_header_outside_visible_ascii_is_malformed() -> None:
    request = _rpc("prompts/get", {"name": "acme", "_meta": _meta()})
    headers = {**_headers("prompts/get", {"name": "acme"})}
    for value in ("ac\x01me", "acmé"):
        refused = header_refusal(request, {**headers, "Mcp-Name": value})
        assert refused is not None
        assert refused["error"]["message"].endswith("outside visible ASCII")
    assert header_refusal(request, {**headers, "Mcp-Name": " acme\t"}) is None


@pytest.mark.parametrize(
    ("method", "logged"),
    [
        ("tools/call", "tools/call"),
        ("tools/list", "tools/list"),
        ("server/discover", "server/discover"),
        ("subscriptions/listen", "subscriptions/listen"),
        ("logging/setLevel", "stateless"),
        ("acme/secret", "stateless"),
        (["tools/list"], "stateless"),
    ],
)
def test_a_refusal_logs_a_method_the_endpoint_serves_and_no_other_text(
    caplog: pytest.LogCaptureFixture, method: Any, logged: str
) -> None:
    caplog.set_level(logging.INFO, logger=mcp_modern.log.name)
    request = {**_rpc("tools/list", {"_meta": _meta()}), "method": method}
    assert header_refusal(request, {"MCP-Protocol-Version": MODERN}) is not None
    (record,) = caplog.records
    assert record.getMessage() == f"mcp: refused a {logged} request: Mcp-Method is missing"


def test_only_a_named_call_repeats_a_body_field_in_mcp_name() -> None:
    request = _rpc("tools/list", {"": "acme", "name": "acme", "_meta": _meta()})
    assert header_refusal(request, _headers("tools/list")) is None


def test_a_base64_name_that_decodes_to_the_body_passes(client: Any) -> None:
    uri = "loom://nope/ünïcode"
    params = {"uri": uri}
    headers = {**_headers("resources/read", params), "Mcp-Name": _b64(uri)}
    answer = _stateless(client, "resources/read", params, headers=headers)
    assert answer.json()["error"]["code"] == INVALID_PARAMS  # past the check: not found
    assert answer.json()["error"]["data"] == {"uri": uri}


def test_a_revision_this_endpoint_does_not_serve_statelessly_is_refused(client: Any) -> None:
    for version in ("2099-01-01", "2025-11-25"):
        meta = {**_meta(), VERSION: version}
        headers = {**_headers("tools/list"), "MCP-Protocol-Version": version}
        answer = _stateless(client, "tools/list", meta=meta, headers=headers)
        assert answer.status_code == 400
        error = answer.json()["error"]
        assert error["code"] == UNSUPPORTED_PROTOCOL_VERSION
        assert error["data"] == {"supported": list(served_versions()), "requested": version}


def test_a_stateless_request_opens_no_session(client: Any) -> None:
    sent = {**_headers("tools/list"), "Mcp-Session-Id": "s-acme"}
    for answer in (
        _stateless(client, "tools/list", headers=sent),
        _stateless(client, "tools/list", headers={**sent, "Mcp-Method": "ping"}),
    ):
        assert "Mcp-Session-Id" not in answer.headers
    legacy = client.post("/mcp", json=_rpc("ping"), headers={"Mcp-Session-Id": "s-acme"})
    assert legacy.headers["Mcp-Session-Id"] == "s-acme"


def test_a_stateless_request_inside_a_batch_is_sent_alone(client: Any) -> None:
    batch = [_rpc("tools/list", {"_meta": _meta()}, rid=1), _rpc("ping", rid=2)]
    first, second = client.post("/mcp", json=batch).json()
    assert first["error"]["code"] == INVALID_REQUEST
    assert second["result"] == {}


# ---------------------------------------------------------------- the answers


def test_a_stateless_result_is_complete_and_names_the_server(client: Any) -> None:
    answer = _stateless(client, "tools/list")
    assert answer.status_code == 200
    result = answer.json()["result"]
    assert result["resultType"] == "complete"
    assert result["_meta"][SERVER] == SERVER_INFO


def test_discover_on_the_stateless_revision_lists_the_setting_and_changing_lists(
    client: Any, settings_override: Any
) -> None:
    settings_override(mcp_protocol_versions="2026-07-28,2025-11-25")
    result = _stateless(client, "server/discover").json()["result"]
    assert result["supportedVersions"] == [MODERN, "2025-11-25"]
    assert all(declared == {"listChanged": True} for declared in result["capabilities"].values())


@pytest.mark.parametrize(
    "method, key",
    [("tools/list", "tools"), ("prompts/list", "prompts"), ("resources/list", "resources")],
)
def test_a_listing_is_the_same_on_either_era(client: Any, method: str, key: str) -> None:
    legacy = client.post("/mcp", json=_rpc(method)).json()["result"]
    modern = _stateless(client, method).json()["result"]
    assert json.dumps(modern[key]) == json.dumps(legacy[key])
    assert (modern["ttlMs"], modern["cacheScope"]) == (legacy["ttlMs"], legacy["cacheScope"])


def test_a_missing_resource_answers_in_its_revisions_code(client: Any) -> None:
    for uri in ("loom://nope", "skill://loom-memory/scripts/run.sh"):
        legacy = client.post("/mcp", json=_rpc("resources/read", {"uri": uri}))
        assert legacy.status_code == 200
        assert legacy.json()["error"]["code"] == RESOURCE_NOT_FOUND
        assert legacy.json()["error"]["data"] == {"uri": uri}
        modern = _stateless(client, "resources/read", {"uri": uri})
        assert modern.status_code == 400
        assert modern.json()["error"]["code"] == INVALID_PARAMS
        assert modern.json()["error"]["data"] == {"uri": uri}


# ---------------------------------------------------------------- a call on either era


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Out(BaseModel):
    ran: bool = True
    text: str = ""


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A probe op behind `/mcp` on the request's owner bag, with its ledger rows and the
    runs each call saw bound."""
    rows: list[Any] = []
    runs: list[tuple[str, str]] = []

    async def _run(inp: Any) -> _Out:
        runs.append((claimed_run(), current_ledger_run()))
        return _Out(text=inp.text)

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {**IDENT, "agent": _client_name_to_agent(client_name)}

    op = probe("test.modern_write", _In, _Out, _run)
    wire(monkeypatch, [op], rows)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_primer)
    monkeypatch.setattr(mcp, "_initialize_refusal", lambda *_a: None)
    app = HTTPApplication()
    mcp.attach(app)
    return {"client": TestClient(app), "tool": tool(op), "rows": rows, "runs": runs}


_BEARER = {"Authorization": "Bearer alice"}


def _call_params(env: dict[str, Any], text: str = "hello") -> dict[str, Any]:
    arguments = {"org": IDENT["org"], "namespace": IDENT["namespace"], "text": text}
    return {"name": env["tool"], "arguments": arguments}


def _stateless_call(
    env: dict[str, Any], meta: dict[str, Any] | None = None, **headers: str
) -> dict[str, Any]:
    params = _call_params(env)
    sent = {**_headers("tools/call", params), **_BEARER, **headers}
    answer = _stateless(env["client"], "tools/call", params, meta=meta, headers=sent)
    assert answer.status_code == 200, answer.text
    return answer.json()["result"]  # type: ignore[no-any-return]


def test_a_tool_call_answers_the_same_on_either_era(env: dict[str, Any]) -> None:
    legacy = env["client"].post("/mcp", json=_rpc("tools/call", _call_params(env)), headers=_BEARER)
    session = legacy.json()["result"]
    stateless = _stateless_call(env)
    assert stateless["content"] == session["content"]
    assert stateless["structuredContent"] == session["structuredContent"]
    assert stateless["resultType"] == "complete" and "resultType" not in session


def test_a_stateless_call_is_filed_under_the_client_its_meta_names(env: dict[str, Any]) -> None:
    _stateless_call(env)
    _stateless_call(env, meta=_meta(client=None))
    named, unnamed = env["rows"]
    assert (named.agent, unnamed.agent) == ("acme-agent", "unknown")
    assert named.args["mcp_revision"] == MODERN
    assert named.args["mcp_client_version"] == "1.2.0"
    assert "mcp_client_version" not in unnamed.args


def test_a_session_call_keeps_the_client_its_initialize_named(env: dict[str, Any]) -> None:
    opened = env["client"].post(
        "/mcp",
        json=_rpc("initialize", {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Acme"}}),
        headers=_BEARER,
    )
    session = {**_BEARER, "Mcp-Session-Id": opened.headers["Mcp-Session-Id"]}
    session["MCP-Protocol-Version"] = "2025-11-25"
    env["client"].post("/mcp", json=_rpc("tools/call", _call_params(env)), headers=session)
    (row,) = [r for r in env["rows"] if r.operation == "test.modern_write"]
    assert row.agent == "acme"
    assert row.args["mcp_revision"] == "2025-11-25"
    assert "mcp_client_version" not in row.args


@pytest.mark.parametrize(
    "meta_run, header_run, bound",
    [
        (RUN, None, RUN),
        (None, "run-header", "run-header"),
        (RUN, "run-header", RUN),
        (None, None, ""),
        (7, "run-header", "run-header"),
    ],
    ids=["meta", "header", "meta-wins", "none", "not-a-string"],
)
def test_a_stateless_call_is_filed_under_the_run_it_declares(
    env: dict[str, Any], meta_run: Any, header_run: str | None, bound: str
) -> None:
    meta = _meta() if meta_run is None else _meta(loom={"run_id": meta_run})
    headers = {} if header_run is None else {"X-Loom-Run-Id": header_run}
    _stateless_call(env, meta=meta, **headers)
    assert env["runs"] == [(bound, bound)]


# ---------------------------------------------------------------- the trace


def test_a_stateless_call_links_the_trace_its_meta_names(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    parent = "00-11111111111111111111111111111111-2222222222222222-01"
    _stateless_call(env, meta=_meta(traceparent=parent))
    (root,) = [s for s in exporter.get_finished_spans() if s.attributes.get("loom.call.root")]
    assert root.parent is None
    assert [link.context.trace_id for link in root.links] == [int("1" * 32, 16)]
    assert root.attributes["langfuse.trace.metadata.loom_parent_trace_id"] == "1" * 32
    provider.shutdown()
