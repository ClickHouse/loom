"""The documents a person erasure's keep-out entry keeps out of a full listing: each entry
gets one line with its date and how many documents it held, each document counts once
under `excluded` however many entries hold it, a hold in the mirror or of a mirrored source
is private, and no held address is written, summarised or logged."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.store import speaker_suppressions
from server.knowledge.app import source_unread
from server.knowledge.domain.source_unread import PersonLine
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, mirror_uri
from server.knowledge.store import source_unread as unread_store
from tests.unit.ch_fake import RecordingCH

# The unread sample's statements run against the recording client.
pytestmark = pytest.mark.source_controls

SID = "11111111-2222-4333-8444-555555555555"
MIRROR = "acl-0123456789abcdef01234567"
PAGE = "https://docs.example.com/onboarding"
OTHER = "https://docs.example.com/benefits"
CREATED = {
    "e-old": datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
    "e-new": datetime(2026, 11, 2, 9, 0, tzinfo=UTC),
}


def _src(**over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "handbook",
        "name": "wiki",
        "kind": "gdrive",
        "source_id": SID,
        **over,
    }
    return KnowledgeSource(**fields)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every live replica runs the table's migration; the dates of the entries in
    `created` are read, each read logged in `reads`, all failing with `fail`."""
    state: dict[str, Any] = {"created": dict(CREATED), "reads": [], "fail": False}

    async def fleet_at_cached(migration: int) -> bool:
        return True

    async def created_at_of(org: str, namespace: str, ids: list[str]) -> dict[str, datetime]:
        state["reads"].append((namespace, sorted(ids)))
        if state["fail"]:
            raise RuntimeError("down")
        return {i: state["created"][i] for i in ids if i in state["created"]}

    monkeypatch.setattr(source_unread.machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(source_unread.speaker_entries, "created_at_of", created_at_of)
    state["ch"] = RecordingCH().install(monkeypatch)
    return state


async def _record(src: KnowledgeSource, *holds: tuple[str, str, str]) -> Any:
    with source_unread.collecting(src) as col:
        for entry_id, address, namespace in holds:
            source_unread.note_kept_out(entry_id, address, namespace=namespace)
    return await source_unread.flush(col, listing_id="pass-1", mirror="")


async def test_two_held_pages_give_one_line_of_two_and_two_excluded(
    world: dict[str, Any],
) -> None:
    summary = await _record(_src(), ("e-old", PAGE, "handbook"), ("e-old", OTHER, "handbook"))
    assert summary.shared.counts == {"excluded": 2}
    assert summary.shared.person == (PersonLine("e-old", "2026-01-05T09:00:00+00:00", 2),)
    assert summary.private.counts == {} and summary.private.person == ()
    assert world["reads"] == [("handbook", ["e-old"])]


async def test_a_page_held_twice_in_one_listing_counts_once(world: dict[str, Any]) -> None:
    summary = await _record(_src(), ("e-old", PAGE, "handbook"), ("e-old", PAGE, "handbook"))
    assert summary.shared.counts == {"excluded": 1}
    assert [line.count for line in summary.shared.person] == [1]


async def test_two_entries_holding_one_page_each_get_a_line_and_the_page_counts_once(
    world: dict[str, Any],
) -> None:
    summary = await _record(_src(), ("e-new", PAGE, "handbook"), ("e-old", PAGE, "handbook"))
    assert summary.shared.counts == {"excluded": 1}
    # Oldest entry first.
    assert [(line.entry_id, line.count) for line in summary.shared.person] == [
        ("e-old", 1),
        ("e-new", 1),
    ]


async def test_a_hold_in_another_namespace_or_of_a_mirrored_source_is_private(
    world: dict[str, Any],
) -> None:
    summary = await _record(_src(), ("e-old", mirror_uri(PAGE, SID), MIRROR))
    assert summary.shared.counts == {} and summary.shared.person == ()
    assert summary.private.counts == {"excluded": 1}
    assert [line.entry_id for line in summary.private.person] == ["e-old"]
    assert world["reads"] == [(MIRROR, ["e-old"])]

    mirrored = _src(access=MIRRORED_ACCESS)
    summary = await _record(mirrored, ("e-new", PAGE, "handbook"))
    assert summary.shared.counts == {}
    assert summary.private.counts == {"excluded": 1}


def test_a_hold_outside_a_listing_is_not_noted() -> None:
    source_unread.note_kept_out("e-old", PAGE, namespace="handbook")
    with source_unread.collecting(_src()) as col:
        pass
    assert not col.shared.held and not col.private.held


async def test_an_entry_removed_since_its_holds_has_no_line_and_its_page_stays_counted(
    world: dict[str, Any],
) -> None:
    summary = await _record(_src(), ("e-gone", PAGE, "handbook"), ("e-new", OTHER, "handbook"))
    assert summary.shared.counts == {"excluded": 2}
    assert [line.entry_id for line in summary.shared.person] == ["e-new"]


async def test_lines_sort_oldest_first_and_a_failed_date_read_keeps_them_undated(
    world: dict[str, Any],
) -> None:
    summary = await _record(_src(), ("e-new", PAGE, "handbook"), ("e-old", OTHER, "handbook"))
    assert [line.entry_id for line in summary.shared.person] == ["e-old", "e-new"]
    world["fail"] = True
    summary = await _record(_src(), ("e-new", PAGE, "handbook"))
    assert summary.shared.person == (PersonLine("e-new", "", 1),)


async def test_no_held_address_is_written_summarised_or_logged(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        summary = await _record(
            _src(), ("e-old", PAGE, "handbook"), ("e-new", mirror_uri(OTHER, SID), MIRROR)
        )
    assert world["ch"].inserted(unread_store.TABLE) == []
    stored = json.dumps(summary.stored())
    for address in (PAGE, OTHER, mirror_uri(OTHER, SID)):
        assert address not in stored
        assert address not in caplog.text


async def test_the_date_read_binds_the_ids_and_reads_active_entries_only() -> None:
    ch = RecordingCH().on(
        "FROM loom.speaker_suppressions", [{"entry_id": "e-old", "created_at": CREATED["e-old"]}]
    )
    found = await speaker_suppressions.created_at_of(
        "acme", "handbook", ["e-old", "e-new", "e-old"], ch=ch
    )
    assert found == {"e-old": CREATED["e-old"]}
    (stmt,) = ch.statements("FROM loom.speaker_suppressions")
    assert "FINAL" in stmt.sql and "state = 'active'" in stmt.sql
    assert stmt.params == {"org": "acme", "ns": "handbook", "ids": ["e-new", "e-old"], "n": 2}
    assert "e-old" not in stmt.sql
    assert await speaker_suppressions.created_at_of("acme", "handbook", [], ch=ch) == {}
    assert len(ch.statements()) == 1
