"""The in-memory platform the core's tests run on."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from loom_chat_app.adapters.testing.memory import (
    DIRECT,
    LIMITS,
    MemoryFile,
    MemoryPlatform,
    MemoryPost,
    dm_conversation,
    member,
    message,
    plain_mentions,
    render,
    target_conversation,
)

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

__all__ = [
    "DIRECT",
    "LIMITS",
    "REQUIRED_CREDENTIALS",
    "MemoryFile",
    "MemoryPlatform",
    "MemoryPost",
    "dm_conversation",
    "factory",
    "member",
    "message",
    "plain_mentions",
    "render",
    "target_conversation",
]

REQUIRED_CREDENTIALS: Final[tuple[str, ...]] = ()


def factory(cfg: ChatAppConfig) -> MemoryPlatform:
    """A workspace of one person: the directory read reports one that lists no one."""
    return MemoryPlatform(people={"member-1": member("member-1")})
