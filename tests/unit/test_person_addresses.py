"""`person_identity.addresses`: one person across chat, meetings and trackers is served
one person address, the oldest of the person records the caller can read that hold the
identity's keys or one key those hold; a reused key resolves nobody, a `different`
keeps two records apart, a `same` keeps its kept end, more holders than one person has
serve none, and an unverifiable reach reads nothing it cannot check."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.core import keyed_hash
from server.memory.app import person_identity
from server.memory.domain.person_identity import (
    HOLDERS_MAX,
    IDENTITIES_MAX,
    PersonIdentity,
    email_keys,
)
from server.observability import degradations
from tests.unit.person_records import HOLDERS, ORG, People, Rec, install
from tests.unit.principals import acting_as, principal


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> Iterator[People]:
    """The org's person records, read by a bound caller whose reach `People.reach` answers."""
    with acting_as(principal("viewer", namespaces=("people", "people-hr"))):
        yield install(monkeypatch)


@pytest.fixture
def ana(monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    """The person keys of one verified email, as a chat member's directory email, a
    meeting store's participant row and the tracker's identity stream all key it."""
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    return tuple(email_keys(ORG, ["ana@example.com"]))


def _one_person(people: People, keys: tuple[str, ...]) -> dict[str, Rec]:
    """The identity streams of a chat, a meeting and a tracker source each wrote a record
    of one person in `people`; a directory wrote the oldest in `people-hr`."""
    recs = {
        "hr": Rec("people-hr", "e100", "stream:directory", 0, keys),
        "chat": Rec("people", "u0chat", "stream:chat", 1, keys),
        "meeting": Rec("people", "m0meet", "stream:meetings", 2, keys),
        "tracker": Rec("people", "t0trk", "stream:tracker", 3, keys),
    }
    people.records += recs.values()
    return recs


async def _addresses(*identities: tuple[str, ...]) -> list[str | None]:
    return await person_identity.addresses(ORG, [PersonIdentity(keys) for keys in identities])


async def test_more_identities_than_one_call_takes_are_refused(people: People) -> None:
    with pytest.raises(ValueError, match="at most"):
        await person_identity.addresses(ORG, [PersonIdentity(("k",))] * (IDENTITIES_MAX + 1))
    assert people.ch.calls == []


async def test_a_chat_speaker_a_meeting_participant_and_a_tracker_author_get_one_address(
    people: People, ana: tuple[str, ...]
) -> None:
    recs = _one_person(people, ana)
    chat, meeting, tracker = ana, ana, recs["tracker"].person_keys
    assert await _addresses(chat, meeting, tracker) == [recs["hr"].address] * 3
    assert people.counter.by == {"resolved": 3}
    # one holders read for the three, and the decisions between the holders
    assert len(people.ch.calls) == 2
    (read,) = people.holders_reads()
    assert read["org"] == ORG and read["keys"] == list(ana)
    assert read["pairs"] == [("people", "person"), ("people-hr", "person")]
    assert read["pool"] == HOLDERS_MAX + 1


async def test_a_record_created_later_keeps_the_address(
    people: People, ana: tuple[str, ...]
) -> None:
    recs = _one_person(people, ana)
    people.records.append(Rec("people", "x0mail", "stream:mail", 30, ana))
    assert await _addresses(ana) == [recs["hr"].address]


async def test_a_reader_of_one_namespace_gets_its_holder_and_never_the_other(
    people: People, ana: tuple[str, ...]
) -> None:
    recs = _one_person(people, ana)
    people.reach["people-hr"] = False
    got = await _addresses(ana, ana, recs["tracker"].person_keys)
    assert got == [recs["chat"].address] * 3
    # the unreadable namespace is never bound, so its record is never read or counted
    assert [r["pairs"] for r in people.holders_reads()] == [[("people", "person")]]


async def test_a_key_two_records_of_one_origin_hold_resolves_nobody(people: People) -> None:
    people.records += [
        Rec("people", "a1", "stream:chat", 0, ("k-team",)),
        Rec("people", "a2", "stream:chat", 1, ("k-team",)),
    ]
    assert await _addresses(("k-team",)) == [None]
    assert people.counter.by == {"unresolved": 1}


async def test_a_different_between_two_holders_keeps_them_apart(people: People) -> None:
    ada = Rec("people", "ada", "stream:chat", 0, ("k-ada", "k-shared"))
    bea = Rec("people", "bea", "stream:tracker", 1, ("k-bea", "k-shared"))
    people.records += [ada, bea]
    assert await _addresses(("k-ada",), ("k-bea",)) == [ada.address, ada.address]
    people.decide(ada, bea, "different")
    assert await _addresses(("k-ada",), ("k-bea",)) == [ada.address, bea.address]


async def test_a_same_decision_serves_its_kept_end(people: People) -> None:
    old = Rec("people", "ana", "stream:chat", 0, ("k-ana",))
    kept = Rec("people", "ana2", "stream:tracker", 5, ("k-ana",))
    people.records += [old, kept]
    people.decide(old, kept, "same", keep=kept)
    assert await _addresses(("k-ana",)) == [kept.address]


async def test_two_emails_of_one_person_meet_through_a_record_holding_both(
    people: People,
) -> None:
    both = Rec("people", "ana", "stream:directory", 4, ("k-work", "k-home"))
    home = Rec("people-hr", "h1", "stream:mail", 0, ("k-home",))
    people.records += [both, home]
    assert await _addresses(("k-work",), ("k-home",)) == [home.address, home.address]


async def test_a_key_two_hops_away_is_never_followed(people: People) -> None:
    first = Rec("people", "r1", "stream:chat", 2, ("k-1", "k-2"))
    second = Rec("people", "r2", "stream:tracker", 3, ("k-2", "k-3"))
    far = Rec("people", "r3", "stream:mail", 0, ("k-3",))
    people.records += [first, second, far]
    assert await _addresses(("k-1",)) == [first.address]
    # the hop reads the keys the holders hold, once, and nothing further
    assert [r["keys"] for r in people.holders_reads()] == [["k-1"], ["k-2"]]


async def test_more_holders_of_a_key_than_one_person_has_serve_none(people: People) -> None:
    people.kinds = [(f"team{n}", "person") for n in range(9)]
    people.reach = {ns: True for ns, _ in people.kinds}
    people.records += [
        Rec(ns, f"r{n}", f"stream:s{n}", n, ("k-desk",)) for ns, _ in people.kinds for n in range(8)
    ]
    assert await _addresses(("k-desk",), ("k-none",)) == [None, None]
    assert people.counter.by == {"shared": 1, "unresolved": 1}


async def test_more_candidates_through_the_hop_than_one_person_has_serve_none(
    people: People,
) -> None:
    hop = tuple(f"k-{i:02}" for i in range(10))
    people.records.append(Rec("people", "hub", "stream:hub", 0, ("k-own", *hop)))
    people.records += [
        Rec("people", f"h{i}-{j}", f"stream:s{j}", 1, (k,))
        for i, k in enumerate(hop)
        for j in range(7)
    ]
    assert await _addresses(("k-own",)) == [None]
    assert people.counter.by == {"shared": 1}


async def test_an_unverifiable_reach_reads_nothing_and_says_so(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    people.records.append(Rec("people", "ana", "stream:chat", 0, ("k-ana",)))
    people.reach = {"people": None, "people-hr": False}
    assert await _addresses(("k-ana",)) == [None]
    assert people.ch.calls == []
    assert noted == [("identity", "entity_reach_unverified")]


async def test_identities_with_no_key_make_no_read(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(org: str) -> tuple[tuple[str, str], ...]:
        raise AssertionError("no key, no read")

    monkeypatch.setattr(person_identity, "person_kinds", never)
    assert await person_identity.addresses(ORG, [PersonIdentity(), PersonIdentity()]) == [
        None,
        None,
    ]
    assert people.ch.calls == [] and people.counter.by == {}


async def test_a_retired_record_past_the_window_is_no_holder(people: People) -> None:
    people.records.append(Rec("people", "gone", "stream:chat", 0, ("k-gone",), retired=True))
    assert await _addresses(("k-gone",)) == [None]
    assert HOLDERS in people.ch.calls[0].sql and "retired_at >" in people.ch.calls[0].sql


async def test_no_caller_bound_reads_nothing(people: People) -> None:
    people.records.append(Rec("people", "ana", "stream:chat", 0, ("k-ana",)))
    with acting_as(None):
        assert await _addresses(("k-ana",)) == [None]
    assert people.ch.calls == []
