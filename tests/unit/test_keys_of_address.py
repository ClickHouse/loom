"""`person_identity.keys_of_address`: a person address the caller can read gives the keys
whose identities count its record among their candidates, what a filter by that address
matches: the keys it counts as a holder of and those the records counted beside it count
as holders of (one hop). A key it holds but no identity reaches it by, one too many
records hold or one a reused address shares, is left out; an address of no readable
person record gives none."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.memory.app import person_identity
from server.memory.domain.person_identity import HOLDERS_MAX, PersonIdentity
from tests.unit.person_records import HOLDERS, ORG, People, Rec, install
from tests.unit.principals import acting_as, principal


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> Iterator[People]:
    with acting_as(principal("viewer", namespaces=("people", "people-hr"))):
        yield install(monkeypatch)


async def test_a_readable_record_gives_the_keys_it_counts_for_and_the_hop(
    people: People,
) -> None:
    ana = Rec("people", "ana", "stream:chat", 0, ("k-ana", "k-work"))
    both = Rec("people-hr", "e7", "stream:directory", 3, ("k-ana", "k-home"))
    reused = [Rec("people", f"x{n}", "stream:mail", n, ("k-work", "k-desk")) for n in (1, 2)]
    people.records += [ana, both, *reused]
    got = await person_identity.keys_of_address(ORG, ana.address)
    # two records of one origin share k-work with ana in `people`, so no holder of it
    # counts and no identity reaches ana by it, nor by k-desk beyond it
    assert got == PersonIdentity(("k-ana", "k-home"))
    assert [r["keys"] for r in people.holders_reads()] == [["k-ana", "k-work"], ["k-home"]]
    assert await person_identity.addresses(ORG, [PersonIdentity(("k-work",))]) == [None]


async def test_a_key_too_many_records_hold_is_left_out(people: People) -> None:
    ana = Rec("people", "ana", "stream:chat", 0, ("k-ana", "k-desk"))
    desk = [Rec("people-hr", f"d{n}", f"stream:s{n}", n, ("k-desk",)) for n in range(HOLDERS_MAX)]
    people.records += [ana, *desk]
    got = await person_identity.keys_of_address(ORG, ana.address)
    assert got == PersonIdentity(("k-ana",))
    # nor is a decision read between the shared key's holders, which never count
    assert len(people.holders_reads()) == 1 and people.decisions_reads() == []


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
