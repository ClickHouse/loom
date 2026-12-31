"""The catalogue and observed-source answers the command, Home and connect-line tests
serve, a clock they move, and the text of the replies they read."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from conftest import T0
from loom_chat_app.adapters.base import PlatformEvent
from loom_chat_app.adapters.testing import MemoryPlatform

JOURNEYS = Path(__file__).parents[1] / "fixtures" / "journeys"
# The sources command's second message: its observed sources, or why they are not listed.
SECTION = frozenset({"sources_observed_heading", "sources_unavailable_line"})


def journey(name: str) -> dict[str, Any]:
    """The answer a journey fixture holds."""
    held: dict[str, Any] = json.loads((JOURNEYS / f"{name}.json").read_text(encoding="utf-8"))
    return held["answer"]


def card(
    name: str,
    *,
    namespace: str = "handbook",
    description: str | None = None,
    pending: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "namespace": namespace,
        "description": description,
        "pending_notice": pending or [],
    }


def waiting(channel: str, name: str, since: datetime, **fields: Any) -> dict[str, Any]:
    """A channel waiting for confirmation; `private` false unless `fields` says."""
    item = {
        "namespace": "handbook",
        "source": "team-chat",
        "item_key": f"channel:{channel}",
        "name": name,
        "private": False,
        "pending_since": since.isoformat(),
    }
    return {**item, **fields}


def answer(*cards: dict[str, Any]) -> dict[str, Any]:
    return {"sources": list(cards)}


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


class At:
    """A clock that reads `T0` until a test moves it."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def lines(text: str) -> str:
    """`text` one line a block, whichever way the platform spaces its blocks."""
    return "\n".join(line for line in text.split("\n") if line)


def replies(platform: MemoryPlatform, entry: str | None = None) -> list[str]:
    """The text of each post, or of each post of `entry`, one line a block."""
    return [lines(p.text) for p in platform.posts if entry is None or p.payload.entry == entry]


def catalogue(platform: MemoryPlatform) -> list[str]:
    """The text of each post but the sources command's observed sources, one line a
    block."""
    return [lines(p.text) for p in platform.posts if p.payload.entry not in SECTION]


def home_opened(platform: MemoryPlatform, user: str = "member-1") -> PlatformEvent:
    """`user` opening the app's Home."""
    return PlatformEvent(
        "home_opened", platform.name, "workspace-1", "", "", "", user, T0, False, "", f"tag-{user}"
    )


def conversation_started(
    platform: MemoryPlatform, conversation: str = "dm-1", thread: str = "t1"
) -> PlatformEvent:
    """`member-1` starting a conversation with the app in the agent view."""
    return PlatformEvent(
        "conversation_started",
        platform.name,
        "workspace-1",
        conversation,
        "",
        thread,
        "member-1",
        T0,
        False,
        "",
        f"tag-{thread}",
    )
