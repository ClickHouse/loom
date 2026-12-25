"""A conversation `audience.map` lists follows its members and its kind within
`audience.membership_cache_s`: a member outside the group who joins sends the next
answers to the asker alone, one who leaves brings the group back, and a conversation
made public is answered under `audience.workspace`."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable

import pytest
from fake_loom import FakeLoom
from loom_chat_app import audience, metrics
from loom_chat_app.adapters.base import ConversationInfo
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.store.base import Store, Turn

from core.turns import both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

MAPPED = {"map": {"channel-1": "group:eng"}}
OWNER = {"email_domains": ["example.com"], "owner_contact": "owner-1"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def runner(
    make_runner: Callable[..., Runner],
    platform: MemoryPlatform,
    loom_client: LoomClient,
    clock: Clock,
) -> Runner:
    """A replica whose membership checks and their caches run on `clock`."""
    made = make_runner(identity=OWNER, audience=MAPPED)
    cfg = made.cfg.audience
    made.directory = audience.Directory(platform, cfg, clock=clock)
    made.membership = audience.MembershipCheck(
        platform, made.directory, loom_client, cfg, clock=clock
    )
    return made


@pytest.fixture
def fallbacks(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    seen: Counter[str] = Counter()

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            seen["fallback"] += amount

    monkeypatch.setattr(metrics, "AUDIENCE_MAP_FALLBACK", Recorder())
    return seen


async def ask(store: Store, platform: MemoryPlatform, runner: Runner, key: str) -> Turn:
    tid = await put(store, platform, key, conversation="channel-1", thread_key=key, kind="mention")
    await both_passes(store, runner)
    return await turn(store, tid)


@pytest.fixture
def mapped(platform: MemoryPlatform, fake_loom: FakeLoom) -> MemoryPlatform:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    platform.members_of["channel-1"] = ["member-1", "member-2"]
    fake_loom.members["group:eng"] = {"member-1@example.com", "member-2@example.com"}
    return platform


async def test_a_member_outside_the_group_who_joins_or_leaves_counts_within_the_cache_time(
    store: Store,
    mapped: MemoryPlatform,
    fake_loom: FakeLoom,
    runner: Runner,
    clock: Clock,
) -> None:
    cache_s = runner.cfg.audience.membership_cache_s
    assert (await ask(store, mapped, runner, "m1")).delivery == "thread"
    assert fake_loom.options[-1]["audience"] == "group:eng"
    mapped.members_of["channel-1"].append("member-3")
    clock.now += cache_s
    joined = await ask(store, mapped, runner, "m2")
    assert (joined.state, joined.delivery) == ("posted", "asker")
    assert "audience" not in fake_loom.options[-1]
    mapped.members_of["channel-1"].remove("member-3")
    clock.now += cache_s
    left = await ask(store, mapped, runner, "m3")
    assert (left.state, left.delivery) == ("posted", "thread")
    assert fake_loom.options[-1]["audience"] == "group:eng"


async def test_a_mapped_conversation_made_public_is_answered_for_the_workspace(
    store: Store,
    mapped: MemoryPlatform,
    fake_loom: FakeLoom,
    runner: Runner,
    clock: Clock,
    fallbacks: Counter[str],
) -> None:
    await ask(store, mapped, runner, "m1")
    mapped.conversations["channel-1"] = ConversationInfo("public", external=False)
    clock.now += runner.cfg.audience.membership_cache_s
    done = await ask(store, mapped, runner, "m2")
    assert (done.state, done.delivery) == ("posted", "thread")
    assert fake_loom.options[-1]["audience"] == "everyone"
    assert fallbacks["fallback"] == 1
