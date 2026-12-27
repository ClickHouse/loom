"""The app manifest asks for exactly the scopes the adapter's calls and events need."""

from __future__ import annotations

import copy
import inspect
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from loom_chat_app.adapters.slack import scopes
from loom_chat_app.adapters.slack.calls import METHODS, Method

CALLED = scopes.called_methods()


def manifest() -> dict[str, Any]:
    return copy.deepcopy(scopes.load_manifest())


def problems(listed: dict[str, Any], methods: Any = METHODS) -> list[str]:
    return scopes.scope_problems(listed, methods, scopes.EVENTS, CALLED)


def test_the_manifest_the_methods_and_the_code_agree() -> None:
    assert CALLED == set(METHODS)
    assert problems(manifest()) == []
    assert scopes.needed_scopes() == frozenset(manifest()["oauth_config"]["scopes"]["bot"])


@pytest.mark.parametrize("scope", sorted(scopes.needed_scopes()))
def test_a_needed_scope_missing_from_the_manifest_is_named(scope: str) -> None:
    listed = manifest()
    listed["oauth_config"]["scopes"]["bot"].remove(scope)
    assert problems(listed) == [f"manifest lacks scope: {scope}"]


def test_an_unneeded_scope_in_the_manifest_is_named() -> None:
    listed = manifest()
    listed["oauth_config"]["scopes"]["bot"].append("files:read")
    assert problems(listed) == ["manifest lists unneeded scope: files:read"]


def test_a_declared_method_the_code_never_calls_is_named() -> None:
    methods = {**METHODS, "chat.scheduleMessage": Method("bot", frozenset({"chat:write"}))}
    assert problems(manifest(), methods) == ["declared but never called: chat.scheduleMessage"]


def test_a_call_that_names_its_method_by_a_value_fails_the_check(tmp_path: Path) -> None:
    """Fails when the check passes over a call whose method it cannot read, whose scopes
    the manifest would then never be held to."""
    (tmp_path / "reads.py").write_text(
        "async def read(web, thread_key):\n"
        '    method = "conversations.replies" if thread_key else "conversations.history"\n'
        '    return await web.call(method, channel="C1")\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reads.py:3"):
        scopes.called_methods(tmp_path)


def test_a_called_method_left_undeclared_is_named() -> None:
    methods = {m: spec for m, spec in METHODS.items() if m != "auth.test"}
    assert problems(manifest(), methods) == ["called but not declared: auth.test"]


def test_the_app_token_s_method_adds_no_bot_scope() -> None:
    methods = {**METHODS, "apps.connections.open": replace(METHODS["auth.test"], token="app")}
    assert problems(manifest(), methods) == []


def test_the_events_and_socket_mode_match_the_code() -> None:
    listed = manifest()
    listed["settings"]["event_subscriptions"]["bot_events"].append("reaction_added")
    listed["settings"]["socket_mode_enabled"] = False
    read = sorted(scopes.EVENTS)
    assert read == [
        "agent_session_stopped",
        "app_home_opened",
        "app_mention",
        "assistant_thread_started",
        "message.im",
    ]
    assert problems(listed) == [
        f"manifest events differ: {sorted([*read, 'reaction_added'])} != {read}",
        "socket mode off while apps.connections.open is called",
    ]


def test_the_home_tab_and_the_agent_view_are_on() -> None:
    features = manifest()["features"]
    assert features["app_home"]["home_tab_enabled"] is True
    assert features["assistant_view"]["assistant_description"]
    assert scopes.EVENTS["assistant_thread_started"] == {"assistant:write"}
    assert METHODS["assistant.threads.setSuggestedPrompts"].scopes == {"assistant:write"}
    assert METHODS["views.publish"].scopes == frozenset()


def test_the_stop_button_needs_interactivity() -> None:
    listed = manifest()
    listed["settings"]["interactivity"]["is_enabled"] = False
    assert problems(listed) == ["interactivity off while the app posts buttons"]


def test_the_check_has_no_exemption_list() -> None:
    source = inspect.getsource(scopes)
    for word in ("EXEMPT", "ALLOW", "IGNORE", "SKIP"):
        assert word not in source.upper()


def test_the_chart_files_need_files_write_and_the_dialog_no_scope() -> None:
    for method in ("files.getUploadURLExternal", "files.completeUploadExternal", "files.delete"):
        assert METHODS[method].scopes == frozenset({"files:write"})
    assert METHODS["views.open"].scopes == frozenset()
    assert "files:write" in manifest()["oauth_config"]["scopes"]["bot"]
