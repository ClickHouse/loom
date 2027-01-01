"""Loom plugin settings and credentials for isolated Harbor environments."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from .scopes import binding_for

PROXY_ENV = dict.fromkeys(
    ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"), ""
)
PLUGIN_NAME = "clickhouse-loom"
# The solver every study job names by import path (plugin_agent.FactoryClaudeCode).
FACTORY_AGENT = "examples.software_factory.harbor.plugin_agent:FactoryClaudeCode"
# The task env variable that carries a Loom attempt's `--settings` text for the plugin.
# plugin_agent.FactoryClaudeCode takes it out of the agent's env and passes it as
# `--settings`; the container's env, which Harbor starts from the task env, still holds it.
PLUGIN_SETTINGS = "FACTORY_PLUGIN_SETTINGS"


def claude_code_options(solver: dict, max_budget_usd: str | None = None) -> dict[str, str]:
    """Use the same native options for every solver attempt. With a budget, Claude Code
    ends each session once its own reported spend passes it."""
    options = {"version": solver["version"]}
    if "append_system_prompt" in solver:
        options["append_system_prompt"] = solver["append_system_prompt"]
    if max_budget_usd is not None:
        options["max_budget_usd"] = max_budget_usd
    return options


def plugin_mode(slot: dict) -> str | None:
    """The plugin's plane for a Loom attempt: `code` for a code-only arm, both planes
    (no mode) for a memory arm."""
    return None if slot["memory_enabled"] else "code"


def plugin_endpoint(url: str, mode: str | None) -> str:
    """The plugin's own MCP endpoint (its default `server_url`), on one plane with `mode`."""
    endpoint = url.rstrip("/") + "/mcp?toolset=coding&schema_profile=plugin"
    return endpoint + "&mode=" + mode if mode else endpoint


def token_variable(order: int) -> str:
    return f"LOOM_ATTEMPT_TOKEN_{order}"


def agent_settings(protocol: dict, slot: dict) -> str:
    settings = '[agent]\nuser = "agent"\n'
    if slot["mode"] == "baseline":
        settings += 'network_mode = "no-network"\n'
    else:
        hostname = urlsplit(protocol["loom_url"]).hostname
        if not hostname:
            raise ValueError("A Loom arm requires an explicit Loom hostname")
        settings += 'network_mode = "allowlist"\nallowed_hosts = ' + json.dumps([hostname]) + "\n"
    return settings


def plugin_env(protocol: dict, slot: dict) -> dict[str, str]:
    """The Loom plugin's settings for a corrections attempt. The plugin brings its own
    MCP entry, so the task declares none. No LOOM_SESSION_END_WAIT: Claude Code cuts a
    waiting SessionEnd hook off, and the detached sender is what the drain waits for."""
    if not slot["plugin"]:
        return {}
    env = loom_env(protocol, slot)
    if not slot["session_memory"]:
        env["LOOM_SESSION_MEMORY"] = "off"
    return env


def loom_env(protocol: dict, slot: dict) -> dict[str, str]:
    """The plugin's server, token, org and memory namespace for a Loom attempt of either
    study. The token stays a reference that the solver resolves from the controller's
    environment (`load_credentials`)."""
    binding = binding_for(protocol, slot)
    env = {
        "LOOM_BASE_URL": protocol["loom_url"],
        "LOOM_API_KEY": "${" + token_variable(slot["order"]) + "}",
        "LOOM_ORG": binding["org"],
    }
    if binding.get("memory_namespace") is not None:
        env["LOOM_NAMESPACE"] = binding["memory_namespace"]
    return env


def attempt_env(protocol: dict, slot: dict) -> dict[str, str]:
    """A factory attempt's task env: the plugin's settings for a Loom arm, none for the
    baseline. The code-only arm has no memory namespace, and its endpoint serves the code
    plane alone. Session memory is off: an attempt's namespace is its own and no later
    session reads it, so what the plugin learns from the session would change no result,
    and the server's extraction of it is billed under no attempt's token. The corrections
    study measures session memory."""
    if slot["mode"] == "baseline":
        return {}
    endpoint = plugin_endpoint(protocol["loom_url"], plugin_mode(slot))
    # Claude Code reads a path-loaded plugin's options under its name as under its
    # inline id (`clickhouse-loom@inline`); both set the MCP endpoint and the hooks'.
    settings = {"pluginConfigs": {PLUGIN_NAME: {"options": {"server_url": endpoint}}}}
    return {
        **loom_env(protocol, slot),
        "LOOM_AUTO_SIGNUP": "off",
        "LOOM_SESSION_MEMORY": "off",
        PLUGIN_SETTINGS: json.dumps(settings, separators=(",", ":")),
    }


def env_settings(protocol: dict, slot: dict) -> str:
    """The task.toml table for `attempt_env`: none for the baseline."""
    env = attempt_env(protocol, slot)
    if not env:
        return ""
    return "[environment.env]\n" + "".join(
        json.dumps(name) + " = " + json.dumps(value) + "\n" for name, value in env.items()
    )


def load_credentials(protocol: dict) -> None:
    """Put each Loom attempt's token in the controller's environment, where the
    `${LOOM_ATTEMPT_TOKEN_<order>}` reference in its task env resolves."""
    for slot in protocol["schedule"]:
        binding = binding_for(protocol, slot)
        if slot["mode"] == "baseline":
            continue
        path = Path(binding["token_file"])
        if path.is_symlink() or not path.is_file():
            raise PermissionError("Attempt credential must be an owned regular file")
        value = path.read_text().strip()
        if not value:
            raise PermissionError("Attempt credential is empty")
        os.environ[token_variable(slot["order"])] = value
