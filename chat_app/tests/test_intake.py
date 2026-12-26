"""Which events start a turn, among them an edit that adds the app's mention, that every
turn carries the configured platform's name, and that an intake error, or the end of the
adapter's events, ends the replica with an error."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import ask
from loom_chat_app import app, intake
from loom_chat_app.adapters import testing
from loom_chat_app.adapters.base import PlatformError, PlatformEvent
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.config import ChatAppConfig, ConfigError
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.store.base import Store, StoreUnavailable, turn_id
from loom_chat_app.store.embedded import EmbeddedStore

embedded = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


async def stored(store: Store, platform: str = "testing") -> bool:
    return await store.turn(turn_id(platform, "workspace-1", "channel-1", "m1")) is not None


@embedded
@pytest.mark.parametrize("subtype", ["", "file", "broadcast_reply"])
async def test_a_question_of_a_kept_subtype_is_stored_then_acked(
    store: Store, platform: MemoryPlatform, subtype: str
) -> None:
    event = replace(ask(platform, "m1"), subtype=subtype)
    await intake.take(event, store, platform, lambda: None)
    assert await stored(store)
    assert platform.acks == [event]


@embedded
@pytest.mark.parametrize(
    "change",
    [{"subtype": "member_joined"}, {"from_bot": True}, {"kind": "edit"}, {"kind": "deleted"}],
)
async def test_an_event_that_asks_nothing_is_acked_without_a_turn(
    store: Store, platform: MemoryPlatform, change: dict[str, Any]
) -> None:
    event = replace(ask(platform, "m1"), **change)
    await intake.take(event, store, platform, lambda: None)
    assert not await stored(store)
    assert platform.acks == [event]


def edit(platform: MemoryPlatform, age_s: float, *, mention_added: bool = True) -> PlatformEvent:
    """An edit of the message m1 in a direct conversation, sent `age_s` ago."""
    sent = datetime.now(UTC) - timedelta(seconds=age_s)
    event = ask(platform, "m1", kind="edit", posted_at=sent)
    return replace(event, mention_added=mention_added)


@embedded
@pytest.mark.parametrize(
    ("age_s", "mention_added", "asks"),
    [(100, True, True), (300, True, False), (100, False, False)],
    ids=["within_the_window", "past_the_window", "no_mention_added"],
)
async def test_an_edit_asks_only_when_it_adds_the_mention_within_the_window(
    store: Store, platform: MemoryPlatform, age_s: float, mention_added: bool, asks: bool
) -> None:
    event = edit(platform, age_s, mention_added=mention_added)
    await intake.take(event, store, platform, lambda: None, edit_window_s=240)
    assert await stored(store) is asks
    assert platform.acks == [event]


@embedded
async def test_an_edit_of_a_message_that_has_a_turn_starts_no_second_one(
    store: Store, platform: MemoryPlatform, turn_events: list[str]
) -> None:
    await intake.take(ask(platform, "m1"), store, platform, lambda: None)
    await intake.take(edit(platform, 100), store, platform, lambda: None, edit_window_s=240)
    found = await store.turn(turn_id("testing", "workspace-1", "channel-1", "m1"))
    assert found is not None and found.event_kind == "direct"
    assert turn_events == ["stored", "duplicate"]


@embedded
async def test_an_event_naming_another_platform_is_refused(
    store: Store, platform: MemoryPlatform, capsys: pytest.CaptureFixture[str]
) -> None:
    event = replace(ask(platform, "m1"), platform="elsewhere")
    await intake.take(event, store, platform, lambda: None)
    assert not await stored(store, "elsewhere")
    assert platform.acks == [event]
    assert '"event": "event_refused", "reason": "platform_mismatch"' in capsys.readouterr().err


async def test_a_replica_refuses_an_adapter_that_names_itself_otherwise(
    make_config: Callable[..., ChatAppConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(testing, "factory", lambda cfg: MemoryPlatform(name="elsewhere"))
    with pytest.raises(ConfigError, match="unknown_adapter at platform.adapter"):
        await app.main(make_config())


async def test_a_store_that_does_not_open_ends_the_replica_with_the_loom_client_closed(
    make_config: Callable[..., ChatAppConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[LoomClient] = []
    close = LoomClient.close

    async def counted(self: LoomClient) -> None:
        closed.append(self)
        await close(self)

    async def unreachable(self: EmbeddedStore) -> None:
        raise StoreUnavailable("the database cannot be reached")

    monkeypatch.setattr(LoomClient, "close", counted)
    monkeypatch.setattr(EmbeddedStore, "open", unreachable)
    with pytest.raises(StoreUnavailable):
        await app.main(make_config())
    assert len(closed) == 1


class AckRefused(MemoryPlatform):
    async def ack(self, event: PlatformEvent) -> None:
        raise PlatformError("ack_refused", retryable=False)


async def test_an_intake_error_ends_the_replica_with_that_error(
    make_config: Callable[..., ChatAppConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    platform = AckRefused()
    platform.emit(ask(platform, "m1"))
    monkeypatch.setattr(testing, "factory", lambda cfg: platform)
    with pytest.raises(PlatformError, match="ack_refused"):
        await asyncio.wait_for(app.main(make_config()), timeout=10)
    assert '"event": "intake_ended", "error": "PlatformError"' in capsys.readouterr().err


class EventsEnd(MemoryPlatform):
    async def events(self) -> AsyncIterator[PlatformEvent]:
        yield ask(self, "m1")


async def test_the_end_of_the_adapter_s_events_ends_the_replica_with_an_error(
    make_config: Callable[..., ChatAppConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    platform = EventsEnd()
    monkeypatch.setattr(testing, "factory", lambda cfg: platform)
    with pytest.raises(intake.IntakeEnded):
        await asyncio.wait_for(app.main(make_config()), timeout=10)
    assert [e.key for e in platform.acks] == ["m1"]  # the event before the end is taken
    assert '"event": "intake_ended", "error": "IntakeEnded"' in capsys.readouterr().err
