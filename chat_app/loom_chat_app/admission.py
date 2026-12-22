"""The admission pass's verdict on a turn, before any Loom call."""

from __future__ import annotations

from dataclasses import dataclass

from loom_chat_app.store.base import Turn


@dataclass(frozen=True)
class Admit:
    pass


@dataclass(frozen=True)
class Refuse:
    outcome: str
    reason: str


class Admission:
    """Admits every turn; conversation, identity and audience checks refuse here."""

    async def admit(self, turn: Turn) -> Admit | Refuse:
        return Admit()
