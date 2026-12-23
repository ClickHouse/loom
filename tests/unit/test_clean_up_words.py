"""What the clean-up report says of a memory, and that a memory protected after the report
was made leaves it: `server.memory.domain.clean_up`."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.memory.domain import clean_up
from server.memory.domain.clean_up import Group, ReportRow, reason_of, still_listed
from server.memory.store.rows import MemoryRow

NOW = datetime(2026, 12, 23, 9, 0)
SHA = "a" * 64


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clean_up, "naive_utc_now", lambda: NOW)


def _row(**fields: Any) -> ReportRow:
    row = {
        "memory_key": "deploy",
        "memory_id": "6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "sha": SHA,
        "written_on": "2026-08-12",
    }
    return ReportRow(**(row | fields))


@pytest.mark.parametrize(
    ("group", "fields", "words"),
    [
        ("misleading", {"misled": 3, "used": 1}, "Misled 3 times, used once"),
        ("misleading", {"misled": 2}, "Misled twice, never used"),
        ("misleading", {"misled": 5, "used": 2}, "Misled 5 times, used twice"),
        # Labels taken back since the text changed can outnumber the ones left.
        ("misleading", {"misled": 2, "used": -1}, "Misled twice, never used"),
        (
            "unused",
            {"served_days": 14},
            "Served on 14 days to agents that report use; none used it",
        ),
        ("not_served", {"last_served_on": "2026-09-01"}, "Not served since 1 September"),
        # One never served: since the day it was written.
        ("not_served", {}, "Not served since 12 August"),
        # A day that has come round again names its year.
        ("not_served", {"last_served_on": "2025-12-23"}, "Not served since 23 December 2025"),
        ("not_served", {"last_served_on": "2025-12-24"}, "Not served since 24 December"),
    ],
)
def test_each_reason_in_words(group: Group, fields: dict[str, Any], words: str) -> None:
    assert reason_of(group, _row(**fields)) == words


def _head(**fields: Any) -> MemoryRow:
    row = _row()
    head = {
        "memory_id": row.memory_id,
        "org": "o",
        "namespace": "n",
        "agent": row.agent,
        "user_id": "-",
        "session_id": "-",
        "memory_key": row.memory_key,
        "memory_type": "semantic",
        "value": "Fridays",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": NOW - timedelta(days=200),
        "expires_at": None,
        "content_sha256": SHA,
    }
    return MemoryRow.model_validate(head | fields)


@pytest.mark.parametrize(
    "since",
    [
        {"memory_id": "7a2d0c1e-5d0b-4d5e-9a57-2a1c8a3f7b12"},
        {"content_sha256": "b" * 64},
        {"pinned": True},
        {"lock_mode": "read_only"},
        {"lock_mode": "no_delete", "lock_until": NOW + timedelta(days=36_500)},
        {"verified_by": "ana", "verified_sha256": SHA},
        {"memory_type": "episodic"},
        {"sensitivity": "high"},
        {"status": "superseded"},
        {"tombstoned_at": NOW},
        {"expires_at": NOW},
        {"reach_removed": ["readers"]},
        {"memory_type": "definition", "agent": "-"},
    ],
    ids=lambda since: "+".join(since),
)
def test_a_memory_changed_or_protected_since_the_report_is_not_listed(
    since: dict[str, Any],
) -> None:
    groups: tuple[Group, ...] = clean_up.GROUPS
    assert not any(still_listed(group, _row(), _head(**since)) for group in groups)


def test_what_changes_nothing_stays_listed_and_a_file_rule_only_as_misleading() -> None:
    kept = {"status": "conflicted", "expires_at": NOW + timedelta(days=365), "version": 9}
    assert all(still_listed(group, _row(), _head(**kept)) for group in clean_up.GROUPS)
    assert still_listed("unused", _row(), _head(memory_type="definition"))
    ruled = _head(files=["src/*.py"])
    assert [g for g in clean_up.GROUPS if still_listed(g, _row(), ruled)] == ["misleading"]
