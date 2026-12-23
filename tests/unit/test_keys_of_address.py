"""`person_identity.keys_of_address`: a person address the caller can read gives the keys
whose one-key identities are not shared and count its record among their candidates,
what a filter by that address matches: the keys it counts as a holder of, and the keys
of every record holding one of those, whose hop reaches it. A key it holds that no
identity reaches it by, one too many records hold or one a reused address shares, is
left out, as is every key of an identity with too many candidates; an address of no
readable person record gives none. Both directions agree: a filter by the oldest record's
address matches exactly the keys `addresses` serves it for."""

from __future__ import annotations

from collections.abc import Callable, Iterator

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
    # and the shared key one hop on adds no candidate to ana's own
    assert await person_identity.addresses(ORG, [PersonIdentity(("k-ana",))]) == [ana.address]


async def test_a_key_of_a_record_holding_the_address_s_key_is_matched(people: People) -> None:
    # e7 holds k-1 beside k-hr, so the hop of k-hr reaches k-1, which ana alone counts for
    # in `people`; e7 and e8 share an origin, so neither counts for k-1 in `people-hr`
    ana = Rec("people", "ana", "stream:chat", 0, ("k-1",))
    e7 = Rec("people-hr", "e7", "stream:directory", 1, ("k-1", "k-hr"))
    e8 = Rec("people-hr", "e8", "stream:directory", 2, ("k-1",))
    people.records += [ana, e7, e8]
    got = await person_identity.keys_of_address(ORG, ana.address)
    assert got == PersonIdentity(("k-1", "k-hr"))
    assert await person_identity.addresses(ORG, [PersonIdentity(("k-hr",))]) == [ana.address]


async def test_more_keys_reaching_an_address_than_one_read_takes_are_refused(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    ana = Rec("people", "ana", "stream:chat", 0, ("k-ana",))
    people.records += [ana, Rec("people-hr", "e7", "stream:directory", 1, ("k-ana", "k-1", "k-2"))]
    monkeypatch.setattr(person_identity, "IDENTITIES_MAX", 2)
    with pytest.raises(RuntimeError, match="keys reach"):
        await person_identity.keys_of_address(ORG, ana.address)


def _reused() -> list[Rec]:
    return [
        Rec("people", "ana", "stream:chat", 0, ("k-ana", "k-work")),
        Rec("people-hr", "e7", "stream:directory", 3, ("k-ana", "k-home")),
        *(Rec("people", f"x{n}", "stream:mail", n, ("k-work", "k-desk")) for n in (1, 2)),
    ]


def _shared_hop() -> list[Rec]:
    return [
        Rec("people", "ana", "stream:chat", 0, ("k-ana", "k-desk")),
        *(Rec("people-hr", f"d{n}", f"stream:s{n}", 1, ("k-desk",)) for n in range(HOLDERS_MAX)),
    ]


def _beside() -> list[Rec]:
    return [
        Rec("people", "ana", "stream:chat", 0, ("k-1",)),
        Rec("people-hr", "e7", "stream:directory", 1, ("k-1", "k-hr")),
        Rec("people-hr", "e8", "stream:directory", 2, ("k-1",)),
    ]


def _hub() -> list[Rec]:
    hop = [f"k-{i:02}" for i in range(10)]
    return [
        Rec("people", "ana", "stream:hub", 0, ("k-own", *hop)),
        *(
            Rec("people", f"h{i}-{j}", f"stream:s{j}", 1, (k,))
            for i, k in enumerate(hop)
            for j in range(7)
        ),
    ]


@pytest.mark.parametrize("world", [_reused, _shared_hop, _beside, _hub])
async def test_a_filter_by_an_address_matches_the_keys_it_is_served_for(
    people: People, world: Callable[[], list[Rec]]
) -> None:
    # ana is first seen earliest, so every identity that counts her is served her address
    people.records += world()
    ana = people.records[0]
    keys = sorted({k for r in people.records for k in r.person_keys})
    served = await person_identity.addresses(ORG, [PersonIdentity((k,)) for k in keys])
    got = await person_identity.keys_of_address(ORG, ana.address)
    assert got == PersonIdentity(
        tuple(k for k, a in zip(keys, served, strict=True) if a == ana.address)
    )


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
