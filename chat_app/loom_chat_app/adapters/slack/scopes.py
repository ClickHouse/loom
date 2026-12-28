"""The bot scopes the adapter needs, from the methods it calls and the events it reads,
and the checks that hold `METHODS`, the code and the app manifest to one another.

The manifest asks for exactly the scopes the called methods and read events need: no
scope is listed for a later use, and none the code relies on is missing.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import yaml

from loom_chat_app.adapters.slack.calls import METHODS, Method

# Each event the app subscribes to, with the bot scopes it needs.
EVENTS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "agent_session_stopped": frozenset(),
        "app_home_opened": frozenset(),
        "app_mention": frozenset({"app_mentions:read"}),
        "assistant_thread_started": frozenset({"assistant:write"}),
        "message.im": frozenset({"im:history"}),
    }
)
PACKAGE_DIR: Final = Path(__file__).parent


def load_manifest() -> dict[str, Any]:
    text = resources.files(__package__).joinpath("manifest.yaml").read_text(encoding="utf-8")
    manifest: dict[str, Any] = yaml.safe_load(text)
    return manifest


def called_methods(package_dir: Path = PACKAGE_DIR) -> set[str]:
    """The methods the adapter's code calls: the first argument of every `.call("…")`
    and `.call_now("…")`. A call that names its method any other way raises
    `ValueError`, since the check could not hold that method to `METHODS`."""
    found: set[str] = set()
    for path in package_dir.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"call", "call_now"}
            ):
                continue
            method = node.args[0] if node.args else None
            if not (isinstance(method, ast.Constant) and isinstance(method.value, str)):
                raise ValueError(f"{path.name}:{node.lineno}: a call names no method as written")
            found.add(method.value)
    return found


def _needed(methods: Mapping[str, Method], events: Mapping[str, frozenset[str]]) -> set[str]:
    bot = (m.scopes for m in methods.values() if m.token == "bot")
    return set().union(*bot, *events.values())


def needed_scopes() -> frozenset[str]:
    return frozenset(_needed(METHODS, EVENTS))


def scope_problems(
    manifest: Mapping[str, Any],
    methods: Mapping[str, Method],
    events: Mapping[str, frozenset[str]],
    called: set[str],
) -> list[str]:
    """Each way the manifest, the method list and the code disagree; [] when they agree."""
    problems = [f"called but not declared: {m}" for m in sorted(called - methods.keys())]
    problems += [f"declared but never called: {m}" for m in sorted(methods.keys() - called)]
    listed = set(manifest["oauth_config"]["scopes"]["bot"])
    needed = _needed(methods, events)
    problems += [f"manifest lacks scope: {s}" for s in sorted(needed - listed)]
    problems += [f"manifest lists unneeded scope: {s}" for s in sorted(listed - needed)]
    settings = manifest["settings"]
    subscribed = set(settings["event_subscriptions"]["bot_events"])
    if subscribed != set(events):
        problems.append(f"manifest events differ: {sorted(subscribed)} != {sorted(events)}")
    if "apps.connections.open" in called and settings.get("socket_mode_enabled") is not True:
        problems.append("socket mode off while apps.connections.open is called")
    # The app's buttons and dialogs, the Stop button included, come back as interactions.
    if (settings.get("interactivity") or {}).get("is_enabled") is not True:
        problems.append("interactivity off while the app posts buttons")
    return problems
