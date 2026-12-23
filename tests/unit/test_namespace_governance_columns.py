"""A namespace's memory protection and automatic clean-up on the registry row: a register
that cannot name them writes the stored values forward, every whole read of a row returns
both, and a clean-up word this build does not know expires nothing."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace as app
from server.identity.domain.clean_up import clean_up_auto_of

COLUMNS = ("memory_protection", "clean_up_auto")


@pytest.mark.parametrize(
    ("existing", "written"),
    [
        (None, ("", "")),
        ({"memory_protection": "people", "clean_up_auto": "misleading"}, ("people", "misleading")),
        # Words of a newer build.
        ({"memory_protection": "later", "clean_up_auto": "later"}, ("later", "later")),
        # A row read by a build without the columns.
        ({}, ("", "")),
    ],
)
def test_a_register_keeps_the_stored_values(
    existing: dict[str, Any] | None, written: tuple[str, str]
) -> None:
    stored = None if existing is None else {"conversation_logging_enabled": False, **existing}
    sent = NamespaceRegisterInput(org="o", namespace="n", owner_email="o@x", description="new")
    row = app.registry_row(sent, stored, datetime(2026, 5, 6))
    assert tuple(row[c] for c in COLUMNS) == written


async def test_registry_lists_both_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    class Reads:
        async def query_one(self, sql: str, *_: Any, **__: Any) -> None:
            asked.append(sql)

    monkeypatch.setattr(app, "get_client", Reads)
    await app._registry_row("o", "n")
    for column in COLUMNS:
        assert column in app._LISTED
        assert column in app._GET_COLUMNS
        assert column in asked[0]


@pytest.mark.parametrize(
    ("stored", "read"),
    [
        ("misleading", "misleading"),
        ("misleading_and_unused", "misleading_and_unused"),
        ("", ""),
        ("everything", ""),
        (None, ""),
    ],
)
def test_an_unknown_clean_up_word_reads_as_off(stored: object, read: str) -> None:
    assert clean_up_auto_of(stored) == read
