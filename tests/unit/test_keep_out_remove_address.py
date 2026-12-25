"""`erasure.suppressions_remove` with `address`: one document an entry keeps out whole let
back in. The link's resolution and the entries holding its address are faked; each refusal
is a 422 in its own words that removes nothing, in a fixed order, the entry's next version
is built from the entry read after the link's reads, and the audit row holds the entry id
and the address's hash only."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, NotFoundError, ValidationError
from server.erasure.api.models_speaker import ErasureSuppressionsRemoveInput
from server.erasure.app import speaker_entries, suppressions
from server.erasure.app.speaker_entries import Holder
from server.erasure.domain import keep_out
from server.erasure.store import speaker_suppressions as store
from server.knowledge.app import source_locate
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.source_locate import Resolved
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.source_locate import UNRECOGNISED_WORDS
from server.knowledge.domain.sources import mirror_uri
from server.observability.event_args import bounded_error

ORG = "acme"
NS = "eng"
ENTRY = "sx_0123456789ab"
OTHER = "sx_ba9876543210"
LINK = "https://wiki.example.com/p/1"
WIKI = "wiki:page:1"
SITEMAP = "https://example.com/handbook/p1"
DEC_3 = datetime(2026, 12, 3, 10, 12)
# A worker source's copy: the entries hold it at its namespace address, and a mirrored
# source stores it with its own suffix.
WORKER = "0b7e3c1a-5d2f-4e8a-9c6b-1f2a3b4c5d6e"
COPY = assigned_uri(WORKER, "handbook/p1")
MIRRORED_COPY = mirror_uri(COPY, WORKER)


def _row(state: str = "active", *added: str) -> dict[str, Any]:
    return {"entry_id": ENTRY, "state": state, "added_sha256": [address_sha256(a) for a in added]}


class World:
    """What the handler reads and writes, recorded in order. `rows` answers the entry's
    reads in turn, the last one every read after it."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any] | None] = [_row("active", WIKI, SITEMAP)]
        self.written: Any = None
        self.resolved = Resolved(addresses=((("wiki", WIKI),)), unrecognised="", listing_only=())
        self.holders: dict[str, tuple[Holder, ...]] = {WIKI: (Holder(ENTRY, DEC_3, whole=True),)}
        self.overfull = False
        self.calls: list[tuple[str, Any]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def entry(org: str, namespace: str, entry_id: str, **kw: Any) -> Any:
        w.calls.append(("entry", entry_id))
        return w.rows.pop(0) if len(w.rows) > 1 else w.rows[0]

    async def resolve_entry(org: str, namespace: str, given: str) -> Resolved:
        w.calls.append(("resolve", given))
        return w.resolved

    async def holding(org: str, namespaces: Any, addresses: Any) -> Any:
        w.calls.append(("holding", list(addresses)))
        if w.overfull:
            raise ValueError("past the cap")
        return {a: w.holders[a] for a in addresses if a in w.holders}

    async def remove_address(
        org: str, namespace: str, row: Any, at: str, *, by: str, **kw: Any
    ) -> None:
        w.calls.append(("remove_address", at))
        w.written = row

    monkeypatch.setattr(store, "entry", entry)
    monkeypatch.setattr(store, "remove_address", remove_address)
    monkeypatch.setattr(source_locate, "resolve_entry", resolve_entry)
    monkeypatch.setattr(speaker_entries, "holding", holding)
    monkeypatch.setattr(suppressions, "writer_actor", lambda: "human:dana@acme.com")
    return w


async def _let_back(confirm: str, address: str = LINK) -> Any:
    return await suppressions.handle_erasure_suppressions_remove(
        ErasureSuppressionsRemoveInput(
            org=ORG, namespace=NS, entry_id=ENTRY, confirm=confirm, address=address
        )
    )


async def _refused(confirm: str = LINK, address: str = LINK) -> dict[str, Any]:
    with pytest.raises(ValidationError) as refused:
        await _let_back(confirm, address)
    detail = refused.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED"
    return detail


def _wrote(w: World) -> bool:
    return any(name == "remove_address" for name, _ in w.calls)


async def test_the_address_held_whole_is_let_back(world: World) -> None:
    out = await _let_back(LINK)
    assert (out.removed, out.returns, out.address) == (True, suppressions.LET_BACK, WIKI)
    assert world.calls == [
        ("entry", ENTRY),
        ("resolve", LINK),
        ("holding", [WIKI]),
        ("entry", ENTRY),
        ("remove_address", address_sha256(WIKI)),
    ]


async def test_the_version_is_built_from_the_entry_read_after_the_links_reads(
    world: World,
) -> None:
    """Another let-back took the sitemap copy out while the link was read: the version
    carries that, rather than the entry as first read."""
    later = _row("active", WIKI)
    world.rows = [_row("active", WIKI, SITEMAP), later]
    await _let_back(LINK)
    assert world.written is later


@pytest.mark.parametrize(
    ("later", "removed"),
    [
        # Removed whole while the link was read: nothing is let back, nothing written.
        (_row("removed", WIKI), False),
        # Another let-back of the same address landed first.
        (_row("active", SITEMAP), None),
    ],
)
async def test_an_entry_changed_while_the_link_was_read_writes_nothing(
    world: World, later: dict[str, Any], removed: bool | None
) -> None:
    world.rows = [_row("active", WIKI, SITEMAP), later]
    if removed is None:
        detail = await _refused()
        assert (detail["reason"], detail["entry_id"]) == ("address_not_kept_out", ENTRY)
    else:
        out = await _let_back(LINK)
        assert (out.removed, out.address) == (removed, "")
    assert not _wrote(world)


async def test_the_entry_id_as_the_confirmation_is_refused_before_any_read(world: World) -> None:
    detail = await _refused(confirm=ENTRY)
    assert detail["reason"] == "confirm_is_entry_id"
    assert detail["message"] == keep_out.CONFIRM_IS_ENTRY_ID
    assert world.calls == []


async def test_a_confirmation_other_than_the_address_is_refused_before_any_read(
    world: World,
) -> None:
    detail = await _refused(confirm=WIKI)
    assert detail["reason"] == "confirm_required"
    assert world.calls == []


@pytest.mark.parametrize(
    "resolved",
    [
        Resolved(addresses=(), unrecognised="link not recognised", listing_only=()),
        # A match answered with its listing state alone carries no address.
        Resolved(addresses=(), unrecognised="", listing_only=("eng-chat",)),
    ],
)
async def test_a_link_that_resolves_to_no_address_is_not_recognised(
    world: World, resolved: Resolved
) -> None:
    world.resolved = resolved
    detail = await _refused()
    assert (detail["reason"], detail["message"]) == ("link_not_recognised", UNRECOGNISED_WORDS)
    assert not _wrote(world)


async def test_a_link_with_two_copies_is_refused_naming_both_even_when_one_is_not_held(
    world: World,
) -> None:
    world.resolved = Resolved(
        addresses=(("wiki", WIKI), ("sitemap", SITEMAP)), unrecognised="", listing_only=()
    )
    world.holders = {SITEMAP: (Holder(ENTRY, DEC_3, whole=True),)}
    with pytest.raises(ValidationError) as refused:
        await _let_back(LINK)
    detail = refused.value.to_detail()
    assert detail["reason"] == "link_ambiguous"
    assert detail["addresses"] == sorted([WIKI, SITEMAP])
    assert detail["message"] == keep_out.LINK_AMBIGUOUS.format(addresses=f"'{SITEMAP}', '{WIKI}'")
    # A failed call's ledger row keeps the message with quoted text removed: no address.
    _, kept = bounded_error(refused.value)
    assert SITEMAP not in kept and WIKI not in kept
    assert not _wrote(world) and not any(name == "holding" for name, _ in world.calls)
    # The sitemap copy's own address lets it back.
    world.resolved = Resolved(addresses=(("sitemap", SITEMAP),), unrecognised="", listing_only=())
    out = await _let_back(SITEMAP, SITEMAP)
    assert out.address == SITEMAP
    assert world.calls[-1] == ("remove_address", address_sha256(SITEMAP))


async def test_addresses_too_long_to_list_together_are_counted(world: World) -> None:
    long = [f"https://example.com/{c * 1500}" for c in "ab"]
    world.resolved = Resolved(
        addresses=tuple(("sitemap", a) for a in long), unrecognised="", listing_only=()
    )
    with pytest.raises(ValidationError) as refused:
        await _let_back(LINK)
    detail = refused.value.to_detail()
    assert detail["message"] == keep_out.LINK_AMBIGUOUS_COUNTED.format(count=2)
    assert detail["addresses"] == long
    assert not any(a in bounded_error(refused.value)[1] for a in long)


async def test_a_mirrored_copy_is_let_back_at_the_address_the_entries_hold(
    world: World,
) -> None:
    """Check a link answers a mirrored worker copy's stored address and reads its holders
    without the suffix: the let-back checks, removes and audits the same unsuffixed address,
    and answers the stored one."""
    world.rows = [_row("active", COPY)]
    world.resolved = Resolved(
        addresses=(("handbook", MIRRORED_COPY),), unrecognised="", listing_only=()
    )
    world.holders = {COPY: (Holder(ENTRY, DEC_3, whole=True),)}
    request = ErasureSuppressionsRemoveInput(
        org=ORG, namespace=NS, entry_id=ENTRY, confirm=MIRRORED_COPY, address=MIRRORED_COPY
    )
    out = await suppressions.handle_erasure_suppressions_remove(request)
    assert (out.removed, out.address) == (True, MIRRORED_COPY)
    assert world.calls[2:] == [
        ("holding", [COPY]),
        ("entry", ENTRY),
        ("remove_address", address_sha256(COPY)),
    ]
    subject = suppressions.remove_audit_subject(request, out.model_dump())
    assert subject["address_sha256"] == address_sha256(COPY)


async def test_an_address_the_entry_does_not_hold_is_refused_naming_the_entry(
    world: World,
) -> None:
    world.holders = {WIKI: (Holder(OTHER, DEC_3, whole=True),)}
    detail = await _refused()
    assert (detail["reason"], detail["entry_id"]) == ("address_not_kept_out", ENTRY)
    assert detail["message"] == keep_out.NOT_KEPT_OUT.format(entry_id=ENTRY)
    assert not _wrote(world)


async def test_an_address_held_for_the_persons_words_alone_is_refused(world: World) -> None:
    world.holders = {WIKI: (Holder(ENTRY, DEC_3, whole=False),)}
    detail = await _refused()
    assert (detail["reason"], detail["message"]) == (
        "address_keeps_units",
        keep_out.ADDRESS_KEEPS_UNITS,
    )
    assert not _wrote(world)


async def test_more_holders_than_one_read_answers_is_a_503_that_removes_nothing(
    world: World,
) -> None:
    world.overfull = True
    with pytest.raises(BackendUnavailableError):
        await _let_back(LINK)
    assert not _wrote(world)


async def test_an_unknown_entry_is_not_found_and_a_removed_one_lets_nothing_back(
    world: World,
) -> None:
    world.rows = [None]
    with pytest.raises(NotFoundError):
        await _let_back(LINK)
    world.rows = [_row("removed", WIKI)]
    out = await _let_back(LINK)
    assert (out.removed, out.address) == (False, "")
    assert not _wrote(world) and not any(name == "resolve" for name, _ in world.calls)


async def test_the_audit_row_holds_the_entry_id_and_the_address_hash_only(world: World) -> None:
    request = ErasureSuppressionsRemoveInput(
        org=ORG, namespace=NS, entry_id=ENTRY, confirm=LINK, address=LINK
    )
    out = await suppressions.handle_erasure_suppressions_remove(request)
    subject = suppressions.remove_audit_subject(request, out.model_dump())
    assert subject == {"entry_id": ENTRY, "removed": True, "address_sha256": address_sha256(WIKI)}
    assert LINK not in str(subject) and WIKI not in str(subject)
    whole = ErasureSuppressionsRemoveInput(org=ORG, namespace=NS, entry_id=ENTRY, confirm=ENTRY)
    assert suppressions.remove_audit_subject(whole, {"removed": True}) == {
        "entry_id": ENTRY,
        "removed": True,
    }
