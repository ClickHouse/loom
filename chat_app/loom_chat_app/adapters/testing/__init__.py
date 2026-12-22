"""The in-memory platform the core's tests run on."""

from __future__ import annotations

from typing import TYPE_CHECKING

from loom_chat_app.adapters.testing.memory import MemoryPlatform, MemoryPost, plain_payload

if TYPE_CHECKING:
    from loom_chat_app.config import ChatAppConfig

__all__ = ["MemoryPlatform", "MemoryPost", "factory", "plain_payload"]


def factory(cfg: ChatAppConfig) -> MemoryPlatform:
    return MemoryPlatform()
