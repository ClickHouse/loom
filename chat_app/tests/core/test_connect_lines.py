"""After a direct-message answer under the asker's consent, the asker alone gets a line
for each observed source on a collection the answer read that they could present their
own account to and do not, at most once per source per interval and at most two after
one answer. An asker without consent, a channel's answer and a Loom that does not list by
presenter send none."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from conftest import DELEGATING, T0
from fake_loom import FakeLoom
from loom_chat_app import inventory, metrics
from loom_chat_app.adapters.base import Target
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.store.base import Store

from core.turns import both_passes, consented, in_channel, mention, put

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

DASHBOARD = "https://loom.example.com"
# The asker's direct conversation with the app, where their lines go.
ASKER_DM = Target.dm("member-1")
INTERVAL = timedelta(days=7)
LIST = "/v1/knowledge.source.list"


def observed(
    sid: str, name: str, *, kind: str = "wiki", namespace: str = "handbook", state: str = ""
) -> dict[str, Any]:
    """A row of the presentable listing: an observed source and the asker's state."""
    return {
        "id": sid,
        "name": name,
        "kind": kind,
        "namespace": namespace,
        "presenter_state": state,
        "notice_version": 1,
    }


def connect_link(kind: str) -> str:
    return f"{DASHBOARD}/settings/connected-accounts?kind={kind}"


def connect_posts(platform: MemoryPlatform) -> list[tuple[str, Target, str, str]]:
    """Each connect line's entry, target, the person it is private to ('' for a normal
    message) and text."""
    return [
        (p.payload.entry, p.target, p.private_to, p.text)
        for p in platform.posts
        if p.payload.entry.startswith("connect_line")
    ]


def listed(fake_loom: FakeLoom) -> int:
    return sum(s.path == LIST for s in fake_loom.sent)


def previewed_as_posted(platform: MemoryPlatform) -> None:
    """Each connect line's payload is the inventory's preview of the vars it posted with."""
    for p in platform.posts:
        if p.payload.entry.startswith("connect_line"):
            vars = dict(p.payload.vars)
            assert inventory.preview(platform.name, p.payload.entry, vars) == dict(p.payload.body)


@pytest.fixture(autouse=True)
def asker(platform: MemoryPlatform) -> None:
    platform.people["member-1"] = member("member-1")


@pytest.fixture
def make(
    backend: Any, platform: MemoryPlatform, delegating: LoomClient, delegation_config: ChatAppConfig
) -> Callable[..., Runner]:
    def make(*, dashboard: str = DASHBOARD, at: datetime = T0, word: str = "sources") -> Runner:
        """A runner with consented delegation ready, `ui.dashboard_url` and the sources
        command's word as given, and its clocks at `at`."""
        commands = delegation_config.ui.commands.model_copy(update={"sources": word})
        ui = delegation_config.ui.model_copy(
            update={"dashboard_url": dashboard, "commands": commands}
        )
        return Runner(
            delegation_config.model_copy(update={"ui": ui}),
            backend.store,
            platform,
            delegating,
            lambda: DELEGATING,
            holder="replica-a",
            clock=lambda: at,
            monotonic=lambda: at.timestamp(),
        )

    return make


async def ask(store: Store, platform: MemoryPlatform, runner: Runner, key: str) -> None:
    """A direct-message question of its own thread, asked when the runner's clock reads."""
    await put(store, platform, key, thread_key=key, posted_at=runner.clock())
    await both_passes(store, runner)


async def test_a_consenting_asker_gets_one_line_per_source_once_per_interval(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            sent.extend([attributes["kind"]] * amount)

    monkeypatch.setattr(metrics, "PRIVATE_LINES", Recorder())
    await consented(store, platform, fake_loom)
    fake_loom.presentable = [observed("src-s", "Team spaces"), observed("src-t", "Design docs")]
    await ask(store, platform, make(), "m1")
    # One message each, in name order, as normal messages in the asker's direct
    # conversation, never ones only they see in the thread.
    assert connect_posts(platform) == [
        (
            "connect_line",
            ASKER_DM,
            "",
            "You can let Loom read Design docs as you, so answers here include what you can "
            f"open there: {connect_link('wiki')}",
        ),
        (
            "connect_line",
            ASKER_DM,
            "",
            "You can let Loom read Team spaces as you, so answers here include what you can "
            f"open there: {connect_link('wiki')}",
        ),
    ]
    assert sent == ["connect", "connect"]
    previewed_as_posted(platform)
    # The listing went under the asker's token, which declares session protection.
    [listing] = [s for s in fake_loom.sent if s.path == LIST]
    assert (listing.delegated, listing.protection, listing.on_behalf_of) == (True, "v1", "")
    await ask(store, platform, make(), "m2")
    assert len(connect_posts(platform)) == 2
    await ask(store, platform, make(at=T0 + INTERVAL + timedelta(hours=1)), "m3")
    assert len(connect_posts(platform)) == 4


async def test_an_asker_without_consent_gets_no_connect_line_and_nothing_is_listed(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make: Callable[..., Runner]
) -> None:
    fake_loom.presentable = [observed("src-s", "Team spaces")]
    await ask(store, platform, make(word="fuentes"), "m1")
    [line] = [p for p in platform.posts if p.target == ASKER_DM]
    assert line.payload.entry == "consent_line"
    # The consent line names the sources command by the word the operator set.
    assert 'send "fuentes" here for a new one' in line.text
    assert connect_posts(platform) == [] and listed(fake_loom) == 0


async def test_a_presented_source_and_one_off_the_answer_s_collections_get_no_line(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make: Callable[..., Runner]
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.presentable = [
        observed("src-p", "Presented", state="presenting"),
        observed("src-o", "Elsewhere", namespace="finance"),
        observed("src-n", "Team spaces", kind="drive"),
    ]
    await ask(store, platform, make(dashboard=""), "m1")
    # Without a dashboard address the line names where to go instead of linking it.
    assert connect_posts(platform) == [
        (
            "connect_line_nolink",
            ASKER_DM,
            "",
            "You can let Loom read Team spaces as you, so answers here include what you can "
            "open there. Open Settings → Connected accounts in Loom.",
        )
    ]
    previewed_as_posted(platform)


async def test_a_channel_answer_lists_nothing_and_sends_no_line(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make: Callable[..., Runner]
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.presentable = [observed("src-s", "Team spaces")]
    in_channel(platform, "public", "member-2")
    platform.people["member-2"] = member("member-2")
    done = await mention(store, platform, make())
    assert done.state == "posted"
    assert connect_posts(platform) == [] and listed(fake_loom) == 0


async def test_a_loom_that_ignores_the_listing_field_sends_no_line(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make: Callable[..., Runner]
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.presentable = None
    await ask(store, platform, make(), "m1")
    assert listed(fake_loom) == 1 and connect_posts(platform) == []


async def test_a_failed_listing_sends_no_line_and_the_answer_stands(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make: Callable[..., Runner]
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.presentable_error = (403, {"code": "AUTH_INSUFFICIENT", "message": "no"})
    await ask(store, platform, make(), "m1")
    assert [p.payload.entry for p in platform.posts if p.payload.entry != "progress"] == ["answer"]


async def test_two_lines_go_after_one_answer_and_the_rest_wait_unclaimed(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make: Callable[..., Runner]
) -> None:
    await consented(store, platform, fake_loom)
    fake_loom.presentable = [observed(f"src-{c}", f"Source {c}") for c in "DCBA"]

    def named() -> list[str]:
        return [
            text.split(" as you")[0].removeprefix("You can let Loom read ")
            for *_, text in connect_posts(platform)
        ]

    await ask(store, platform, make(), "m1")
    assert named() == ["Source A", "Source B"]
    await ask(store, platform, make(), "m2")
    assert named() == ["Source A", "Source B", "Source C", "Source D"]
    await ask(store, platform, make(), "m3")
    assert len(named()) == 4
