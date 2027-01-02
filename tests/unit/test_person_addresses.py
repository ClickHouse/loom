"""`person_identity.addresses`: one person across chat, meetings and trackers is served
one person address, the oldest of the person records the caller can read that hold the
identity's keys or one key those hold; a reused key resolves nobody, a `different`
keeps two records apart, a `same` keeps its kept end, more holders than one person has
serve none, a key one hop on that too many records hold adds no candidate, and an
unverifiable reach reads nothing it cannot check. Whether an identity is shared depends
on its own holders alone, however many identities share the call, and the decisions
between the holders are read whole however many there are, page by page."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.core import ch_params, keyed_hash
from server.memory.app import entity_read, person_identity
from server.memory.domain.person_identity import (
    HOLDERS_MAX,
    IDENTITIES_MAX,
    PersonIdentity,
    email_keys,
)
from server.memory.store import entity_pairs, entity_records
from server.observability import degradations
from server.settings import settings
from tests.unit.person_records import ENDS, HOLDERS, ORG, People, Rec, install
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


@pytest.mark.parametrize("reverse", [False, True])
async def test_an_end_two_sames_keep_another_over_stands_for_none(
    people: People, reverse: bool
) -> None:
    # y is the other end of two `same` decisions: one keeps x, which holds y's key, the
    # other keeps z, which holds another identity's key alone
    x = Rec("people", "x", "stream:chat", 1, ("k-x",))
    y = Rec("people", "y", "stream:tracker", 0, ("k-x",))
    z = Rec("people", "z", "stream:mail", 2, ("k-z",))
    people.records += [x, y, z]
    people.decide(x, y, "same", keep=x)
    people.decide(y, z, "same", keep=z)
    if reverse:
        people.decisions.reverse()
    # whichever decision is read last, y yields to x, though it was first seen earliest
    assert await _addresses(("k-x",), ("k-z",)) == [x.address, z.address]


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


async def test_a_key_one_hop_on_that_too_many_records_hold_adds_no_candidate(
    people: People,
) -> None:
    # the desk records, older than ana, would be candidates if their shared key counted
    ana = Rec("people", "ana", "stream:chat", 1, ("k-ana", "k-desk"))
    desk = [Rec("people-hr", f"d{n}", f"stream:s{n}", 0, ("k-desk",)) for n in range(HOLDERS_MAX)]
    people.records += [ana, *desk]
    assert await _addresses(("k-ana",), ("k-desk",)) == [ana.address, None]
    assert people.counter.by == {"resolved": 1, "shared": 1}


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


async def test_a_call_of_many_identities_reads_every_key_s_holders_whole(
    people: People,
) -> None:
    # 500 identities of eleven holders each: 5,500 rows in all, and holder addresses wider
    # than one form field
    people.kinds = [(f"team{n:02}", "person") for n in range(11)]
    people.reach = {ns: True for ns, _ in people.kinds}
    people.records += [
        Rec(ns, f"p{i:04}n{n:02}", f"stream:s{n}", n, (f"k-{i:04}",))
        for i in range(IDENTITIES_MAX)
        for n, (ns, _) in enumerate(people.kinds)
    ]
    # the last identity's record in team00 has a twin there, as old, that a `same` keeps
    last = people.records[-11]
    twin = Rec(last.namespace, f"{last.key}x", "stream:twin", 0, last.person_keys)
    people.records.append(twin)
    people.decide(last, twin, "same", keep=twin)
    got = await _addresses(*(rec.person_keys for rec in people.records[::11][:IDENTITIES_MAX]))
    assert got[:2] == ["entity:person/p0000n00", "entity:person/p0001n00"]
    assert got[-1] == twin.address
    assert people.counter.by == {"resolved": IDENTITIES_MAX}
    # one statement of the 500 keys, which serves every key's pool
    (read,) = people.holders_reads()
    assert len(read["keys"]) == IDENTITIES_MAX
    assert read["pool"] == HOLDERS_MAX + 1
    # one decisions statement, its ends in as many parameters as they need
    (decisions,) = people.decisions_reads()
    parts = [decisions[name] for name in decisions if ENDS.fullmatch(name)]
    assert len(parts) > 1 and all(ch_params.fits(part) for part in parts)
    assert sum(map(len, parts)) == len(people.records)


async def test_more_decisions_than_one_read_serves_are_read_whole(people: People) -> None:
    # 500 identities, each held by two records a `same` keeps the newer of, and 600
    # `different` decisions between records of two identities: 1,100 decisions
    olds = [Rec("people", f"a{i:04}", "stream:chat", 0, (f"k-{i:04}",)) for i in range(500)]
    news = [Rec("people", f"b{i:04}", "stream:tracker", 1, (f"k-{i:04}",)) for i in range(500)]
    people.records += [*olds, *news]
    for old, new in zip(olds, news, strict=True):
        people.decide(old, new, "same", keep=new)
    for i, old in enumerate(olds):
        people.decide(old, news[(i + 1) % 500], "different")
    for i in range(100):
        people.decide(olds[i], olds[i + 1], "different")
    assert len(people.decisions) > entity_pairs.DECISIONS_READ_MAX
    # a `same` left unread would serve the older record
    assert await _addresses(*(r.person_keys for r in olds)) == [r.address for r in news]
    # one read of the 1,000 holders, its second page read on from the last decision the
    # first served
    reads = people.decisions_reads()
    assert {sum(len(v) for k, v in p.items() if ENDS.fullmatch(k)) for p in reads} == {1000}
    at = sorted(
        (d["namespace"], d["left_address"], d["right_address"], d["decision_id"])
        for d in people.decisions
    )
    assert [(p["dn"], p["dl"], p["dr"], p["dd"]) for p in reads] == [
        ("", "", "", ""),
        at[entity_pairs.DECISIONS_READ_MAX - 1],
    ]


async def test_a_different_that_narrows_the_hop_lets_in_no_key_left_unread(
    people: People,
) -> None:
    # 45 keys one hop on, more than the hop takes: the first 31 are read
    def holder(ns: str, name: str, origin: str, days: int) -> Rec:
        return Rec(ns, name, origin, days, ("k-own", *(f"k-{name}{j:02}" for j in range(15))))

    a, b = holder("people", "a", "stream:chat", 1), holder("people", "b", "stream:tracker", 2)
    c = holder("people-hr", "c", "stream:directory", 3)
    d = Rec("people-hr", "d", "stream:mail", 0, ("k-c05",))
    people.records += [a, b, c, d]
    people.decide(a, b, "different")
    # the `different` leaves c alone holding k-own, and k-c05 was never read
    assert await _addresses(("k-own",)) == [c.address]
    assert not any("k-c05" in r["keys"] for r in people.holders_reads())
    # nor is it taken when another identity of the call reads its holders
    assert await _addresses(("k-own",), ("k-c05",)) == [c.address, d.address]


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


async def test_a_readable_person_kind_past_the_first_of_the_org_serves_with_no_note(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """150 namespaces hold a person kind and the caller reads one that sorts past the
    first 100: its record is a candidate as when the others do not exist, and no answer
    says a list was cut. Fails when the org's person kinds are cut before the caller's
    reach is applied."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda plane, what: noted.append((plane, what)))
    people.kinds = [(f"team{n:03}", "person") for n in range(150)]
    people.reach = {"team120": True}
    ana = Rec("team120", "ana", "stream:chat", 0, ("k-ana",))
    people.records.append(ana)
    assert await _addresses(("k-ana",)) == [ana.address]
    assert [r["pairs"] for r in people.holders_reads()] == [[("team120", "person")]]
    assert people.kind_scopes == [{"team120"}]
    assert noted == []


async def test_identities_with_no_key_make_no_read(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(org: str) -> list[tuple[str, str]]:
        raise AssertionError("no key, no read")

    monkeypatch.setattr(entity_read, "person_kinds", never)
    assert await person_identity.addresses(ORG, [PersonIdentity(), PersonIdentity()]) == [
        None,
        None,
    ]
    assert people.ch.calls == [] and people.counter.by == {}


async def test_a_retired_record_past_the_window_is_no_holder(people: People) -> None:
    window = settings.knowledge_entity_catalog_history_days
    gone = Rec("people", "gone", "stream:chat", 0, ("k-gone",), retired_days_ago=window)
    people.records.append(gone)
    assert await _addresses(("k-gone",)) == [None]
    assert HOLDERS in people.ch.calls[0].sql and "retired_at >" in people.ch.calls[0].sql


async def test_a_retired_holder_stays_the_address_until_it_leaves_the_window(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record retired within `knowledge_entity_catalog_history_days` is served, so it
    stays the address of the keys it holds; past the window it is no holder, and the
    holder first seen earliest among the rest is the address."""
    window = settings.knowledge_entity_catalog_history_days
    hr = Rec("people-hr", "e100", "stream:directory", 0, ("k-ana",), retired_days_ago=45)
    chat = Rec("people", "u0chat", "stream:chat", 1, ("k-ana",))
    people.records += [hr, chat]
    assert 45 < window
    assert await _addresses(("k-ana",)) == [hr.address]
    monkeypatch.setattr(settings, "knowledge_entity_catalog_history_days", 30)
    assert await _addresses(("k-ana",)) == [chat.address]
    assert [read["history_days"] for read in people.holders_reads()] == [window, 30]


async def test_no_caller_bound_reads_nothing(
    people: People, monkeypatch: pytest.MonkeyPatch
) -> None:
    people.records.append(Rec("people", "ana", "stream:chat", 0, ("k-ana",)))
    with acting_as(None):
        assert await _addresses(("k-ana",)) == [None]
    assert people.ch.calls == []
    # with sign-in on, not even the org's person kinds are read: none could be kept
    people.kind_reads.clear()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    with acting_as(None):
        assert await _addresses(("k-ana",)) == [None]
    assert people.ch.calls == [] and people.kind_reads == []


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The holders read, held until `gate` is set: the keys each read binds and the task
    each runs in, in the order the reads start, and the errors the next reads raise once
    let through."""
    real = entity_records.person_holders
    state: dict[str, Any] = {"gate": asyncio.Event(), "keys": [], "tasks": [], "fails": []}

    async def holders(org: str, pairs: Any, keys: Any, **kwargs: Any) -> Any:
        state["keys"].append(list(keys))
        state["tasks"].append(asyncio.current_task())
        await state["gate"].wait()
        if state["fails"]:
            raise state["fails"].pop()
        return await real(org, pairs, keys, **kwargs)

    monkeypatch.setattr(person_identity.entity_records, "person_holders", holders)
    return state


async def _started(gated: dict[str, Any], reads: int) -> None:
    """Run the loop until `reads` holders reads have started."""
    for _ in range(1000):
        if len(gated["keys"]) >= reads:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"{len(gated['keys'])} holders reads started, not {reads}")


async def _settled(gated: dict[str, Any]) -> None:
    """Run the loop until every holders read has ended, then one turn more, in which the
    done callbacks each read's end scheduled run."""
    for _ in range(1000):
        if all(task.done() for task in gated["tasks"]):
            await asyncio.sleep(0)
            return
        await asyncio.sleep(0)
    raise AssertionError("a holders read is still running")


async def _looked_up(
    memo: person_identity.HoldersMemo, *identities: tuple[str, ...]
) -> list[str | None]:
    return await person_identity.addresses(
        ORG, [PersonIdentity(keys) for keys in identities], holders=memo
    )


async def test_a_lookup_awaits_the_holders_read_another_lookup_of_the_call_has_in_flight(
    people: People, gated: dict[str, Any]
) -> None:
    """A lookup that starts while another lookup of the call reads a key's holders awaits
    that read, and reads only the keys no lookup has read; a lookup under another reach
    reads its own."""
    ana = Rec("people", "ana", "stream:chat", 0, ("k-ana",))
    ben = Rec("people-hr", "ben", "stream:directory", 1, ("k-ben",))
    people.records += [ana, ben]
    memo = person_identity.HoldersMemo()
    try:
        first = asyncio.create_task(_looked_up(memo, ("k-ana",)))
        await _started(gated, 1)
        second = asyncio.create_task(_looked_up(memo, ("k-ana",), ("k-ben",)))
        await _started(gated, 2)
        # the first read is still held when the second lookup starts its own
        assert not first.done() and gated["keys"] == [["k-ana"], ["k-ben"]]
        gated["gate"].set()
        assert await first == [ana.address]
        assert await second == [ana.address, ben.address]
        people.reach["people-hr"] = False
        assert await _looked_up(memo, ("k-ana",), ("k-ben",)) == [ana.address, None]
    finally:
        memo.release()
    assert gated["keys"] == [["k-ana"], ["k-ben"], ["k-ana", "k-ben"]]
    assert people.holders_reads()[-1]["pairs"] == [("people", "person")]


async def test_a_failed_holders_read_is_read_again_by_the_next_lookup(
    people: People, gated: dict[str, Any]
) -> None:
    """A failed read is forgotten whether a lookup awaited it or every lookup awaiting it
    was cancelled before it failed, so the next lookup of the call reads the key again
    instead of raising the old error."""
    ana = Rec("people", "ana", "stream:chat", 0, ("k-ana",))
    ben = Rec("people", "ben", "stream:directory", 1, ("k-ben",))
    people.records += [ana, ben]
    memo = person_identity.HoldersMemo()
    try:
        gated["gate"].set()
        gated["fails"].append(RuntimeError("ClickHouse is unavailable"))
        with pytest.raises(RuntimeError, match="unavailable"):
            await _looked_up(memo, ("k-ana",))
        assert await _looked_up(memo, ("k-ana",)) == [ana.address]
        # the only lookup awaiting a read is cancelled; the read then fails
        gated["gate"] = asyncio.Event()
        gated["fails"].append(RuntimeError("the read failed after its lookup left"))
        waiting = asyncio.create_task(_looked_up(memo, ("k-ben",)))
        await _started(gated, 3)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        gated["gate"].set()
        await _settled(gated)
        assert await _looked_up(memo, ("k-ben",)) == [ben.address]
    finally:
        memo.release()
    assert gated["keys"] == [["k-ana"], ["k-ana"], ["k-ben"], ["k-ben"]]


async def test_release_cancels_a_holders_read_still_running(
    people: People, gated: dict[str, Any]
) -> None:
    """A read whose only lookup was cancelled runs on, shielded, until `release` cancels
    it, so no read outlives the call."""
    people.records.append(Rec("people", "ana", "stream:chat", 0, ("k-ana",)))
    memo = person_identity.HoldersMemo()
    waiting = asyncio.create_task(_looked_up(memo, ("k-ana",)))
    await _started(gated, 1)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    (read,) = gated["tasks"]
    assert not read.done()
    memo.release()
    await _settled(gated)
    assert read.cancelled()
