"""A full listing's record says a part is truncated exactly when an address it noted is
not stored: past the sample's bound across reasons, in the private part when the
namespace has no mirror, and before every live replica runs the table's migration; a part
whose every noted address is stored is not, and keeps how many rows it stored. A mirrored
source's record holds what its listing noted, in the mirror, and counts no copy under
`acl_stale`, and a source that reads private channels notes every item private and
stores its sample in the namespace's live mirror. A reason the listing could not note
whole is uncounted in both parts, a listing that noted no address reads no fleet mark and
no mirror, and each stored row is its table's columns."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import mirrors, source_unread
from server.knowledge.domain.source_unread import (
    UNREAD_SAMPLE_MAX,
    Entry,
    Part,
    Reason,
    Summary,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import source_unread as store
from tests.unit.schema_ddl import column_names

MIRROR = "acl-0123456789abcdef01234567"
SEEN_AT = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)


def _src(**over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "handbook",
        "name": "wiki",
        "kind": "gdrive",
        "source_id": "11111111-2222-4333-8444-555555555555",
        **over,
    }
    return KnowledgeSource(**fields)


def _pages(kind: str, n: int) -> list[str]:
    return [f"https://docs.example.com/{kind}/{i}" for i in range(n)]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The inserted rows in `rows`; every live replica at the table's migration while
    `fleet`; the namespace's live mirror `live` ('' for none), each read of it logged in
    `mirror_reads`."""
    state: dict[str, Any] = {"rows": [], "fleet": True, "live": "", "mirror_reads": []}

    async def fleet_at_cached(migration: int) -> bool:
        return bool(state["fleet"])

    async def insert(rows: list[dict[str, Any]]) -> None:
        state["rows"].extend(rows)

    async def live_mirror(org: str, namespace: str) -> str:
        state["mirror_reads"].append(namespace)
        return str(state["live"])

    monkeypatch.setattr(source_unread.instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(source_unread.store, "insert", insert)
    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    return state


async def _record(
    src: KnowledgeSource, noted: Mapping[Reason, Sequence[str]], *, mirror: str = ""
) -> Summary:
    """Flush a listing of `src` that noted each address of `noted` under its reason."""
    with source_unread.collecting(src) as col:
        for reason, addresses in noted.items():
            for address in addresses:
                source_unread.note(reason, address)
    return await source_unread.flush(col, listing_id="pass-1", mirror=mirror)


async def test_a_sample_bound_reached_across_reasons_truncates_the_part(
    world: dict[str, Any],
) -> None:
    """Fails when a part whose reasons each fit their own list, but not the sample
    together, says nothing was left out."""
    summary = await _record(
        _src(), {"excluded": _pages("excluded", 400), "not_member": _pages("not_member", 400)}
    )
    assert len(world["rows"]) == UNREAD_SAMPLE_MAX
    assert summary.shared.counts == {"excluded": 400, "not_member": 400}
    assert summary.shared.truncated


async def test_a_part_whose_every_address_is_stored_is_not_truncated(
    world: dict[str, Any],
) -> None:
    summary = await _record(_src(), {"excluded": _pages("excluded", 3)})
    assert len(world["rows"]) == 3 and not summary.shared.truncated
    assert (summary.shared.stored_rows, summary.private.stored_rows) == (3, 0)


async def test_a_listing_that_noted_no_address_asks_nothing_of_the_fleet(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a listing with nothing to store reads the fleet's migration mark."""

    async def fleet_at_cached(migration: int) -> bool:
        raise AssertionError("no row to store")

    monkeypatch.setattr(source_unread.instances, "fleet_at_cached", fleet_at_cached)
    summary = await _record(_src(access=MIRRORED_ACCESS), {})
    assert world["rows"] == [] and summary.shared == summary.private == Part()
    assert world["mirror_reads"] == []


async def test_a_source_that_reads_private_channels_keeps_its_sample_in_the_live_mirror(
    world: dict[str, Any],
) -> None:
    """Fails when a channel of a Slack source that reads private channels, whose ids no
    reader of the namespace learns from it, reaches the shared part, though its copies
    are shown to every reader of the namespace, or when its sample, which no turn writes
    into a mirror, is left out of the namespace's live mirror."""
    world["live"] = MIRROR
    chat = _src(kind="slack", kind_options={"private_channels": {"access": "namespace"}})
    summary = await _record(chat, {"not_member": ["slack://T0123/G0123456/"]})
    assert summary.shared == Part()
    assert summary.private == Part(counts={"not_member": 1}, stored_rows=1)
    assert [(r["namespace"], r["item_private"]) for r in world["rows"]] == [(MIRROR, True)]
    assert world["mirror_reads"] == ["handbook"]


async def test_a_mirrored_source_s_record_holds_what_its_listing_noted_and_no_stale_copy(
    world: dict[str, Any],
) -> None:
    """Fails when a mirrored source's record counts a copy under `acl_stale`, though the
    listing it records is the evidence its copies' access lists carry, or stores its rows
    outside its mirror."""
    summary = await _record(
        _src(access=MIRRORED_ACCESS), {"excluded": _pages("excluded", 2)}, mirror=MIRROR
    )
    assert summary.private == Part(counts={"excluded": 2}, stored_rows=2)
    assert summary.shared == Part()
    assert [(r["namespace"], r["item_private"]) for r in world["rows"]] == [(MIRROR, True)] * 2
    assert world["mirror_reads"] == []  # the turn's mirror is the one


async def test_the_private_part_stores_no_row_and_is_truncated_when_the_namespace_has_no_mirror(
    world: dict[str, Any],
) -> None:
    """Fails when a private part stores its addresses outside a mirror, or leaves its part
    saying nothing was left out."""
    chat = _src(kind="slack", kind_options={"private_channels": {"access": "namespace"}})
    summary = await _record(chat, {"excluded": _pages("excluded", 2)})
    assert world["rows"] == [] and summary.shared == Part()
    assert summary.private.counts == {"excluded": 2} and summary.private.truncated
    assert summary.private.stored_rows == 0


async def test_before_every_replica_runs_the_migration_a_part_with_addresses_is_truncated(
    world: dict[str, Any],
) -> None:
    world["fleet"] = False
    summary = await _record(_src(), {"excluded": _pages("excluded", 2)})
    assert world["rows"] == [] and summary.shared.truncated
    assert not summary.private.truncated  # nothing noted, nothing left out


async def test_a_reason_the_listing_could_not_note_whole_is_uncounted_in_both_parts(
    world: dict[str, Any],
) -> None:
    """Fails when a reason noted uncounted keeps a count in either part."""

    async def flush(src: KnowledgeSource) -> Summary:
        with source_unread.collecting(src) as col:
            source_unread.note("excluded", "https://docs.example.com/a")
            source_unread.note("not_member", "https://docs.example.com/b")
            source_unread.note_uncounted("excluded")
        return await source_unread.flush(col, listing_id="pass-1", mirror=MIRROR)

    summary = await flush(_src())
    assert summary.shared.counts == {"not_member": 1}
    assert summary.shared.uncounted == summary.private.uncounted == ("excluded",)
    assert summary.private.counts == {}
    summary = await flush(_src(access=MIRRORED_ACCESS))
    assert summary.private.counts == {"not_member": 1}
    assert summary.private.uncounted == summary.shared.uncounted == ("excluded",)
    assert summary.shared.counts == {}


def test_each_row_is_its_tables_columns() -> None:
    """FINAL serves a row's newest version whole: a column the builder leaves out lands its
    DEFAULT over the stored value."""
    entry = Entry("excluded", "https://docs.example.com/a", "channel:C1", "r-1")
    row = store.unread_row(_src(), "pass-1", entry, namespace=MIRROR, at=SEEN_AT)
    schema = set(column_names("knowledge_source_unread")) - {"version"}
    assert set(row) == schema, set(row) ^ schema
    # A row is private exactly when it is not under the source's namespace.
    shared = store.unread_row(_src(), "pass-1", entry, namespace="handbook", at=SEEN_AT)
    assert (row["item_private"], shared["item_private"]) == (True, False)
