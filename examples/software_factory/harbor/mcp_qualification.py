"""Qualify each Loom attempt's plugin connection with a separate setup credential."""

from __future__ import annotations

import hashlib
import json
import re

from examples.software_factory.factory.model import digest

from .native_environment import plugin_endpoint, plugin_mode
from .scopes import frozen_json

STARTUP_COUNTS = (
    "loom_mcp_instruction_bytes",
    "loom_mcp_catalog_bytes",
    "loom_mcp_upfront_hint_tool_count",
    "loom_mcp_upfront_hint_descriptor_bytes",
)


def _json_bytes(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


# A remote on github.com whose path is the owner and the name, which the plugin names to
# `code.repos` with its host (`GITHUB_REMOTE` in its lib/repo-scope.mjs).
GITHUB_REMOTE = re.compile(
    r"^(?:(?:https?|ssh|git|git\+ssh)://(?:[^@/]+@)?(?:ssh\.|www\.)?github\.com(?::\d+)?/"
    r"|(?:[^@/:]+@)?(?:ssh\.|www\.)?github\.com:)[^/:]+/[^/]+/*$",
    re.I,
)


def repo_slug(repo):
    """Lower-case `owner/name` of a remote or a `code.repos` entry, as the plugin
    compares them (`nameSlug` in its lib/repo-scope.mjs)."""
    parts = [
        part for part in re.split("[:/]", repo.strip().rstrip("/").removesuffix(".git")) if part
    ]
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else ""


def plugin_scope(client, url, token, origin):
    """The code scope the plugin finds for a checkout whose origin is `origin`: it asks
    `code.repos` for that repository (`statedCandidate`) and, when the checkout's branch
    names no entry (the factory's is detached), takes a readable entry of it."""
    slug = repo_slug(origin)
    response = client.post(
        url.rstrip("/") + "/v1/code.repos",
        headers={"Authorization": "Bearer " + token, "Connection": "close"},
        json={"repos": ["github.com/" + slug if GITHUB_REMOTE.match(origin.strip()) else slug]},
    )
    response.raise_for_status()
    wire = response.json()
    rows = [
        row
        for row in wire.get("data", wire)["repos"]
        if row.get("readable") is not False and repo_slug(row.get("repo") or "") == slug
    ]
    if len(rows) != 1:
        raise PermissionError("The plugin would not find exactly one code scope for the checkout")
    return {"org": rows[0]["org"], "code_namespace": rows[0]["namespace"]}


def qualify(client, url, token, binding, *, remote, mode):
    """Connect as the plugin does for an attempt on plane `mode` from a checkout of
    `remote` (its URL and repository tag): its endpoint, the code scope it finds and the
    headers its helper sends for the connection, less the session's conversation and run
    ids, which label calls and change nothing listed; check the code tools serve the
    frozen source. `Connection: close` is the setup client's own."""
    origin, repo = remote
    scope = plugin_scope(client, url, token, origin)
    if scope != {key: binding[key] for key in ("org", "code_namespace")}:
        raise PermissionError("The plugin would find another code scope than the attempt's")
    endpoint = plugin_endpoint(url, mode)
    headers = {
        "Authorization": "Bearer " + token,
        "X-Loom-Code-Scope": scope["org"] + "/" + scope["code_namespace"],
        "X-Loom-Repo": repo,
        "X-Loom-Client": "claude-code",
        "X-Loom-Tool-Loading": "on-demand",
        "X-Loom-Call-Origin": "tool",
        "X-Loom-Caller-Type": "agent",
        "Accept": "application/json, text/event-stream",
        "Connection": "close",
    }

    def request(identifier, method, params):
        response = client.post(
            endpoint,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": identifier,
                "method": method,
                "params": params,
            },
        )
        response.raise_for_status()
        if response.headers.get("mcp-session-id"):
            headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        wire = response.json()
        if wire.get("error") or wire.get("id") != identifier:
            raise PermissionError("Native MCP qualification refused " + method)
        return wire["result"]

    try:
        initialized = request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "evaluation-qualification", "version": "1"},
            },
        )
        headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
        response = client.post(
            endpoint,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            },
        )
        response.raise_for_status()
        tools = request(2, "tools/list", {})["tools"]
        names = {tool["name"] for tool in tools}
        required = {"loom_code_search", "loom_code_grep", "loom_code_symbol"}
        if not required <= names:
            raise PermissionError("Native coding tools are not advertised")
        result = request(
            3, "tools/call", {"name": "loom_code_grep", "arguments": {"pattern": "class Blueprint"}}
        )
        if result.get("isError") or "src/flask/blueprints.py" not in json.dumps(result):
            raise PermissionError("Native MCP code scope did not resolve the frozen repository")
        instructions = initialized.get("instructions", "")
        instruction_bytes = instructions.encode("utf-8")
        loading = {
            tool["name"]: bool(tool.get("_meta", {}).get("anthropic/alwaysLoad")) for tool in tools
        }
        return {
            "qualified": True,
            "plane": mode or "both",
            "instructions_sha256": hashlib.sha256(instruction_bytes).hexdigest(),
            "instructions_chars": len(instructions),
            "loom_mcp_instruction_bytes": len(instruction_bytes),
            "loom_mcp_catalog_bytes": _json_bytes(tools),
            "loom_mcp_upfront_hint_tool_count": sum(loading.values()),
            "loom_mcp_upfront_hint_descriptor_bytes": sum(
                _json_bytes(tool) for tool in tools if loading[tool["name"]]
            ),
            "code_routes_named": sorted(name for name in required if name in instructions),
            "code_scope": {
                key: binding.get(key) for key in ("org", "code_namespace", "memory_namespace")
            },
            "tool_names": sorted(names),
            "upfront_tool_names": sorted(name for name, eager in loading.items() if eager),
            "tool_loading_sha256": digest(loading),
            "tools_sha256": digest(tools),
            "provider_generation": False,
            "solver_credentials_used": False,
        }
    finally:
        if "Mcp-Session-Id" in headers:
            client.delete(endpoint, headers=headers).raise_for_status()


def qualified_catalog(receipts):
    """Confirm one catalog per plugin plane across the Loom attempts."""
    catalogs = {}
    for row in receipts.values():
        catalogs.setdefault(row["plane"], set()).add(row["tools_sha256"])
    if any(len(found) != 1 for found in catalogs.values()):
        raise PermissionError("Loom attempts on one plane were offered different catalogs")
    return {
        "schema_profile": "plugin",
        "tool_catalog_sha256": {plane: found.pop() for plane, found in sorted(catalogs.items())},
    }


def verify_catalog(protocol):
    """Return the frozen per-attempt receipts after checking catalog identity."""
    execution = protocol.get("loom_mcp")
    public = protocol.get("public_reproduction", {}).get("loom_mcp")
    path = protocol.get("mcp_qualification_file")
    if execution is None and public is None and path is None:
        return {}
    if not path:
        raise PermissionError("Loom MCP catalog qualification is missing")
    receipt = frozen_json(path, protocol["public_inputs"].get(path))
    expected = {
        str(slot["order"]): plugin_mode(slot) or "both"
        for slot in protocol["schedule"]
        if slot["mode"] != "baseline"
    }
    if {order: row["plane"] for order, row in receipt["attempts"].items()} != expected:
        raise PermissionError("Loom MCP qualification does not cover every Loom attempt's plane")
    catalog = qualified_catalog(receipt["attempts"])
    if catalog != execution or catalog != public:
        raise PermissionError("Loom MCP profile differs from the qualified catalog")
    return receipt["attempts"]
