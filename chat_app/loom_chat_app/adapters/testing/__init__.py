"""The in-memory platform the core's tests run on."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from loom_chat_app.adapters.testing.memory import (
    DIRECT,
    MemoryPlatform,
    MemoryPost,
    dm_conversation,
    member,
    message,
    render,
    target_conversation,
)

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

__all__ = [
    "DIRECT",
    "REQUIRED_CREDENTIALS",
    "MemoryPlatform",
    "MemoryPost",
    "dm_conversation",
    "factory",
    "member",
    "message",
    "render",
    "target_conversation",
]

REQUIRED_CREDENTIALS: Final[tuple[str, ...]] = ()


def factory(cfg: ChatAppConfig) -> MemoryPlatform:
    # The CLI reads the workspace directory at startup. An empty one fails that read.
    return MemoryPlatform(people={"member-1": member("member-1")})
