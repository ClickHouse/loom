"""namespace.rollback under a memory retention window: an instant before the window's
start is refused before the history is read, since no version from before it is retained."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app import namespace_rollback as handler


class _HistoryRead(Exception):
    """The handler went on to the reads its plan is made from."""


@pytest.fixture
def window(monkeypatch: pytest.MonkeyPatch) -> dict[str, int | None]:
    """The window the handler reads, and a history that says when it is reached."""
    held: dict[str, int | None] = {"days": 30}

    async def _days(org: str, namespace: str) -> int | None:
        return held["days"]

    async def _reached(*_a: Any, **_k: Any) -> None:
        raise _HistoryRead

    monkeypatch.setattr(handler.memory_rollback, "window_days", _days)
    monkeypatch.setattr(handler.memory_rollback, "wait_published", _reached)
    return held


def _rollback(age: timedelta) -> NamespaceRollbackInput:
    return NamespaceRollbackInput(org="acme", namespace="notes", as_of=datetime.now(UTC) - age)


async def test_an_instant_before_the_window_is_refused(window: dict[str, int | None]) -> None:
    with pytest.raises(ValidationError, match="30-day retention window of acme/notes"):
        await handler.handle_namespace_rollback(_rollback(timedelta(days=31)))


async def test_an_instant_inside_the_window_is_planned(window: dict[str, int | None]) -> None:
    with pytest.raises(_HistoryRead):
        await handler.handle_namespace_rollback(_rollback(timedelta(days=29)))


async def test_no_window_refuses_no_past_instant(window: dict[str, int | None]) -> None:
    window["days"] = None
    with pytest.raises(_HistoryRead):
        await handler.handle_namespace_rollback(_rollback(timedelta(days=4000)))
