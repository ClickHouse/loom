"""Who a decision's people fields name: a sent value keyed only when it names a person
verifiably, and each keyed person served as the reader's own person address, one lookup
for a page."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import decision_people_resolve as resolve
from server.memory.app import entity_read, person_identity
from server.memory.domain.decision_people import People, PeopleAddresses, PersonRef, unlinked
from server.memory.domain.person_identity import PERSON_KEYS_MAX, PersonIdentity
from server.observability import degradations

ORG = "acme"


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The person identity reads: `verified` maps an email an account holds verified to its
    keys, `records` a person address the caller reads to its keys, `names` a person
    address to its record's display names; `asked` keeps every lookup made, `fail` makes
    each raise."""
    state = SimpleNamespace(verified={}, records={}, names={}, asked=[], fail=None, pages=[])

    async def identify_principal(org: str, subject: str, **_: Any) -> PersonIdentity:
        state.asked.append(("email", subject))
        if state.fail:
            raise state.fail
        return PersonIdentity(state.verified.get(subject, ()))

    async def keys_of_address(org: str, address: str) -> PersonIdentity | None:
        state.asked.append(("address", address))
        if state.fail:
            raise state.fail
        keys = state.records.get(address)
        return None if keys is None else PersonIdentity(keys)

    async def addresses(org: str, identities: Sequence[PersonIdentity]) -> list[str | None]:
        state.pages.append([i.keys for i in identities])
        if state.fail:
            raise state.fail
        return [f"entity:person/{i.keys[0]}" if i.keys[0] != "shared" else None for i in identities]

    async def served_records(org: str, found: Sequence[str]) -> dict[str, Any]:
        state.asked += [("record", a) for a in found]
        return {
            a: SimpleNamespace(record=SimpleNamespace(names=state.names[a]))
            for a in found
            if a in state.names
        }

    monkeypatch.setattr(person_identity, "identify_principal", identify_principal)
    monkeypatch.setattr(person_identity, "keys_of_address", keys_of_address)
    monkeypatch.setattr(person_identity, "addresses", addresses)
    monkeypatch.setattr(entity_read, "served_records", served_records)
    return state


def _identify(*values: str) -> tuple[dict[str, PersonRef], list[str]]:
    async def run() -> tuple[dict[str, PersonRef], list[str]]:
        with degradations.scoped():
            return await resolve.identify_sent(ORG, values), degradations.current()

    return asyncio.run(run())


def test_an_email_an_account_holds_verified_is_keyed_under_the_person_s_name(directory) -> None:
    """Fails when a verified email is stored as the name, where the person's record the
    caller reads names them."""
    directory.verified = {"ana@example.com": ("k1", "k2")}
    directory.names = {"entity:person/k1": ("Ana Ruiz", "A. Ruiz")}
    refs, notes = _identify("ana@example.com")
    assert refs == {"ana@example.com": PersonRef("Ana Ruiz", ("k1", "k2"))}
    assert directory.pages == [[("k1", "k2")]]
    assert directory.asked == [("email", "ana@example.com"), ("record", "entity:person/k1")]
    assert notes == []


def test_a_person_address_the_caller_reads_is_keyed_under_the_person_s_name(directory) -> None:
    directory.records = {"entity:person/ana": ("k1",)}
    directory.names = {"entity:person/ana": ("Ana Ruiz",)}
    refs, _ = _identify("entity:person/ana")
    assert refs == {"entity:person/ana": PersonRef("Ana Ruiz", ("k1",))}
    assert sorted(directory.asked) == [
        ("address", "entity:person/ana"),
        ("record", "entity:person/ana"),
    ]


def test_a_keyed_person_no_readable_record_names_keeps_the_value_sent(directory) -> None:
    directory.verified = {"ana@example.com": ("k1",)}
    directory.records = {"entity:person/bob": ("k2",)}
    directory.names = {"entity:person/bob": ()}
    refs, notes = _identify("ana@example.com", "entity:person/bob")
    assert refs == {
        "ana@example.com": PersonRef("ana@example.com", ("k1",)),
        "entity:person/bob": PersonRef("entity:person/bob", ("k2",)),
    }
    assert notes == []


def test_what_names_no_person_verifiably_stays_a_name_and_is_unlinked(directory) -> None:
    """Fails when a name gains keys or is looked up, or an email no account holds verified
    or an address of no record the caller reads gains keys."""
    refs, notes = _identify("Ana Ruiz", "bob@example.com", "entity:person/hidden", "")
    assert refs == {
        "Ana Ruiz": PersonRef("Ana Ruiz"),
        "bob@example.com": PersonRef("bob@example.com"),
        "entity:person/hidden": PersonRef("entity:person/hidden"),
    }
    assert sorted(directory.asked) == [
        ("address", "entity:person/hidden"),
        ("email", "bob@example.com"),
        ("record", "entity:person/hidden"),
    ]
    assert directory.pages == []
    people = People(decision_maker=refs["Ana Ruiz"], owner=refs["bob@example.com"])
    assert unlinked(people) == ["decision_maker", "owner"] and notes == []
    keyed = People(decision_maker=PersonRef("Ana", ("k1",)), owner=PersonRef("team", group="g"))
    assert unlinked(keyed) == []


def test_a_person_s_keys_are_bounded(directory) -> None:
    """Fails when an address that reaches many keys stores a people tag for each of them."""
    many = tuple(f"k{i:03d}" for i in range(PERSON_KEYS_MAX + 5))
    directory.records = {"entity:person/ana": many}
    refs, _ = _identify("entity:person/ana")
    assert refs["entity:person/ana"].keys == many[:PERSON_KEYS_MAX]


def test_a_failed_lookup_keeps_the_name_and_says_so(directory) -> None:
    directory.fail = ConnectionError("directory")
    refs, notes = _identify("ana@example.com")
    assert refs == {"ana@example.com": PersonRef("ana@example.com")}
    assert notes == ["decision_people: person_unread (ConnectionError)"]


def _served(people: list[People]) -> tuple[list[PeopleAddresses], list[str]]:
    async def run() -> tuple[list[PeopleAddresses], list[str]]:
        with degradations.scoped():
            return await resolve.served_addresses(ORG, people), degradations.current()

    return asyncio.run(run())


def test_a_page_s_addresses_are_one_lookup_of_its_keyed_people(directory) -> None:
    """Fails when the addresses are looked up per row, a person twice, or a name at all."""
    ana, bob = PersonRef("Ana", ("ka",)), PersonRef("Bob", ("kb",))
    page = [
        People(decision_maker=ana, owner=bob),
        People(decision_maker=PersonRef("claude"), owner=ana),
        People(decision_maker=PersonRef("Eve", ("shared",))),
        People(),
    ]
    found, notes = _served(page)
    assert directory.pages == [[("ka",), ("kb",), ("shared",)]] and notes == []
    assert found == [
        PeopleAddresses("entity:person/ka", "entity:person/kb"),
        PeopleAddresses(None, "entity:person/ka"),
        PeopleAddresses(),
        PeopleAddresses(),
    ]


def test_a_page_with_no_keyed_person_makes_no_lookup(directory) -> None:
    found, _ = _served([People(decision_maker=PersonRef("claude"), owner=PersonRef("Ana"))])
    assert found == [PeopleAddresses()] and directory.pages == []


def test_a_failed_address_lookup_serves_none_and_says_so(directory) -> None:
    directory.fail = ConnectionError("holders")
    found, notes = _served([People(owner=PersonRef("Ana", ("ka",)))])
    assert found == [PeopleAddresses()]
    assert notes == ["decision_people: person_unread (ConnectionError)"]
