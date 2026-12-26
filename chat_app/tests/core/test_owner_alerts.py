"""The owner hears in a direct message, once per cause, when Loom refuses answers as
misconfigured; an answer that gets through makes the next refusal alert again."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from fake_loom import FakeLoom
from loom_chat_app import alerts
from loom_chat_app.adapters.base import PlatformError, Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.turns import QUESTION, both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

OWNER = {"email_domains": ["example.com"], "owner_contact": "owner-1"}
MISCONFIGURED: dict[str, Any] = {
    "code": "AUTH_INSUFFICIENT",
    "message": "the caller cannot read the namespace",
    "next_step": "The assistant is misconfigured; the team has been told.",
    "outcome": "misconfigured",
    "reason": "no_read",
}


def to_owner(platform: MemoryPlatform) -> list[tuple[str, dict[str, str]]]:
    return [
        (p.payload.entry, dict(p.payload.vars))
        for p in platform.posts
        if p.target == Target.dm("owner-1")
    ]


async def ask_once(store: Store, platform: MemoryPlatform, runner: Runner, key: str) -> str:
    tid = await put(store, platform, key)
    await both_passes(store, runner)
    return (await turn(store, tid)).request_id


async def test_a_misconfigured_refusal_alerts_the_owner_once_until_an_answer_succeeds(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(identity=OWNER)
    fake_loom.errors[QUESTION] = (403, MISCONFIGURED)
    first = await ask_once(store, platform, runner, "m1")
    await ask_once(store, platform, runner, "m2")
    alert = ("owner_loom_misconfigured", {"reason": "no_read", "request_id": first})
    assert to_owner(platform) == [alert]
    owner_post = next(p for p in platform.posts if p.target == Target.dm("owner-1"))
    assert (owner_post.payload.place, owner_post.metadata["part"]) == ("owner", "note")
    del fake_loom.errors[QUESTION]
    await ask_once(store, platform, runner, "m3")
    fake_loom.errors[QUESTION] = (403, MISCONFIGURED)
    again = await ask_once(store, platform, runner, "m4")
    assert to_owner(platform) == [
        alert,
        ("owner_loom_misconfigured", {"reason": "no_read", "request_id": again}),
    ]


async def test_a_second_replica_sends_no_second_alert_and_another_reason_its_own(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.errors[QUESTION] = (403, MISCONFIGURED)
    first = await ask_once(store, platform, make_runner("replica-a", identity=OWNER), "m1")
    second = make_runner("replica-b", identity=OWNER)
    await ask_once(store, platform, second, "m2")
    alert = ("owner_loom_misconfigured", {"reason": "no_read", "request_id": first})
    assert to_owner(platform) == [alert]
    fake_loom.errors[QUESTION] = (403, {**MISCONFIGURED, "reason": "org_wide"})
    other = await ask_once(store, platform, second, "m3")
    assert to_owner(platform) == [
        alert,
        ("owner_loom_misconfigured", {"reason": "org_wide", "request_id": other}),
    ]


async def test_with_no_owner_named_the_refusal_is_only_logged(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_loom.errors[QUESTION] = (403, MISCONFIGURED)
    await ask_once(store, platform, make_runner(), "m1")
    assert [p.payload.entry for p in platform.posts] == ["loom_failure"]
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert {"level": "warning", "event": "owner_alert_skipped", "kind": "loom_misconfigured"} in (
        events
    )


async def test_an_alert_that_could_not_be_sent_is_tried_again(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = make_runner(identity=OWNER).cfg
    real_post = platform.post
    calls: list[Target] = []

    async def failing_once(target: Target, *args: Any, **kwargs: Any) -> Any:
        calls.append(target)
        if len(calls) == 1:
            raise PlatformError("ratelimited", retryable=True)
        return await real_post(target, *args, **kwargs)

    monkeypatch.setattr(platform, "post", failing_once)
    vars = {"conversation": "channel-2"}
    for _ in range(3):
        await alerts.owner_alert(store, platform, cfg, "audience_map_public", "channel-2", vars)
    assert calls == [Target.dm("owner-1")] * 2
    assert [p.payload.entry for p in platform.posts] == ["owner_audience_map_public"]


async def test_an_alert_cancelled_while_it_posts_is_sent_by_the_next_pass(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = make_runner(identity=OWNER).cfg
    real_post = platform.post
    posting = asyncio.Event()

    async def stalled(target: Target, *args: Any, **kwargs: Any) -> Any:
        posting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(platform, "post", stalled)
    vars = {"conversation": "channel-2"}
    alert = alerts.owner_alert(store, platform, cfg, "audience_map_public", "channel-2", vars)
    sending = asyncio.create_task(alert)
    await posting.wait()
    # As when the readiness loop stops, or a drain cancels a turn, mid-post.
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    monkeypatch.setattr(platform, "post", real_post)
    await alerts.owner_alert(store, platform, cfg, "audience_map_public", "channel-2", vars)
    assert [p.payload.entry for p in platform.posts] == ["owner_audience_map_public"]
