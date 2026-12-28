"""Fakes of the conversation store that the conversation handlers' tests share."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from server.knowledge.store.conversations import TurnHome

Exists = Callable[..., Awaitable[bool]]


def home_of(exists: Exists) -> Callable[..., Awaitable[TurnHome | None]]:
    """A fake `message_home` over a fake `message_exists`: the addressed namespace when it
    says the turn exists."""

    async def home(
        org: str, namespace: str, agent: str, thread_id: str, msg_id: str, **_: Any
    ) -> TurnHome | None:
        found = await exists(org, namespace, agent, thread_id, msg_id)
        return TurnHome(namespace) if found else None

    return home
