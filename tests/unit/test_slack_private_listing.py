"""What list and inspect show of a `slack` source of private channels: its channels in
full to a platform admin, cut to what confirming a waiting channel needs for a namespace
admin, and none to anyone else; a public source's channels as before."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import slack_sources, source_controls
from server.knowledge.app import sources as app
from tests.unit.test_knowledge_source_slack import _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_sources import NS, ORG
from tests.unit.test_slack_private_options import MEMBERS, NAMESPACE, SECRET, _added
from tests.unit.test_slack_private_options import private as private

NAME_ONLY = {"id", "name", "status", "follow", "pending_since", "confirmed_at"}


def _viewer(monkeypatch: pytest.MonkeyPatch, *, platform: bool, admin: bool) -> None:
    async def _admin(org: str, namespace: str) -> bool:
        return admin

    monkeypatch.setattr(slack_sources.authz, "is_platform_admin", lambda auth: platform)
    monkeypatch.setattr(source_controls, "is_admin", _admin)


def _channels(name: str = "eng-slack") -> tuple[list[Any], list[Any]]:
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=name)
        )
    )
    entry = next(s for s in listed.sources if s.name == name)
    return entry.channels, inspected.channels


@pytest.mark.parametrize("options", [MEMBERS, NAMESPACE])
def test_a_platform_admin_sees_every_private_channel_in_full(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch, options: Any
) -> None:
    _added(world, options)
    _viewer(monkeypatch, platform=True, admin=True)
    for channels in _channels():
        [channel] = channels
        assert (channel.id, channel.name) == (SECRET, "secret-project")
        assert channel.read_from and channel.read_floor


def test_a_namespace_admin_sees_each_private_channel_by_name_and_state_alone(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, MEMBERS)
    _viewer(monkeypatch, platform=False, admin=True)
    for channels in _channels():
        [channel] = channels
        assert (channel.id, channel.name, channel.status) == (SECRET, "secret-project", "ok")
        shown = {k for k, v in channel.model_dump().items() if v not in ("", 0)}
        assert shown <= NAME_ONLY


def test_anyone_else_sees_no_private_channel(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, NAMESPACE)
    _viewer(monkeypatch, platform=False, admin=False)
    assert _channels() == ([], [])


def test_the_list_says_whether_private_channels_may_be_added(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def flag() -> bool:
        out = asyncio.run(
            app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
        )
        return out.slack_private_channels

    _viewer(monkeypatch, platform=False, admin=True)
    assert flag() is True
    _viewer(monkeypatch, platform=False, admin=False)
    assert flag() is False
    _viewer(monkeypatch, platform=False, admin=True)
    monkeypatch.setattr(app.settings, "knowledge_slack_private_channels_enabled", False)
    assert flag() is False
