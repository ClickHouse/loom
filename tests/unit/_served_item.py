"""The judgment of the one item an op answers from its receipts (`run.served_item`), with
its judges of each kind faked. The unit suite's `item_judged` fixture installs one."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest


class Judged:
    """The judgment of the item (`run.served_item`) at the judges of each kind it asks
    (`run._JUDGES`): every key is served but those of `hidden`, or the judge waits until
    the judgment's deadline cuts it when `unread`. Each (kind, namespace, keys) asked is
    kept."""

    def __init__(self) -> None:
        self.hidden: set[str] = set()
        self.unread = False
        self.asked: list[tuple[str, str, set[str]]] = []

    def judge(self, kind: str) -> Any:
        async def read(org: str, namespace: str, keys: Any) -> set[str]:
            self.asked.append((kind, namespace, set(keys)))
            if self.unread:
                await asyncio.sleep(30)
            return set(keys) - self.hidden

        return read


def budget_spent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """The (op, declared budget) each judged budget of the request is asked for
    (`budgets.judged_budget_ms`), every one already spent, so the judgment is given the
    least time (`run._STORED_KEYS_MIN_S`, shortened here)."""
    from server.tasks.app import run

    asked: list[tuple[str, int]] = []

    def spent(op: str, declared: int) -> int:
        asked.append((op, declared))
        return 0

    monkeypatch.setattr(run, "judged_budget_ms", spent)
    monkeypatch.setattr(run, "_STORED_KEYS_MIN_S", 0.05)
    return asked
