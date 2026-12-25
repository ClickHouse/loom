"""A group an audience names is used only while every full member of the workspace is in
it, as the count one replica stores for every replica finds: until then a private
conversation's answer goes to the asker alone and a public one is read under `everyone`,
readiness warns with the count and no name, and the owner hears once."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from conftest import Backend
from fake_loom import FakeLoom
from loom_chat_app import audience
from loom_chat_app.adapters.base import Target
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import Readiness, State
from loom_chat_app.store.base import Store

from core.turns import in_channel, mention

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

OWNER = {"email_domains": ["example.com"], "owner_contact": "owner-1"}
PRIVATE = {"private": "group:staff"}
INCOMPLETE = ("owner_audience_group_incomplete", {"count": "1", "group": "group:staff"})


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


@dataclass
class Replica:
    readiness: Readiness
    runner: Runner

    async def passed(self) -> State:
        """A readiness pass, then the owner's alerts the loop sends after it."""
        state = await self.readiness.check_once()
        await self.readiness.alert_owner()
        return state


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def replica(
    make_runner: Callable[..., Runner],
    platform: MemoryPlatform,
    store: Store,
    loom_client: LoomClient,
    clock: Clock,
) -> Callable[..., Replica]:
    """A replica whose turns resolve audiences with its readiness passes' counts."""

    def make(cfg: dict[str, Any]) -> Replica:
        runner = make_runner(identity=OWNER, audience=cfg)
        check = Readiness(runner.cfg, loom_client, store, platform, clock=clock)
        runner.readiness = check.current
        return Replica(check, runner)

    return make


@pytest.fixture
def workspace(platform: MemoryPlatform, fake_loom: FakeLoom) -> MemoryPlatform:
    """Three full members of the workspace, one of them outside `group:staff`."""
    platform.people = {p: member(p) for p in ("member-1", "ana", "bo")}
    fake_loom.members["group:staff"] = {"member-1@example.com", "ana@example.com"}
    return platform


def to_owner(platform: MemoryPlatform) -> list[tuple[str, dict[str, str]]]:
    return [
        (p.payload.entry, dict(p.payload.vars))
        for p in platform.posts
        if p.target == Target.dm("owner-1")
    ]


async def test_a_group_missing_a_member_answers_private_conversations_to_the_asker(
    store: Store,
    workspace: MemoryPlatform,
    fake_loom: FakeLoom,
    replica: Callable[..., Replica],
    backend: Backend,
    clock: Clock,
) -> None:
    in_channel(workspace, "private", "ana")
    r = replica(PRIVATE)
    await r.readiness.audience_pass()
    state = await r.passed()
    assert [(w.name, w.detail) for w in state.warnings] == [
        ("audience_group_incomplete", "group:staff=1")
    ]
    assert to_owner(workspace) == [INCOMPLETE]
    done = await mention(store, workspace, r.runner, "m1")
    assert (done.state, done.delivery) == ("posted", "asker")
    assert "audience" not in fake_loom.options[-1]
    # The member joins the group: the next period's count clears the warning, and the
    # group returns.
    fake_loom.members["group:staff"].add("bo@example.com")
    backend.clock.advance(3601)
    clock.now += 3600
    await r.readiness.audience_pass()
    assert (await r.passed()).warnings == ()
    done = await mention(store, workspace, r.runner, "m2")
    assert (done.state, done.delivery) == ("posted", "thread")
    assert fake_loom.options[-1]["audience"] == "group:staff"
    assert to_owner(workspace) == [INCOMPLETE]


@pytest.mark.parametrize(
    ("while_incomplete", "read_under"), [("everyone", "everyone"), ("keep", "group:staff")]
)
async def test_a_public_conversation_under_a_group_missing_a_member(
    store: Store,
    workspace: MemoryPlatform,
    fake_loom: FakeLoom,
    replica: Callable[..., Replica],
    while_incomplete: str,
    read_under: str,
) -> None:
    in_channel(workspace, "public", "ana")
    r = replica({"workspace": "group:staff", "public_while_incomplete": while_incomplete})
    await r.readiness.audience_pass()
    await r.passed()
    done = await mention(store, workspace, r.runner)
    assert (done.state, done.delivery) == ("posted", "thread")
    assert fake_loom.options[-1]["audience"] == read_under


async def test_a_count_that_reaches_its_cap_names_fifty_or_more(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    replica: Callable[..., Replica],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.people = {f"p{i}": member(f"p{i}") for i in range(audience.OUTSIDE_CAP + 10)}
    monkeypatch.setattr(audience, "PACE_S", 0.0)
    r = replica(PRIVATE)
    await r.readiness.audience_pass()
    state = await r.passed()
    assert [(w.name, w.detail) for w in state.warnings] == [
        ("audience_group_incomplete", "group:staff=50+")
    ]
    count = ("owner_audience_group_incomplete", {"count": "50 or more", "group": "group:staff"})
    assert to_owner(platform) == [count]


async def test_one_replica_counts_a_period_and_every_replica_warns_from_its_count(
    workspace: MemoryPlatform, fake_loom: FakeLoom, replica: Callable[..., Replica]
) -> None:
    first, second = replica(PRIVATE), replica(PRIVATE)
    await first.readiness.audience_pass()
    asked = len(fake_loom.members_asked)
    await second.readiness.audience_pass()
    assert len(fake_loom.members_asked) == asked
    for r in (first, second):
        state = await r.passed()
        assert [w.detail for w in state.warnings] == ["group:staff=1"]
    assert to_owner(workspace) == [INCOMPLETE]
