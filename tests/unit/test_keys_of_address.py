"""`person_identity.keys_of_address`: a person address the caller can read gives the keys
its records hold and those of the records that count as their holders (one hop), what a
filter by that address matches; an address of no readable person record gives none."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.memory.app import person_identity
from server.memory.domain.person_identity import PersonIdentity
from tests.unit.person_records import HOLDERS, ORG, People, Rec, install
from tests.unit.principals import acting_as, principal


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> Iterator[People]:
    with acting_as(principal("viewer", namespaces=("people", "people-hr"))):
        yield install(monkeypatch)


async def test_a_readable_record_gives_its_keys_and_the_hop(people: People) -> None:
    ana = Rec("people", "ana", "stream:chat", 0, ("k-work",))
    both = Rec("people-hr", "e7", "stream:directory", 3, ("k-work", "k-home"))
    reused = [Rec("people", f"x{n}", "stream:mail", n, ("k-work", "k-desk")) for n in (1, 2)]
    people.records += [ana, both, *reused]
    got = await person_identity.keys_of_address(ORG, ana.address)
    # the records of one origin that share k-work in one namespace hold no hop for it
    assert got == PersonIdentity(("k-home", "k-work"))
    (read,) = people.holders_reads()
    assert read["keys"] == ["k-work"]


async def test_a_record_with_no_key_gives_no_keys(people: People) -> None:
    named = Rec("people", "bea", "stream:tracker", 0, ())
    people.records.append(named)
    assert await person_identity.keys_of_address(ORG, named.address) == PersonIdentity()
    assert people.holders_reads() == []


@pytest.mark.parametrize(
    "address",
    [
        "entity:person/e7",  # in a namespace the caller cannot read
        "entity:team/ana",  # a kind whose records are no people
        "entity:person/nobody",  # no record
        "https://example.com/ana",  # no entity address
    ],
)
async def test_an_address_of_no_readable_person_record_gives_none(
    people: People, address: str
) -> None:
    people.records += [
        Rec("people-hr", "e7", "stream:directory", 0, ("k-home",)),
        Rec("people", "ana", "stream:chat", 0, ("k-work",), kind="team"),
    ]
    people.reach["people-hr"] = False
    assert await person_identity.keys_of_address(ORG, address) is None
    assert all(HOLDERS not in s.sql for s in people.ch.calls)
