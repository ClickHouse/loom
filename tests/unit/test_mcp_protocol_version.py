"""The transport negotiates the protocol revision, answers discovery and serves the
revisions `mcp_protocol_versions` names.

`initialize` echoes a session-based revision this transport serves and answers the
latest otherwise, or 400 when none is served; `server/discover` lists the served
revisions with the server's capabilities and identity; an unserved
`MCP-Protocol-Version` header is HTTP 400 with `UnsupportedProtocolVersionError`
(-32022) naming the served list; the setting narrows that list live and is refused at
write outside the built revisions; the list results carry `ttlMs` / `cacheScope`; the
listing order is stable.

Hermetic: the primer render is stubbed; the endpoint runs in-process.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

import server.transport.mcp as mcp
from server.core import mcp_revisions, settings_overrides
from server.core.errors import ValidationError
from server.core.mcp_revisions import BUILT_PROTOCOL_VERSIONS
from server.settings import settings
from server.transport import mcp_config, mcp_primer
from server.transport.mcp_config import (
    UNSUPPORTED_PROTOCOL_VERSION,
    negotiate_protocol_version,
    protocol_version_supported,
    requested_meta_version,
    served_legacy_versions,
    served_versions,
    warn_if_narrowed_past_clients,
)
from tests.unit._mcp_request import handle_request

META = "io.modelcontextprotocol/protocolVersion"
MODERN = "2026-07-28"


async def _no_primer(
    auth: Any,
    toolset: str | None = None,
    *,
    schema_profile: str | None = None,
    client_name: str | None = None,
    code_line: str = "",
    connection: str = "",
) -> str:
    return ""


@pytest.fixture()
def _client(monkeypatch: pytest.MonkeyPatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(settings, "identity_provider", "single-user")

    async def _instr(
        auth: Any,
        toolset: str | None = None,
        *,
        schema_profile: str | None = None,
        client_name: str | None = None,
        code_line: str = "",
        connection: str = "",
    ) -> str:
        return "PRIMER"

    monkeypatch.setattr(mcp, "_initialize_instructions", _instr)
    app = FastAPI()
    mcp.attach(app)
    return TestClient(app)


def _rpc(method: str, params: dict[str, Any] | None = None, rid: Any = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}


def _modern(client: Any, method: str, version: str = MODERN, rid: Any = 1) -> Any:
    meta = {META: version, "io.modelcontextprotocol/clientCapabilities": {}}
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    return client.post("/mcp", json=_rpc(method, {"_meta": meta}, rid), headers=headers)


# ---- pure helpers ----


def test_the_built_revisions_are_latest_first_and_the_stateless_one_is_served() -> None:
    assert BUILT_PROTOCOL_VERSIONS[0] == MODERN
    assert list(BUILT_PROTOCOL_VERSIONS) == sorted(BUILT_PROTOCOL_VERSIONS, reverse=True)
    assert served_versions() == BUILT_PROTOCOL_VERSIONS
    assert served_legacy_versions()[0] == "2025-11-25"
    assert protocol_version_supported(MODERN, modern=True)
    assert protocol_version_supported("2025-06-18", modern=False)
    assert not protocol_version_supported(MODERN, modern=False)
    assert not protocol_version_supported("2025-06-18", modern=True)
    assert not protocol_version_supported(None, modern=False)
    assert not protocol_version_supported(20251125, modern=False)


def test_negotiate_echoes_a_served_session_revision_and_answers_the_latest_otherwise() -> None:
    assert negotiate_protocol_version("2025-06-18") == "2025-06-18"
    assert negotiate_protocol_version("2024-11-05") == "2024-11-05"
    assert negotiate_protocol_version(MODERN) == "2025-11-25"
    assert negotiate_protocol_version("1.0.0") == "2025-11-25"
    assert negotiate_protocol_version(None) == "2025-11-25"


def test_requested_meta_version_reads_only_the_documented_key() -> None:
    assert requested_meta_version(_rpc("tools/list", {"_meta": {META: MODERN}})) == MODERN
    assert requested_meta_version(_rpc("tools/list")) is None
    assert requested_meta_version(_rpc("tools/list", {"_meta": {META: 7}})) is None
    assert requested_meta_version(_rpc("tools/list", {"_meta": "x"})) is None
    assert requested_meta_version(["not", "a", "dict"]) is None


# ---- the setting ----


def test_the_empty_setting_serves_a_revision_added_to_the_built_tuple(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    settings_override(mcp_protocol_versions="")
    grown = ("2099-01-01", *BUILT_PROTOCOL_VERSIONS)
    monkeypatch.setattr(mcp_revisions, "BUILT_PROTOCOL_VERSIONS", grown)
    assert served_versions() == grown
    assert negotiate_protocol_version("2099-01-01") == "2099-01-01"


def test_a_narrowed_setting_serves_its_revisions_in_built_order(settings_override: Any) -> None:
    settings_override(mcp_protocol_versions=" 2024-11-05 ,2026-07-28")
    assert served_versions() == (MODERN, "2024-11-05")
    assert served_legacy_versions() == ("2024-11-05",)
    assert negotiate_protocol_version("2025-11-25") == "2024-11-05"
    settings_override(mcp_protocol_versions=MODERN)
    assert negotiate_protocol_version("2025-11-25") is None


@pytest.mark.parametrize(
    "value", ["2099-01-01", "2025-11-25,", " , ", "2025-11-25,2025-11-25", "  "]
)
def test_a_value_outside_the_built_revisions_is_refused_at_write(value: str) -> None:
    with pytest.raises(ValidationError) as refused:
        settings_overrides.check("mcp_protocol_versions", value)
    assert all(v in str(refused.value) for v in BUILT_PROTOCOL_VERSIONS)


@pytest.mark.parametrize("value", ["", MODERN, "2026-07-28,2025-11-25", "2024-11-05"])
def test_a_subset_of_the_built_revisions_is_accepted(value: str) -> None:
    assert settings_overrides.check("mcp_protocol_versions", value) == value


def test_a_narrowed_list_without_the_widely_spoken_revision_warns_once_per_changed_value(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    caplog.set_level(logging.WARNING, logger=mcp_config.log.name)
    monkeypatch.setattr(mcp_config, "_last_narrowed", None)
    for value in ("", "2026-07-28,2025-11-25"):
        settings_override(mcp_protocol_versions=value)
        warn_if_narrowed_past_clients()
    assert not caplog.records
    settings_override(mcp_protocol_versions=MODERN)
    warn_if_narrowed_past_clients()
    warn_if_narrowed_past_clients()
    (record,) = caplog.records
    assert "mcp_protocol_versions" in record.getMessage()
    assert "plugins" in record.getMessage() and "SDK toolset helper" in record.getMessage()
    # Served again, then narrowed again: the next narrowing warns anew.
    for value in ("", MODERN):
        settings_override(mcp_protocol_versions=value)
        warn_if_narrowed_past_clients()
    assert len(caplog.records) == 2
    # Narrowed to another value and back, each change warns.
    for value in ("2025-06-18", "2025-06-18", MODERN):
        settings_override(mcp_protocol_versions=value)
        warn_if_narrowed_past_clients()
    warned = [r.getMessage() for r in caplog.records[2:]]
    assert len(warned) == 2, warned
    assert "='2025-06-18'" in warned[0] and f"='{MODERN}'" in warned[1], warned


def test_the_attached_transport_checks_the_served_revisions_at_every_adopt() -> None:
    from fastapi import FastAPI

    from server.transport import mcp as mcp_transport

    mcp_transport.attach(FastAPI())
    mcp_transport.attach(FastAPI())
    hooks = settings_overrides._adopt_hooks
    assert hooks.count(warn_if_narrowed_past_clients) == 1


def test_narrowed_to_the_stateless_revision_a_session_initialize_is_refused(
    _client: Any, settings_override: Any
) -> None:
    settings_override(mcp_protocol_versions=MODERN)
    resp = _client.post("/mcp", json=_rpc("initialize", {"protocolVersion": "2025-11-25"}))
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert err["data"]["supported"] == [MODERN]
    assert "Mcp-Session-Id" not in resp.headers  # the refused handshake opens nothing
    assert _modern(_client, "tools/list").status_code == 200


def test_narrowed_to_a_session_revision_a_stateless_request_is_refused(
    _client: Any, settings_override: Any
) -> None:
    settings_override(mcp_protocol_versions="2025-11-25")
    resp = _modern(_client, "tools/list", rid="m-1")
    assert resp.status_code == 400
    assert resp.json()["id"] == "m-1"
    assert resp.json()["error"]["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert resp.json()["error"]["data"]["supported"] == ["2025-11-25"]


def test_the_server_card_lists_the_served_revisions(settings_override: Any) -> None:
    from server.transport.mcp_server_card import server_card

    settings_override(mcp_protocol_versions="2025-11-25,2026-07-28")
    (remote,) = server_card("https://loom.example.com/mcp")["remotes"]
    assert remote["supportedProtocolVersions"] == [MODERN, "2025-11-25"]


# ---- initialize ----


def test_initialize_echoes_the_clients_version_when_served(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_primer)
    for v in served_legacy_versions():
        resp = asyncio.run(handle_request(_rpc("initialize", {"protocolVersion": v}), auth=None))
        assert resp["result"]["protocolVersion"] == v, v


def test_initialize_answers_the_latest_served_version_to_an_unknown_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_primer)
    for v in (MODERN, "1.0.0", None):
        params: dict[str, Any] = {} if v is None else {"protocolVersion": v}
        resp = asyncio.run(handle_request(_rpc("initialize", params), auth=None))
        assert resp["result"]["protocolVersion"] == "2025-11-25", v


# ---- server/discover ----


def test_discover_lists_served_versions_capabilities_identity_and_instructions(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    async def _instr(
        auth: Any,
        toolset: str | None = None,
        *,
        schema_profile: str | None = None,
        client_name: str | None = None,
        code_line: str = "",
        connection: str = "",
    ) -> str:
        return "SESSION-START-PRIMER"

    monkeypatch.setattr(mcp, "_initialize_instructions", _instr)
    resp = asyncio.run(handle_request(_rpc("server/discover"), auth=None))
    r = resp["result"]
    assert r["resultType"] == "complete"
    assert r["supportedVersions"] == list(BUILT_PROTOCOL_VERSIONS)
    assert set(r["capabilities"]) == {"tools", "prompts", "resources"}
    assert r["_meta"]["io.modelcontextprotocol/serverInfo"] == mcp.SERVER_INFO
    assert r["instructions"] == "SESSION-START-PRIMER"
    assert r["cacheScope"] == "private" and r["ttlMs"] > 0
    settings_override(mcp_protocol_versions="2025-06-18")
    again = asyncio.run(handle_request(_rpc("server/discover"), auth=None))
    assert again["result"]["supportedVersions"] == ["2025-06-18"]


@pytest.mark.parametrize("version", ["v999.0.0", "2099-01-01", "2025-11-25"])
def test_discover_refuses_an_unserved_stateless_version_and_names_the_retry_versions(
    _client: Any, version: str
) -> None:
    resp = _modern(_client, "server/discover", version=version)
    assert resp.status_code == 400
    error = resp.json()["error"]
    assert error["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert error["data"] == {"supported": list(served_versions()), "requested": version}


def test_discover_still_lists_the_served_versions_when_the_primer_fails(
    _client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(
        auth: Any,
        toolset: str | None = None,
        *,
        schema_profile: str | None = None,
        client_name: str | None = None,
        code_line: str = "",
        connection: str = "",
    ) -> str:
        raise RuntimeError("CH down")

    monkeypatch.setattr(mcp, "_initialize_instructions", _boom)
    resp = _modern(_client, "server/discover")
    assert resp.status_code == 200 and "error" not in resp.json()
    assert "instructions" not in resp.json()["result"]  # render failure is non-fatal
    assert resp.json()["result"]["supportedVersions"][0] == MODERN


# ---- MCP-Protocol-Version header on a session request ----


def test_unserved_header_version_is_http_400_with_the_modern_error(_client: Any) -> None:
    """A session request, or a batch, whose header names a revision this endpoint does
    not serve with a session; a batch naming the stateless one is such a request."""
    single = _rpc("ping", rid=9)
    for body, header in ((single, "2099-01-01"), ([single], "2099-01-01"), ([single], MODERN)):
        resp = _client.post("/mcp", json=body, headers={"MCP-Protocol-Version": header})
        assert resp.status_code == 400
        assert resp.json()["id"] == 9
        assert resp.json()["error"]["code"] == -32022
        assert resp.json()["error"]["data"]["supported"] == list(served_versions())


def test_served_or_absent_header_version_is_served(_client: Any) -> None:
    ok = _client.post("/mcp", json=_rpc("ping"), headers={"MCP-Protocol-Version": "2025-06-18"})
    assert ok.status_code == 200 and ok.json()["result"] == {}
    absent = _client.post("/mcp", json=_rpc("ping"))
    assert absent.status_code == 200 and absent.json()["result"] == {}


@pytest.mark.parametrize("served", ["2025-03-26", "2024-11-05", "2025-11-25,2024-11-05"])
def test_an_absent_header_is_served_while_a_revision_before_the_header_is(
    _client: Any, settings_override: Any, served: str
) -> None:
    settings_override(mcp_protocol_versions=served)
    absent = _client.post("/mcp", json=_rpc("ping"))
    assert absent.status_code == 200 and absent.json()["result"] == {}


def test_an_absent_header_is_refused_once_no_revision_before_the_header_is_served(
    _client: Any, settings_override: Any
) -> None:
    """A running session of a removed revision that sends no header stops, as one that
    sends it does; an `initialize` still negotiates a served revision."""
    settings_override(mcp_protocol_versions="2025-11-25,2025-06-18")
    resp = _client.post("/mcp", json=_rpc("ping", rid=7))
    assert resp.status_code == 400
    assert resp.json()["id"] == 7
    err = resp.json()["error"]
    assert err["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert err["data"] == {"supported": ["2025-11-25", "2025-06-18"], "requested": "2025-03-26"}
    hello = _client.post("/mcp", json=_rpc("initialize", {"protocolVersion": "2025-03-26"}))
    assert hello.status_code == 200
    assert hello.json()["result"]["protocolVersion"] == "2025-11-25"


def test_header_check_precedes_auth_and_keeps_the_frame_id_a_string_or_number(
    _client: Any,
) -> None:
    resp = _client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"MCP-Protocol-Version": "1900-01-01"},
    )
    assert resp.status_code == 400
    rid = resp.json()["id"]
    assert isinstance(rid, (str, int)) and rid is not None


# ---- cache hints + deterministic listing ----


def test_list_results_carry_cache_hints_and_the_primer_is_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = asyncio.run(handle_request(_rpc("tools/list"), auth=None))["result"]
    prompts = asyncio.run(handle_request(_rpc("prompts/list"), auth=None))["result"]
    resources = asyncio.run(handle_request(_rpc("resources/list"), auth=None))["result"]
    for r in (tools, prompts, resources):
        assert r["cacheScope"] == "public" and r["ttlMs"] == 300_000

    async def _primer(auth: Any, **_selectors: Any) -> str:
        return "PRIMER"

    monkeypatch.setattr(mcp_primer, "_loom_primer_text", _primer)
    read = asyncio.run(
        handle_request(
            _rpc("resources/read", {"uri": mcp_config._LOOM_PRIMER_RESOURCE_URI}), auth=None
        )
    )["result"]
    assert read["cacheScope"] == "private" and read["ttlMs"] == 60_000
    assert read["contents"][0]["text"] == "PRIMER"


def test_a_listing_that_follows_the_repository_header_is_the_clients_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `coding` connection whose URL asks for the compact profile lists less once
    bound, so no shared cache keeps either answer. The listing of code tools alone
    lists no prompt and no resource. A compact profile that is only the deployment's
    default is not that listing."""
    from server.code.domain.scope import reset_code_scope, set_code_scope

    def listed(method: str, profile: str | None) -> dict[str, Any]:
        request = handle_request(_rpc(method), auth=None, toolset="coding", schema_profile=profile)
        return asyncio.run(request)["result"]

    lists = (("tools/list", "tools"), ("prompts/list", "prompts"), ("resources/list", "resources"))
    for method, key in lists:
        assert listed(method, "compact")["cacheScope"] == "private"
        assert listed(method, "compact")[key]
        assert listed(method, "standard")["cacheScope"] == "public"
    bound = set_code_scope("acme/code-repo")
    try:
        for method, key in lists:
            assert listed(method, "compact")["cacheScope"] == "private"
            assert listed(method, "standard")["cacheScope"] == "public"
            assert listed(method, "standard")[key]
        assert listed("tools/list", "compact")["tools"]
        assert listed("prompts/list", "compact")["prompts"] == []
        assert listed("resources/list", "compact")["resources"] == []
        monkeypatch.setattr(settings, "mcp_schema_profile", "compact")
        for method, key in lists:
            assert listed(method, None)["cacheScope"] == "public"
            assert listed(method, None)[key]
        names = {tool["name"] for tool in listed("tools/list", None)["tools"]}
        assert {"loom_op", "loom_search", "loom_memory_set"} <= names
    finally:
        reset_code_scope(bound)
    # A plugin connection's `tools/list` follows its `X-Loom-Tool-Loading` header; its
    # prompts and resources follow the URL alone.
    monkeypatch.setattr(settings, "mcp_schema_profile", "standard")
    for profile in ("plugin", "plugin-code", "plugin-memory"):
        assert listed("tools/list", profile)["cacheScope"] == "private"
        assert listed("prompts/list", profile)["cacheScope"] == "public"
        assert listed("resources/list", profile)["cacheScope"] == "public"


def test_tools_list_order_is_deterministic() -> None:
    a = asyncio.run(handle_request(_rpc("tools/list"), auth=None))["result"]["tools"]
    b = asyncio.run(handle_request(_rpc("tools/list"), auth=None))["result"]["tools"]
    assert [t["name"] for t in a] == [t["name"] for t in b]
    assert len(a) == len({t["name"] for t in a})
