"""A full listing's record says a part is truncated exactly when an address it noted is
not stored: past the sample's bound across reasons, past the limit of the stale-copy read,
in the private part of a source with no mirror, and before every live replica runs the
table's migration; a part whose every noted address is stored is not. A reason the listing
could not note whole is uncounted in both parts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from server.knowledge.app import source_unread
from server.knowledge.domain.source_unread import UNREAD_SAMPLE_MAX, Reason, Summary
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource

MIRROR = "acl-0123456789abcdef01234567"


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
    `fleet`; the stale-copy read answers `stale` (its addresses and their total)."""
    state: dict[str, Any] = {"rows": [], "fleet": True, "stale": ([], 0)}

    async def fleet_at_cached(migration: int) -> bool:
        return bool(state["fleet"])

    async def insert(rows: list[dict[str, Any]]) -> None:
        state["rows"].extend(rows)

    async def stale_copies(*_args: Any, **_kwargs: Any) -> tuple[list[str], int]:
        return state["stale"]

    monkeypatch.setattr(source_unread.machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(source_unread.store, "insert", insert)
    monkeypatch.setattr(source_unread.store, "stale_copies", stale_copies)
    return state


async def _record(
    src: KnowledgeSource,
    noted: Mapping[Reason, Sequence[str]],
    *,
    private: Sequence[str] = (),
    mirror: str = "",
) -> Summary:
    """Flush a listing of `src` that noted each address of `noted` under its reason, and
    each of `private` under `excluded` as a private item's."""
    with source_unread.collecting(src) as col:
        for reason, addresses in noted.items():
            for address in addresses:
                source_unread.note(reason, address)
        for address in private:
            source_unread.note("excluded", address, item_private=True)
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


async def test_stale_copies_past_the_read_s_limit_truncate_the_private_part(
    world: dict[str, Any],
) -> None:
    """Fails when the copies past the stale-copy read's limit are counted but the part
    says its sample holds every one."""
    world["stale"] = (_pages("stale", UNREAD_SAMPLE_MAX), 1200)
    summary = await _record(_src(access=MIRRORED_ACCESS), {}, mirror=MIRROR)
    assert summary.private.counts == {"acl_stale": 1200} and summary.private.truncated
    assert {r["namespace"] for r in world["rows"]} == {MIRROR}
    assert len(world["rows"]) == UNREAD_SAMPLE_MAX
    world["stale"] = (_pages("stale", 3), 3)
    assert not (await _record(_src(access=MIRRORED_ACCESS), {}, mirror=MIRROR)).private.truncated


async def test_the_private_part_of_a_source_with_no_mirror_stores_no_row_and_is_truncated(
    world: dict[str, Any],
) -> None:
    """Fails when a private item's address of a source with no mirror, which no row
    keeps, leaves its part saying nothing was left out, or truncates the shared part."""
    summary = await _record(
        _src(), {"excluded": _pages("excluded", 2)}, private=_pages("private", 1)
    )
    assert [r["item_private"] for r in world["rows"]] == [False, False]
    assert summary.private.counts == {"excluded": 1} and summary.private.truncated
    assert not summary.shared.truncated


async def test_before_every_replica_runs_the_migration_a_part_with_addresses_is_truncated(
    world: dict[str, Any],
) -> None:
    world["fleet"] = False
    summary = await _record(_src(), {"excluded": _pages("excluded", 2)})
    assert world["rows"] == [] and summary.shared.truncated
    assert not summary.private.truncated  # nothing noted, nothing left out


async def test_a_reason_the_listing_could_not_note_whole_is_uncounted_in_both_parts(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reason noted uncounted keeps a count in either part, or replaces the
    reason a failed stale-copy read leaves uncounted."""

    async def flush(src: KnowledgeSource) -> Summary:
        with source_unread.collecting(src) as col:
            source_unread.note("excluded", "https://docs.example.com/a")
            source_unread.note("not_member", "https://docs.example.com/b")
            source_unread.note("excluded", "https://docs.example.com/c", item_private=True)
            source_unread.note_uncounted("excluded")
        return await source_unread.flush(col, listing_id="pass-1", mirror=MIRROR)

    summary = await flush(_src())
    assert summary.shared.counts == {"not_member": 1}
    assert summary.shared.uncounted == summary.private.uncounted == ("excluded",)
    assert summary.private.counts == {}

    async def unreadable(*_args: Any, **_kwargs: Any) -> tuple[list[str], int]:
        raise RuntimeError("down")

    monkeypatch.setattr(source_unread.store, "stale_copies", unreadable)
    summary = await flush(_src(access=MIRRORED_ACCESS))
    assert summary.private.counts == {"not_member": 1}
    assert summary.private.uncounted == ("excluded", "acl_stale")
    assert summary.shared.uncounted == ("excluded",) and summary.shared.counts == {}
