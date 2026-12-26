"""The in-memory platform the core's tests run on."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from loom_chat_app.adapters.testing.memory import (
    DIRECT,
    MemoryPlatform,
    MemoryPost,
    member,
    render,
)

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

__all__ = [
    "DIRECT",
    "REQUIRED_CREDENTIALS",
    "MemoryPlatform",
    "MemoryPost",
    "factory",
    "member",
    "render",
]

REQUIRED_CREDENTIALS: Final[tuple[str, ...]] = ()


def factory(cfg: ChatAppConfig) -> MemoryPlatform:
    return MemoryPlatform()
