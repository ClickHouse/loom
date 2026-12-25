"""Which active person-erasure entries hold a document's address, as `knowledge.source.locate`
reads them: each address hashed as the entries hash it, its holders oldest first, `whole`
when the entry keeps the document out whole and not when it keeps out only the person's
turns, and a refusal past the entry bound rather than a partial list."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch_params import fits
from server.erasure.app import speaker_entries
from server.erasure.app.speaker_entries import Holder
from server.knowledge.app.removal_audit import address_sha256
from server.settings import settings

A, B = "notion:page:1", "notion:page:2"
EARLY, LATE = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)


def test_each_address_answers_its_holders_oldest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict[str, Any] = {}

    async def entries_holding(org: str, ns: str, hashes: Any, *, limit: int) -> list[Any]:
        sent.update(org=org, ns=ns, hashes=list(hashes), limit=limit)
        return [
            {
                "entry_id": "sx_1",
                "created_at": EARLY,
                "whole_hits": [address_sha256(A)],
                "unit_hits": [],
            },
            {
                "entry_id": "sx_2",
                "created_at": LATE,
                "whole_hits": [],
                "unit_hits": [address_sha256(A), address_sha256(B)],
            },
        ]

    monkeypatch.setattr(speaker_entries.store, "entries_holding", entries_holding)
    held = asyncio.run(speaker_entries.holding("acme", "docs", [A, B, "notion:page:3"]))
    assert held == {
        A: (Holder("sx_1", EARLY, True), Holder("sx_2", LATE, False)),
        B: (Holder("sx_2", LATE, False),),
    }
    assert (sent["ns"], sent["hashes"]) == (
        "docs",
        sorted(address_sha256(a) for a in (A, B, "notion:page:3")),
    )
    assert sent["limit"] == settings.erasure_keep_out_max_entries + 1


def test_past_the_entry_bound_it_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    async def entries_holding(org: str, ns: str, hashes: Any, *, limit: int) -> list[Any]:
        row = {"created_at": EARLY, "whole_hits": [], "unit_hits": []}
        return [{**row, "entry_id": f"sx_{i}"} for i in range(limit)]

    monkeypatch.setattr(speaker_entries.store, "entries_holding", entries_holding)
    with pytest.raises(ValueError, match="erasure_keep_out_max_entries"):
        asyncio.run(speaker_entries.holding("acme", "docs", [A]))


def test_a_hash_column_that_is_not_a_list_of_strings_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def entries_holding(org: str, ns: str, hashes: Any, *, limit: int) -> list[Any]:
        return [{"entry_id": "sx", "created_at": EARLY, "whole_hits": None, "unit_hits": []}]

    monkeypatch.setattr(speaker_entries.store, "entries_holding", entries_holding)
    with pytest.raises(ValueError, match="list of strings"):
        asyncio.run(speaker_entries.holding("acme", "docs", [A]))


def test_the_hashes_are_bound_a_part_that_fits_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short addresses hash to longer values: 2,000 of them overflow one parameter, so the
    hashes go in parts that each fit it, every hash once, and an entry that holds a hash of
    each part counts once against the bound."""
    addresses = [f"notion:p{i}" for i in range(2_000)]
    by_hash = {address_sha256(a): a for a in addresses}
    assert fits(addresses) and not fits(sorted(by_hash))
    parts: list[list[str]] = []

    async def entries_holding(org: str, ns: str, hashes: Any, *, limit: int) -> list[Any]:
        assert fits(hashes)
        parts.append(list(hashes))
        row = {"entry_id": "sx_1", "created_at": EARLY, "whole_hits": [hashes[0]], "unit_hits": []}
        return [row]

    monkeypatch.setattr(speaker_entries.store, "entries_holding", entries_holding)
    monkeypatch.setattr(settings, "erasure_keep_out_max_entries", 1)
    held = asyncio.run(speaker_entries.holding("acme", "docs", addresses))
    assert len(parts) > 1
    assert sorted(h for part in parts for h in part) == sorted(by_hash)
    assert held == {by_hash[part[0]]: (Holder("sx_1", EARLY, True),) for part in parts}
