"""`erasure.suppressions_remove` with `address`: one document an entry keeps out whole let
back in. The link's resolution and the entry's store are faked; each refusal is a 422 in
its own words that removes nothing, in a fixed order, a resolution that cannot read
answers its 503 with nothing removed, the entry's next version is built from the entry
read after the link's reads under the entry's claim, which every Remove of the entry
takes, and the audit row holds the entry id and the address's hash only."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import leases
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.erasure.api.models_speaker import ErasureSuppressionsRemoveInput
from server.erasure.app import suppressions
from server.erasure.domain import keep_out
from server.erasure.store import speaker_suppressions as store
from server.knowledge.app import source_locate
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.source_locate import Resolved
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.source_locate import UNRECOGNISED_WORDS
from server.knowledge.domain.sources import mirror_uri
from server.observability.event_args import bounded_error
from tests.unit.claims_fake import memory_claims

ORG = "acme"
NS = "eng"
ENTRY = "sx_0123456789ab"
LINK = "https://wiki.example.com/p/1"
WIKI = "wiki:page:1"
SITEMAP = "https://example.com/handbook/p1"
# A worker source's copy: the entries hold it at its namespace address, and a mirrored
# source stores it with its own suffix.
WORKER = "0b7e3c1a-5d2f-4e8a-9c6b-1f2a3b4c5d6e"
COPY = assigned_uri(WORKER, "handbook/p1")
MIRRORED_COPY = mirror_uri(COPY, WORKER)


def _row(
    state: str = "active", added: tuple[str, ...] = (), units: tuple[str, ...] = ()
) -> dict[str, Any]:
    return {
        "entry_id": ENTRY,
        "state": state,
        "added_sha256": [address_sha256(a) for a in added],
        "unit_sha256": [address_sha256(a) for a in units],
    }


_UNCHANGED = object()


class World:
    """The entry as stored, what the link resolves to, and each write. `during_link`, when
    set, is what the entry becomes while the link is read; `unread`, when set, is what
    resolving the link raises; `slow_write` keeps a let-back's insert in flight until
    another call has had its chance to run."""

    def __init__(self) -> None:
        self.stored: dict[str, Any] | None = _row(added=(WIKI, SITEMAP))
        self.during_link: Any = _UNCHANGED
        self.resolved = Resolved(addresses=((("wiki", WIKI),)), unrecognised="", listing_only=())
        self.unread: Exception | None = None
        self.written: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[str] = []
        self.slow_write = False
        self.writing = asyncio.Event()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    memory_claims(monkeypatch)

    async def entry(org: str, namespace: str, entry_id: str, **kw: Any) -> Any:
        w.calls.append("entry")
        return None if w.stored is None else dict(w.stored)

    async def resolve_entry(org: str, namespace: str, given: str) -> Resolved:
        w.calls.append("resolve")
        if w.unread is not None:
            raise w.unread
        if w.during_link is not _UNCHANGED:
            w.stored = w.during_link
        return w.resolved

    async def remove_address(
        org: str, namespace: str, row: Any, at: str, *, by: str, **kw: Any
    ) -> None:
        w.written.append((at, row))
        if w.slow_write:
            w.writing.set()
            await asyncio.sleep(0.05)
        w.stored = {**row, "added_sha256": [h for h in row["added_sha256"] if h != at]}

    async def mark_removed(org: str, namespace: str, row: Any, *, by: str, **kw: Any) -> None:
        w.stored = {**row, "state": "removed"}

    monkeypatch.setattr(store, "entry", entry)
    monkeypatch.setattr(store, "remove_address", remove_address)
    monkeypatch.setattr(store, "mark_removed", mark_removed)
    monkeypatch.setattr(source_locate, "resolve_entry", resolve_entry)
    monkeypatch.setattr(suppressions, "writer_actor", lambda: "human:dana@acme.com")
    return w


async def _let_back(confirm: str, address: str = LINK) -> Any:
    return await suppressions.handle_erasure_suppressions_remove(
        ErasureSuppressionsRemoveInput(
            org=ORG, namespace=NS, entry_id=ENTRY, confirm=confirm, address=address
        )
    )


async def _remove_whole() -> Any:
    return await suppressions.handle_erasure_suppressions_remove(
        ErasureSuppressionsRemoveInput(org=ORG, namespace=NS, entry_id=ENTRY, confirm=ENTRY)
    )


async def _refused(confirm: str = LINK, address: str = LINK) -> dict[str, Any]:
    with pytest.raises(ValidationError) as refused:
        await _let_back(confirm, address)
    detail = refused.value.to_detail()
    assert detail["code"] == "VALIDATION_FAILED"
    return detail


async def test_the_address_held_whole_is_let_back(world: World) -> None:
    before = dict(world.stored or {})
    out = await _let_back(LINK)
    assert (out.removed, out.returns, out.address) == (True, suppressions.LET_BACK, WIKI)
    assert world.written == [(address_sha256(WIKI), before)]
    assert world.stored == _row(added=(SITEMAP,))


async def test_the_version_is_built_from_the_entry_read_after_the_links_reads(
    world: World,
) -> None:
    """Another let-back took the sitemap copy out while the link was read: the version
    carries that, rather than the entry as first read."""
    world.during_link = _row(added=(WIKI,))
    await _let_back(LINK)
    assert world.written == [(address_sha256(WIKI), _row(added=(WIKI,)))]
    assert world.stored == _row()


@pytest.mark.parametrize(
    ("later", "removed"),
    [
        # Removed whole while the link was read: nothing is let back, nothing written.
        (_row("removed", added=(WIKI,)), False),
        # Another let-back of the same address landed first.
        (_row(added=(SITEMAP,)), None),
    ],
)
async def test_an_entry_changed_while_the_link_was_read_writes_nothing(
    world: World, later: dict[str, Any], removed: bool | None
) -> None:
    world.during_link = later
    if removed is None:
        detail = await _refused()
        assert (detail["reason"], detail["entry_id"]) == ("address_not_kept_out", ENTRY)
    else:
        out = await _let_back(LINK)
        assert (out.removed, out.address) == (removed, "")
    assert world.written == []


async def test_a_whole_entry_remove_waits_for_a_let_back_and_removes_what_it_wrote(
    world: World,
) -> None:
    """A Remove of the whole entry sent while a let-back's insert is in flight reads the
    entry once that insert ends: the entry ends removed, never active again with the
    let-back's row."""
    world.slow_write = True

    async def remove_while_written() -> Any:
        await world.writing.wait()
        return await _remove_whole()

    let_back, whole = await asyncio.gather(_let_back(LINK), remove_while_written())
    assert (let_back.removed, whole.removed) == (True, True)
    assert world.stored == _row("removed", added=(SITEMAP,))


async def test_another_remove_holding_the_entrys_claim_answers_busy_and_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def held_elsewhere(name: str, **kw: Any) -> None:
        return None

    monkeypatch.setattr(leases, "take", held_elsewhere)
    before = dict(world.stored or {})
    for remove in (_let_back(LINK), _remove_whole()):
        with pytest.raises(OverloadedError) as busy:
            await remove
        assert busy.value.to_detail()["retry_after_s"] == 1
    assert world.written == [] and world.stored == before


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
    assert world.written == []


async def test_a_link_whose_resolution_cannot_read_answers_503_and_removes_nothing(
    world: World,
) -> None:
    """A read of the link's resolution that fails, or more entries holding its addresses
    than `erasure_keep_out_max_entries`, raises its BackendUnavailableError: the let-back
    answers it with no write, and the entry stays as stored."""
    world.unread = BackendUnavailableError("a read that decides the answer failed")
    before = dict(world.stored or {})
    with pytest.raises(BackendUnavailableError) as unread:
        await _let_back(LINK)
    assert unread.value.to_detail()["code"] == "BACKEND_UNAVAILABLE"
    assert world.calls == ["entry", "resolve"]
    assert world.written == [] and world.stored == before


async def test_a_link_with_two_copies_is_refused_naming_both_even_when_one_is_not_held(
    world: World,
) -> None:
    world.stored = _row(added=(SITEMAP,))
    world.resolved = Resolved(
        addresses=(("wiki", WIKI), ("sitemap", SITEMAP)), unrecognised="", listing_only=()
    )
    with pytest.raises(ValidationError) as refused:
        await _let_back(LINK)
    detail = refused.value.to_detail()
    assert detail["reason"] == "link_ambiguous"
    assert detail["addresses"] == sorted([WIKI, SITEMAP])
    assert detail["message"] == keep_out.LINK_AMBIGUOUS.format(addresses=f"'{SITEMAP}', '{WIKI}'")
    # A failed call's ledger row keeps the message with quoted text removed: no address.
    _, kept = bounded_error(refused.value)
    assert SITEMAP not in kept and WIKI not in kept
    assert world.written == []
    # The sitemap copy's own address lets it back.
    world.resolved = Resolved(addresses=(("sitemap", SITEMAP),), unrecognised="", listing_only=())
    out = await _let_back(SITEMAP, SITEMAP)
    assert out.address == SITEMAP
    assert [at for at, _ in world.written] == [address_sha256(SITEMAP)]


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
    """Check a link answers a mirrored worker copy's stored address, and the entries hold
    it without the suffix: the let-back checks, removes and audits the unsuffixed address,
    and answers the stored one."""
    world.stored = _row(added=(COPY,))
    world.resolved = Resolved(
        addresses=(("handbook", MIRRORED_COPY),), unrecognised="", listing_only=()
    )
    request = ErasureSuppressionsRemoveInput(
        org=ORG, namespace=NS, entry_id=ENTRY, confirm=MIRRORED_COPY, address=MIRRORED_COPY
    )
    out = await suppressions.handle_erasure_suppressions_remove(request)
    assert (out.removed, out.address) == (True, MIRRORED_COPY)
    assert [at for at, _ in world.written] == [address_sha256(COPY)]
    subject = suppressions.remove_audit_subject(request, out.model_dump())
    assert subject["address_sha256"] == address_sha256(COPY)


async def test_an_address_the_entry_does_not_hold_is_refused_naming_the_entry(
    world: World,
) -> None:
    world.stored = _row(added=(SITEMAP,))
    detail = await _refused()
    assert (detail["reason"], detail["entry_id"]) == ("address_not_kept_out", ENTRY)
    assert detail["message"] == keep_out.NOT_KEPT_OUT.format(entry_id=ENTRY)
    assert world.written == []


async def test_an_address_held_for_the_persons_words_alone_is_refused(world: World) -> None:
    world.stored = _row(added=(SITEMAP,), units=(WIKI,))
    detail = await _refused()
    assert (detail["reason"], detail["message"]) == (
        "address_keeps_units",
        keep_out.ADDRESS_KEEPS_UNITS,
    )
    assert world.written == []


async def test_an_address_held_whole_and_for_the_persons_words_is_let_back_whole(
    world: World,
) -> None:
    """The document comes back; the hash of its units stays, so the person's words stay
    out of it."""
    world.stored = _row(added=(WIKI,), units=(WIKI,))
    out = await _let_back(LINK)
    assert out.removed
    assert world.stored == _row(units=(WIKI,))


async def test_an_unknown_entry_is_not_found_and_a_removed_one_lets_nothing_back(
    world: World,
) -> None:
    world.stored = None
    with pytest.raises(NotFoundError):
        await _let_back(LINK)
    world.stored = _row("removed", added=(WIKI,))
    out = await _let_back(LINK)
    assert (out.removed, out.address) == (False, "")
    assert world.written == [] and "resolve" not in world.calls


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
