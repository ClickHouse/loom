"""Who reviews a per-item decision and whom its owner may name
(`server.memory.app.decision_review_rights`): a caller its item's list admits reviews as a
writer of the collection, else as a person who took part in the item the decision governs
from; a decision no person the list admits may review is named so, and only on evidence;
an owner the list does not admit, or cannot be judged to, is kept as a name alone; and the
listers count the decisions the caller reviews."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.label_scope import ItemRef
from server.knowledge.app.item_check import ItemReaders
from server.memory.app import decision_review_rights as rr
from server.memory.app.decision_owners import InactiveOwners
from server.memory.domain.decision_people import People, PersonRef, read_people
from server.memory.domain.person_identity import PersonIdentity
from server.memory.store.decision_owners import OwnedRow
from server.memory.store.records import DecisionRecord
from server.observability import degradations

ORG = "acme"
COLLECTION = "eng"
MIRROR = "acl-" + "ab" * 12
ITEM_A = "https://docs.example.com/a"
ITEM_B = "https://docs.example.com/b"
ITEM_C = "https://docs.example.com/c"
EXTRACTOR = ("worker:extractor", "-", "-")
T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
# The list check `world` replaces, for a test that counts its plans.
_ADMIT = rr.decision_mirror.admit
# Whether a request may be served a per-item decision, which `world` answers yes.
_SERVES = rr.decision_mirror.serves_items


def _key(email: str) -> str:
    """The person key the world gives an email: its local part."""
    return f"k-{email.partition('@')[0]}"


@pytest.mark.parametrize(
    ("writer", "participant", "unreviewed", "want"),
    [
        (True, True, True, rr.Rights(True, rr.WRITER, False)),
        (False, True, True, rr.Rights(True, rr.PARTICIPANT, False)),
        (False, False, True, rr.Rights(False, "", True)),
        (False, False, False, rr.Rights(False, "", False)),
    ],
)
def test_a_writer_reviews_first_then_a_participant_else_nobody(
    writer: bool, participant: bool, unreviewed: bool, want: rr.Rights
) -> None:
    """Fails when the rule a review names is not the first that holds, or when a caller
    with a rule is told the decision has no reviewer."""
    assert rr.rights(writer=writer, participant=participant, unreviewed=unreviewed) == want


class World:
    """The reads the rights module makes, answered from fields."""

    def __init__(self) -> None:
        self.writers: frozenset[str] | None = frozenset({"wes@example.com"})
        self.reading: frozenset[str] | None = frozenset({"ana@example.com", "bo@example.com"})
        self.participants: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        # item -> the people its list admits; an item absent here cannot be judged.
        self.lists: dict[str, set[str]] = {}
        # The people whose identity could not be resolved, whom every list refuses.
        self.unresolved: set[str] = set()
        self.fail = False
        self.asked: list[Mapping[ItemRef, Collection[str]]] = []
        self.first_only: list[bool] = []
        self.reads: list[str] = []
        # The listers' reads: the mirror's open owned rows, their records, who left, and
        # the memory ids the caller's own list admits.
        self.rows: list[OwnedRow] = []
        # Whether each read of the mirror's owned rows took its `high` decisions.
        self.with_high: list[bool] = []
        self.records: dict[str, dict[str, Any]] = {}
        self.left: dict[str, int] = {}
        self.admitted: set[str] | None = None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    degradations.begin()

    async def home_of(org: str, mirror: str) -> str:
        assert mirror == MIRROR
        return COLLECTION

    async def people_holding(org: str, namespace: str, role: str) -> frozenset[str] | None:
        assert (namespace, role) == (COLLECTION, "writer")
        return w.writers

    async def people_reading(org: str, namespace: str) -> frozenset[str] | None:
        assert namespace == COLLECTION
        w.reads.append("people_reading")
        return w.reading

    async def holding(org: str, namespace: str, role: str, people: Any) -> frozenset[str]:
        assert (namespace, role) == (COLLECTION, "viewer")
        w.reads.append("holding")
        everyone = w.reading if w.reading is not None else frozenset(people)
        return frozenset(p for p in people if p in everyone)

    async def verified_ties(org: str, subjects: Collection[str], **_: Any) -> dict[str, list[str]]:
        return {s: [s] for s in subjects}

    async def participants_of(
        org: str, namespace: str, uris: Collection[str]
    ) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
        assert namespace == MIRROR
        w.reads.append("participants_of")
        return {u: w.participants[u] for u in uris if u in w.participants}

    async def readers_by_item(
        org: str, people: Mapping[ItemRef, Collection[str]], *, first_only: bool = False
    ) -> dict[ItemRef, ItemReaders] | None:
        if w.fail:
            raise RuntimeError("down")
        w.asked.append(people)
        w.first_only.append(first_only)
        return {
            ref: ItemReaders(
                frozenset(p for p in asked if p in w.lists[ref.source_uri]),
                frozenset(p for p in asked if p in w.unresolved),
            )
            for ref, asked in people.items()
            if ref.source_uri in w.lists
        }

    async def identify_principals(org: str, subjects: Collection[str]) -> dict[str, Any]:
        w.reads.append("identify_principals")
        return {s: PersonIdentity(keys=(_key(s),)) for s in subjects}

    async def ensure() -> None:
        return None

    async def open_owned_rows(
        org: str,
        namespace: str,
        owner_tags: Any,
        *,
        limit: int,
        with_high: bool,
        after: Any = None,
        **_: Any,
    ) -> list[OwnedRow]:
        assert namespace == MIRROR
        w.reads.append("open_owned_rows")
        w.with_high.append(with_high)
        held = sorted(
            (r for r in w.rows if owner_tags is None or set(owner_tags) & set(r.owner_tags)),
            key=lambda r: (-r.said.timestamp(), r.memory_key, r.memory_id),
        )
        if after is not None:
            place = (-after[0].timestamp(), after[1], after[2])
            held = [r for r in held if (-r.said.timestamp(), r.memory_key, r.memory_id) > place]
        return held[:limit]

    async def inactive_keys(org: str) -> InactiveOwners:
        return InactiveOwners(owner_tags=w.left)

    async def active_decision_records(
        org: str, namespace: str, keys: list[str], **_: Any
    ) -> list[DecisionRecord]:
        assert namespace == MIRROR
        w.reads.append("records:" + ",".join(keys))
        return [
            DecisionRecord(
                r.memory_key, json.dumps(w.records[r.memory_id]), T0, False, "", EXTRACTOR
            )
            for r in w.rows
            if r.memory_key in keys and r.memory_id in w.records
        ]

    async def admit(
        org: str, collection: str, mirror: str, records: Mapping[str, Any], **_: Any
    ) -> set[str]:
        return set(records) if w.admitted is None else set(records) & w.admitted

    monkeypatch.setattr(rr.decision_mirror.mirrors, "home_of", home_of)
    monkeypatch.setattr(rr.readers, "people_holding", people_holding)
    monkeypatch.setattr(rr.readers, "people_reading", people_reading)
    monkeypatch.setattr(rr.readers, "holding", holding)
    monkeypatch.setattr(rr.aliases, "verified_ties", verified_ties)
    monkeypatch.setattr(rr.discussion_reads, "participants_of", participants_of)
    monkeypatch.setattr(rr.item_check, "readers_by_item", readers_by_item)
    monkeypatch.setattr(rr.person_identity, "identify_principals", identify_principals)
    monkeypatch.setattr(rr.entity_key, "ensure", ensure)
    monkeypatch.setattr(rr, "email_key", lambda org, email: _key(email))
    monkeypatch.setattr(rr.owners_store, "open_owned_rows", open_owned_rows)
    monkeypatch.setattr(rr.decision_owners, "inactive_keys", inactive_keys)
    monkeypatch.setattr(rr, "active_decision_records", active_decision_records)
    monkeypatch.setattr(rr.decision_mirror, "admit", admit)
    monkeypatch.setattr(rr.decision_mirror, "serves_items", lambda collection: True)
    return w


def _took(*emails: str, keys: tuple[str, ...] = ()) -> tuple[frozenset[str], frozenset[str]]:
    """An item's recorded participants: their emails and, beside those emails' own keys,
    `keys`."""
    return frozenset(emails), frozenset({*map(_key, emails), *keys})


async def test_a_participant_of_the_governing_item_reviews_by_an_email_or_a_person_key(
    world: World,
) -> None:
    """Fails when a person who took part in the item a decision governs from is not its
    reviewer, matched by a verified email or a person key, or a writer is not every one's."""
    world.participants = {ITEM_A: _took("ana@example.com"), ITEM_B: _took(keys=("k-bo",))}
    items = {"m-a": ITEM_A, "m-b": ITEM_B}
    by_email = await rr.reviewers(
        ORG, MIRROR, items, writes=False, spellings={"ana@example.com"}, keys=(), judge=False
    )
    by_key = await rr.reviewers(
        ORG, MIRROR, items, writes=False, spellings=(), keys={"k-bo"}, judge=False
    )
    assert (by_email, by_key) == (({"m-a"}, set()), ({"m-b"}, set()))
    world.reads.clear()
    writer = await rr.reviewers(ORG, MIRROR, items, writes=True, spellings=(), keys=())
    assert writer == ({"m-a", "m-b"}, set()) and world.reads == []


async def test_two_items_of_one_list_origin_judge_the_participant_on_the_governing_one(
    world: World,
) -> None:
    """Fails when a person who took part only in a later item of the decision's list
    origin, whose edge states its current version, reviews it, or when a person of the
    governing item does not: every surface asks `reviewers` with the governing item."""
    world.participants = {
        ITEM_A: _took("ana@example.com"),  # the governing item
        ITEM_B: _took("bo@example.com"),  # a later item of the same list origin
    }
    world.lists = {ITEM_A: {"ana@example.com", "bo@example.com"}}
    items = {"m-1": ITEM_A}
    later = await rr.reviewers(
        ORG, MIRROR, items, writes=False, spellings={"bo@example.com"}, keys=()
    )
    first = await rr.reviewers(
        ORG, MIRROR, items, writes=False, spellings={"ana@example.com"}, keys=()
    )
    assert later == (frozenset(), frozenset()) and first == ({"m-1"}, frozenset())


async def test_a_decision_is_unreviewed_only_when_its_list_admits_no_writer_or_participant(
    world: World,
) -> None:
    """Fails when a decision whose list admits a writer or a participant is named
    unreviewed, when one whose list admits neither is not, or when an item the check
    cannot judge claims the state; the participants read once serves both answers."""
    world.participants = {ITEM_B: _took("pat@example.com")}
    world.reading = frozenset({"pat@example.com"})
    world.lists = {ITEM_A: {"wes@example.com"}, ITEM_B: {"pat@example.com"}, ITEM_C: set()}
    items = {"m-a": ITEM_A, "m-b": ITEM_B, "m-c": ITEM_C, "m-d": "https://docs.example.com/d"}
    got = await rr.reviewers(
        ORG, MIRROR, items, writes=False, spellings={"cy@example.com"}, keys=()
    )
    assert got == (frozenset(), {"m-c"})
    assert world.reads.count("participants_of") == 1
    (asked,) = world.asked
    assert asked[ItemRef(MIRROR, ITEM_B)] == ["wes@example.com", "pat@example.com"]
    assert world.first_only == [True]


async def test_a_participant_who_does_not_read_the_collection_reviews_nothing(
    world: World,
) -> None:
    """Fails when a person who took part in the item and whom its list admits, but who
    holds no grant on the collection and so reaches none of its decisions, keeps the
    decision from being named unreviewed: the list is asked only about readers."""
    world.participants = {ITEM_A: _took("pat@example.com"), ITEM_B: _took("ana@example.com")}
    world.lists = {ITEM_A: {"pat@example.com"}, ITEM_B: {"ana@example.com"}}
    assert await rr.unreviewed(ORG, MIRROR, {"m-a": ITEM_A, "m-b": ITEM_B}) == {"m-a"}
    (asked,) = world.asked
    assert asked[ItemRef(MIRROR, ITEM_A)] == ["wes@example.com"]
    assert asked[ItemRef(MIRROR, ITEM_B)] == ["wes@example.com", "ana@example.com"]


async def test_a_participant_known_by_a_key_alone_claims_no_unreviewed_state(
    world: World,
) -> None:
    """Fails when an item one of whose participants is known only by a person key, whom no
    list check can ask after, is named unreviewed on its emails and writers alone."""
    world.participants = {
        ITEM_A: _took("pat@example.com", keys=("k-handle",)),
        ITEM_C: _took("pat@example.com"),
    }
    world.lists = {ITEM_A: set(), ITEM_C: set()}
    assert await rr.unreviewed(ORG, MIRROR, {"m-a": ITEM_A, "m-c": ITEM_C}) == {"m-c"}
    (asked,) = world.asked
    assert list(asked) == [ItemRef(MIRROR, ITEM_C)]


async def test_no_decision_is_unreviewed_on_a_guess(world: World) -> None:
    """Fails when a collection whose writers cannot all be named, or a failed read, names
    a decision unreviewed, which would hide it from the default view."""
    world.lists = {ITEM_C: set()}
    world.writers = None
    assert await rr.unreviewed(ORG, MIRROR, {"m-c": ITEM_C}) == frozenset()
    world.writers = frozenset({"wes@example.com"})
    world.unresolved = {"wes@example.com"}  # refused, but who they are went unread
    assert await rr.unreviewed(ORG, MIRROR, {"m-c": ITEM_C}) == frozenset()
    world.unresolved = set()
    assert await rr.unreviewed(ORG, MIRROR, {"m-c": ITEM_C}) == {"m-c"}
    world.fail = True
    assert await rr.unreviewed(ORG, MIRROR, {"m-c": ITEM_C}) == frozenset()
    assert any(n.startswith("decision_trust: reviewers_unread") for n in degradations.current())
    with degradations.scoped():
        assert await rr.unreviewed(ORG, MIRROR, {"m-c": ITEM_C}, for_count=True) == frozenset()
        assert any(
            n.startswith("decision_trust: reviewer_count_unread") for n in degradations.current()
        )
        assert not any(
            n.startswith("decision_trust: reviewers_unread") for n in degradations.current()
        )
    assert await rr.unreviewed(ORG, MIRROR, {"m-x": ""}) == frozenset()


def _record(item: str, *, keys: tuple[str, ...] = ("k-ana",)) -> dict[str, Any]:
    ref = {"group": "", "keys": list(keys), "name": "Ana Diaz"}
    return {
        "scope": "item",
        "origin_item": item,
        "owner": "Ana Diaz",
        "owner_ref": json.dumps(ref),
    }


async def test_a_write_keeps_an_owner_the_list_admits_and_names_any_other_alone(
    world: World,
) -> None:
    """Fails when a per-item decision stores the keys of an owner its item's list refuses
    or cannot be judged for, through which a people tag or filter would reach the person."""
    world.lists = {ITEM_A: {"ana@example.com"}, ITEM_B: {"bo@example.com"}}
    kept = await rr.owner_for_write(ORG, MIRROR, _record(ITEM_A), None)
    assert read_people(kept, writer_agent="").owner == PersonRef("Ana Diaz", ("k-ana",))
    for item in (ITEM_B, ITEM_C):
        named = await rr.owner_for_write(ORG, MIRROR, _record(item), None)
        assert read_people(named, writer_agent="").owner == PersonRef("Ana Diaz")


async def test_a_write_that_keeps_the_stored_owner_does_not_check_it_again(
    world: World,
) -> None:
    """Fails when a write of another field, such as a correction of the outcome, checks
    the owner its active record stores: an owner the list stopped admitting would lose
    their keys with no one setting a new owner, and an owner left unjudged by a failed
    read would lose them for good, though a read serves either as a name alone already.
    An owner the write sets, other than the stored one, is still checked."""
    world.lists = {ITEM_B: {"bo@example.com"}}
    stored = _record(ITEM_B)
    corrected = {**stored, "outcome": "Ship on Monday."}
    assert await rr.owner_for_write(ORG, MIRROR, corrected, stored) == corrected
    assert world.asked == []
    world.fail = True
    assert await rr.owner_for_write(ORG, MIRROR, corrected, stored) == corrected
    world.fail = False
    before = {**stored, "owner": "Cy", "owner_ref": json.dumps({"keys": [], "name": "Cy"})}
    named = await rr.owner_for_write(ORG, MIRROR, stored, before)
    assert read_people(named, writer_agent="").owner == PersonRef("Ana Diaz")
    assert len(world.asked) == 1


async def test_an_owner_who_took_part_is_judged_without_listing_the_readers(
    world: World,
) -> None:
    """Fails when an owner who took part in the item is judged by listing every reader of
    the collection, so a collection open to everyone could keep no linked owner: the item's
    recorded email the owner's key comes from names them, checked as a reader."""
    world.participants = {ITEM_A: _took("ana@example.com")}
    world.lists = {ITEM_A: {"ana@example.com"}}
    world.reading = None  # a grant to everyone: the readers cannot all be named
    assert await rr.owners_admitted(ORG, MIRROR, {"m-a": (ITEM_A, ("k-ana",))}) == {"m-a": True}
    assert "people_reading" not in world.reads
    (asked,) = world.asked
    assert asked == {ItemRef(MIRROR, ITEM_A): ["ana@example.com"]}


async def test_an_owner_no_reader_of_the_collection_holds_is_refused(world: World) -> None:
    """Fails when an owner who reads no part of the collection is linked, or when an owner
    who took no part is judged though the collection's readers cannot all be named."""
    world.lists = {ITEM_A: {"ana@example.com"}}
    world.reading = frozenset({"bo@example.com"})
    assert await rr.owners_admitted(ORG, MIRROR, {"m-a": (ITEM_A, ("k-ana",))}) == {"m-a": False}
    world.participants = {ITEM_A: _took("ana@example.com")}
    assert await rr.owners_admitted(ORG, MIRROR, {"m-a": (ITEM_A, ("k-ana",))}) == {"m-a": False}
    world.participants = {}
    world.reading = None
    assert await rr.owners_admitted(ORG, MIRROR, {"m-a": (ITEM_A, ("k-ana",))}) == {}


async def test_an_owner_who_took_part_under_another_account_is_found_among_the_readers(
    world: World,
) -> None:
    """Fails when an owner who took part in the item under an account with no grant on the
    collection is judged refused, though another account holding the same person key reads
    the collection and the list admits it: a participant email that names no reader leaves
    the owner to be looked for among the collection's readers."""
    world.participants = {ITEM_A: _took("ana@example.com")}
    world.reading = frozenset({"ana@example.org"})  # the same local part: key k-ana
    world.lists = {ITEM_A: {"ana@example.org"}}
    assert await rr.owners_admitted(ORG, MIRROR, {"m-a": (ITEM_A, ("k-ana",))}) == {"m-a": True}
    assert world.asked[-1] == {ItemRef(MIRROR, ITEM_A): ["ana@example.org"]}
    world.lists = {ITEM_A: set()}
    assert await rr.owners_admitted(ORG, MIRROR, {"m-a": (ITEM_A, ("k-ana",))}) == {"m-a": False}


async def test_an_unresolved_holder_leaves_only_their_own_owner_unjudged(world: World) -> None:
    """Fails when an owner whose holder the list refuses, though who that holder is could
    not be resolved, is judged refused, or when that holder leaves another owner of the
    same item unjudged: each owner is decided by their own holders."""
    world.lists = {ITEM_A: {"ana@example.com"}}
    world.reading = frozenset({"ana@example.com", "bo@example.com", "cy@example.com"})
    world.unresolved = {"bo@example.com"}
    owners = {key: (ITEM_A, (f"k-{key}",)) for key in ("ana", "bo", "cy")}
    assert await rr.owners_admitted(ORG, MIRROR, owners) == {"ana": True, "cy": False}


async def test_a_read_serves_an_owner_the_list_no_longer_admits_as_a_name_alone(
    world: World,
) -> None:
    """Fails when a read serves an owner the list refuses with their keys, does not list
    that decision for a new owner, or lists one whose item cannot be judged."""
    world.lists = {ITEM_A: {"ana@example.com"}, ITEM_B: set()}
    linked = People(owner=PersonRef("Ana Diaz", ("k-ana",)), owner_basis="asserted")
    named = People(owner=PersonRef("Cy"))
    decisions = {
        "m-a": (_record(ITEM_A), linked),
        "m-b": (_record(ITEM_B), linked),
        "m-c": (_record(ITEM_C), linked),
        "m-n": (_record(ITEM_B), named),
    }
    served, refused = await rr.served_owners(ORG, MIRROR, decisions)
    assert served["m-a"] == linked
    assert served["m-b"].owner == PersonRef("Ana Diaz")
    assert served["m-b"].owner_basis == "asserted"
    assert served["m-c"].owner == PersonRef("Ana Diaz")
    assert served["m-n"] == named
    assert refused == {"m-b"}


async def test_an_unjudged_owner_is_served_as_a_name_alone_and_said_so(world: World) -> None:
    world.fail = True
    linked = People(owner=PersonRef("Ana Diaz", ("k-ana",)))
    served, refused = await rr.served_owners(ORG, MIRROR, {"m-a": (_record(ITEM_A), linked)})
    assert served["m-a"].owner == PersonRef("Ana Diaz")
    assert refused == frozenset()
    assert any(n.startswith("decision_people: owners_unjudged") for n in degradations.current())


async def test_a_filter_by_the_owner_does_not_reach_an_owner_served_as_a_name_alone(
    world: World,
) -> None:
    """Fails when an owner filter or a match of people tags can still reach a per-item
    decision through an owner its list refuses or cannot be judged for, or misses one it
    admits."""
    world.lists = {ITEM_A: {"ana@example.com"}, ITEM_B: set()}
    records = {
        "d-a": _record(ITEM_A),
        "d-b": _record(ITEM_B),
        "d-c": _record(ITEM_C),
        "d-n": _record(ITEM_B, keys=()),
    }
    assert await rr.owners_unserved(ORG, MIRROR, records) == {"d-b", "d-c"}


def _row(
    n: int, owner_tags: tuple[str, ...] = ("decision:owner:k-ana",), *, high: bool = False
) -> OwnedRow:
    said = T0 + timedelta(hours=n)
    return OwnedRow(f"key-{n}", f"m-{n}", EXTRACTOR, said, owner_tags, "", high)


async def test_the_unadmitted_owners_are_those_the_caller_reviews_and_the_list_refuses(
    world: World,
) -> None:
    """Fails when a decision whose owner left, whose owner the list admits, whose item the
    caller's own list refuses or whose item they took no part in (below writer) is listed,
    when the newest open decision is not first, or when the items' participants are read
    more than once."""
    world.rows = [
        _row(1),  # refused owner, the caller took part: listed
        _row(2),  # the owner is admitted
        _row(3, ("decision:owner:k-gone",)),  # the owner left
        _row(4),  # the caller's own list refuses the item
        _row(5),  # the caller took no part
        _row(6),  # refused owner, the caller took part: listed
    ]
    items = {1: ITEM_A, 2: ITEM_B, 3: ITEM_A, 4: ITEM_A, 5: ITEM_C, 6: ITEM_A}
    world.records = {f"m-{n}": _record(item) for n, item in items.items()}
    world.records["m-2"] = _record(ITEM_B, keys=("k-bo",))
    world.left = {"decision:owner:k-gone": 7}
    world.admitted = {"m-1", "m-2", "m-3", "m-5", "m-6"}
    world.participants = {
        ITEM_A: _took("cy@example.com"),
        ITEM_B: _took("cy@example.com", "bo@example.com"),
    }
    world.lists = {ITEM_A: {"cy@example.com"}, ITEM_B: {"bo@example.com"}, ITEM_C: set()}
    waiting, stop = await rr.unadmitted_owners(
        ORG, COLLECTION, MIRROR, writes=False, spellings={"cy@example.com"}, keys=()
    )
    assert [w.memory_id for w in waiting] == ["m-6", "m-1"] and stop is None
    assert world.reads.count("participants_of") == 1
    as_writer, _ = await rr.unadmitted_owners(
        ORG, COLLECTION, MIRROR, writes=True, spellings=(), keys=()
    )
    assert [w.memory_id for w in as_writer] == ["m-6", "m-5", "m-1"]


async def test_a_high_decision_whose_owner_left_is_judged_by_its_items_list(
    world: World,
) -> None:
    """`owner_inactive` names no `high` decision, so the owner of one is judged by its
    item's list whether or not they left. Fails when a `high` open decision whose owner's
    account left is not listed though its item's list refuses that owner, or is listed
    though the list admits them, or when a decision of another class whose owner left,
    which `owner_inactive` lists, is listed."""
    gone, bo = ("decision:owner:k-gone",), ("decision:owner:k-bo",)
    world.rows = [_row(1, gone, high=True), _row(2, gone), _row(3), _row(4, bo, high=True)]
    world.records = {
        "m-1": _record(ITEM_A, keys=("k-gone",)),
        "m-2": _record(ITEM_A, keys=("k-gone",)),
        "m-3": _record(ITEM_A),
        "m-4": _record(ITEM_B, keys=("k-bo",)),
    }
    world.left = {gone[0]: 7, bo[0]: 8}
    world.lists = {ITEM_A: set(), ITEM_B: {"bo@example.com"}}
    waiting, stop = await rr.unadmitted_owners(
        ORG, COLLECTION, MIRROR, writes=True, spellings=(), keys=()
    )
    assert [w.memory_id for w in waiting] == ["m-3", "m-1"] and stop is None


async def test_one_request_reads_a_decisions_record_and_participants_once(
    world: World,
) -> None:
    """Fails when a second read of the same decisions in one request, as the worklist's
    listers make one each, or a check of their owners, reads their records or their
    items' participants again, when a decision new to the request is not read, or when a
    write's owner check takes the participants the request read before."""
    from server.core import request_work

    world.rows = [_row(1), _row(2)]
    world.records = {"m-1": _record(ITEM_A), "m-2": _record(ITEM_B)}
    world.participants = {ITEM_A: _took("ana@example.com"), ITEM_B: _took("ana@example.com")}
    with request_work.bind(request_work.begin()):
        for rows in (world.rows[:1], world.rows, world.rows):
            got = await rr.page_rights(
                ORG,
                COLLECTION,
                MIRROR,
                {r.memory_id: (r.memory_key, r.writer[0]) for r in rows},
                writes=False,
                spellings={"ana@example.com"},
                keys=(),
                judge=False,
            )
        # A read's owner check reads none of those participants again; a write's reads
        # them live, since a worker pass shares one request context.
        stored = world.records["m-1"]
        await rr.served_owners(ORG, MIRROR, {"m-1": (stored, read_people(stored, writer_agent=""))})
        assert world.reads.count("participants_of") == 2
        await rr.owner_for_write(ORG, MIRROR, _record(ITEM_A, keys=("k-bo",)), None)
    assert got.reviewing == {"m-1", "m-2"}
    assert [r for r in world.reads if r.startswith("records")] == ["records:key-1", "records:key-2"]
    assert world.reads.count("participants_of") == 3


async def test_the_unadmitted_owners_read_stops_at_its_bound_and_reads_on_from_there(
    world: World,
) -> None:
    """Fails when a mirror holding more open owned decisions than one read takes answers
    its count as whole (the worklist entry then claims a floor is every one), or when a
    read from where the last one stopped does not reach the decisions past it: an owner
    the list refuses must be reachable however many admitted owners come first."""
    world.rows = [_row(n) for n in range(1, 6)]
    world.records = {r.memory_id: _record(ITEM_B) for r in world.rows}
    world.records["m-4"] = world.records["m-5"] = _record(ITEM_A)
    world.lists = {ITEM_A: {"ana@example.com"}, ITEM_B: set()}
    world.participants = {ITEM_A: _took("ana@example.com")}
    first, stop = await rr.unadmitted_owners(
        ORG, COLLECTION, MIRROR, writes=True, spellings=(), keys=(), limit=2
    )
    assert first == [] and stop == (_row(4).said, "key-4", "m-4")
    rest, end = await rr.unadmitted_owners(
        ORG, COLLECTION, MIRROR, writes=True, spellings=(), keys=(), limit=5, after=stop
    )
    assert [w.memory_id for w in rest] == ["m-3", "m-2", "m-1"] and end is None


async def test_a_departed_owners_per_item_decisions_count_only_for_their_reviewers(
    world: World,
) -> None:
    """Fails when a departed owner's per-item decision counts for a caller who does not
    review it, or the count does not name the mirror and the oldest decision."""
    gone = ("decision:owner:k-gone",)
    world.rows = [_row(1, gone), _row(2, gone), _row(3, gone)]
    world.records = {"m-1": _record(ITEM_A), "m-2": _record(ITEM_B), "m-3": _record(ITEM_A)}
    world.participants = {ITEM_A: _took("cy@example.com")}
    tags = {"decision:owner:k-gone": 7}
    (count,), capped = await rr.inactive_owned(
        ORG, COLLECTION, MIRROR, tags, writes=False, spellings={"cy@example.com"}, keys=()
    )
    assert (count.namespace, count.person, count.open, count.oldest_id) == (MIRROR, 7, 2, "m-1")
    assert not capped
    (all_of_them,), _ = await rr.inactive_owned(
        ORG, COLLECTION, MIRROR, tags, writes=True, spellings=(), keys=()
    )
    assert all_of_them.open == 3


async def test_a_departed_owners_count_reads_no_high_decision(world: World) -> None:
    """The worklist entry of an owner who left names their oldest counted decision and
    quotes its owner. Fails when the count of their per-item decisions reads the mirror's
    `high` ones, or when the list of decisions whose owner is not admitted, which names
    no owner, stops reading them."""
    gone = ("decision:owner:k-gone",)
    world.rows = [_row(1, gone)]
    world.records = {"m-1": _record(ITEM_A)}
    await rr.inactive_owned(
        ORG, COLLECTION, MIRROR, {gone[0]: 7}, writes=True, spellings=(), keys=()
    )
    assert world.with_high == [False]
    await rr.unadmitted_owners(ORG, COLLECTION, MIRROR, writes=True, spellings=(), keys=())
    assert world.with_high == [False, True]


async def test_a_departed_owners_count_past_the_bound_is_a_floor(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the per-item read of a departed owner's decisions stops at its bound and
    still answers its count as exact."""
    monkeypatch.setattr(rr.decision_mirror, "MIRROR_FETCH_MAX", 2)
    gone = ("decision:owner:k-gone",)
    world.rows = [_row(n, gone) for n in (1, 2, 3)]
    world.records = {r.memory_id: _record(ITEM_A) for r in world.rows}
    (count,), capped = await rr.inactive_owned(
        ORG, COLLECTION, MIRROR, {gone[0]: 7}, writes=True, spellings=(), keys=()
    )
    assert (count.open, count.oldest_id, capped) == (2, "m-2", True)


async def test_one_worklist_count_of_the_per_item_kinds_reads_each_fact_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one count-only `namespace.worklist` call, as the Review queue's badge
    makes it, naming `discussion_decision`, `decision_owner_inactive` and
    `decision_owner_unadmitted` over a mirror of 1,000 open owned per-item decisions, sends
    a read beyond those listed below or any other statement: the listers page through the
    same decisions, and the request reads each record, each item's participants and each
    list verdict once, whichever lister asks first. None of the reads grows with the rows."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import per_item_scope, request_work
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.identity.api.models_worklist import NamespaceWorklistInput
    from server.identity.app import namespace_worklist
    from server.memory.app import decision_trust
    from server.memory.app import worklist as worklist_app
    from server.memory.domain.worklist import (
        DECISION_OWNER_INACTIVE,
        DECISION_OWNER_UNADMITTED,
        DISCUSSION_DECISION,
        Caller,
    )
    from server.memory.store import review_queue as queue_store
    from server.operations.base import Role
    from tests.unit.ch_fake import RecordingCH

    items = [f"https://docs.example.com/i{n}" for n in range(50)]
    owners = {0: "k-gone", 2: "k-bo"}  # by n % 10; every other decision is Ana's
    world.rows = [
        _row(n, (f"decision:owner:{owners.get(n % 10, 'k-ana')}",)) for n in range(1, 1001)
    ]
    world.records = {
        r.memory_id: _record(items[n % 50], keys=(owners.get(n % 10, "k-ana"),))
        for n, r in enumerate(world.rows, start=1)
    }
    world.left = {"decision:owner:k-gone": 7}
    world.reading = frozenset({"ana@example.com", "bo@example.com", "cy@example.com"})
    # Cy took part in the even items; every list admits Cy and the writer, and every
    # fourth refuses Ana. Bo took part in none, so Bo's holder is found among the readers.
    world.participants = {
        item: _took("ana@example.com", *(("cy@example.com",) if i % 2 == 0 else ()))
        for i, item in enumerate(items)
    }
    world.lists = {
        item: {"cy@example.com", "wes@example.com", *(("ana@example.com",) if i % 4 else ())}
        for i, item in enumerate(items)
    }
    reads: list[str] = []
    newest = sorted(world.rows, key=lambda r: (-r.said.timestamp(), r.memory_key))

    async def queue_keys(
        org: str, namespace: str, f: Any, *, limit: int, **_: Any
    ) -> queue_store.KeyPage:
        reads.append(f"queue_keys:{namespace}")
        if namespace != MIRROR:
            return queue_store.KeyPage([], 0, 0)
        keys = [
            queue_store.QueueKey(
                r.memory_key,
                r.memory_id,
                MIRROR,
                world.records[r.memory_id]["origin_item"],
                "chat",
                r.said,
                False,
                False,
                ("unconfirmed",),
                EXTRACTOR[0],
            )
            for r in newest
        ]
        return queue_store.KeyPage(keys[: limit + 1], len(keys), 0)

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        reads.append("admission_plan")
        bound = {("s1", MIRROR): COLLECTION}
        return SimpleNamespace(sources=bound, marked=True, failed=False, unread=False)

    async def admitted_copies(plan: Any, namespace: str, copies: list[Any]) -> list[Any]:
        reads.append("admitted_copies")
        return [SimpleNamespace(document={"namespace": m, "source_uri": u}) for m, u in copies]

    async def item_mirror(org: str, collection: str) -> str:
        return MIRROR if collection == COLLECTION else ""

    async def caller_ids(org: str, actor: Any) -> decision_trust.CallerIds:
        return decision_trust.CallerIds(("cy@example.com",), frozenset({"k-cy"}))

    async def caller_on(org: str, namespace: str) -> Caller:
        return Caller("viewer", "cy@example.com")

    async def ready() -> bool:
        return True

    def counted(name: str, read: Any) -> Any:
        async def reading(*args: Any, **kw: Any) -> Any:
            reads.append(name)
            return await read(*args, **kw)

        return reading

    for module, name in (
        (rr.readers, "people_holding"),
        (rr.aliases, "verified_ties"),
        (rr.decision_mirror.mirrors, "home_of"),
    ):
        monkeypatch.setattr(module, name, counted(name, getattr(module, name)))
    ch = RecordingCH().install(monkeypatch)  # no route: any other statement fails
    monkeypatch.setattr(rr.decision_mirror, "admit", _ADMIT)
    monkeypatch.setattr(rr.decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(rr.decision_mirror.source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(rr.decision_mirror.source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(rr.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(queue_store, "queue_keys", queue_keys)
    monkeypatch.setattr(worklist_app, "caller_ids", caller_ids)
    monkeypatch.setattr(decision_trust, "caller_ids", caller_ids)
    monkeypatch.setattr(worklist_app, "review_fleet_ready", ready)
    monkeypatch.setattr(namespace_worklist, "caller_on", caller_on)
    kinds = [DISCUSSION_DECISION, DECISION_OWNER_INACTIVE, DECISION_OWNER_UNADMITTED]
    with (
        request_work.bind(request_work.begin()),
        per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)),
    ):
        set_current_auth(
            AuthInfo(
                subject="cy@example.com",
                org=ORG,
                namespaces=(COLLECTION,),
                roles=(Role.VIEWER,),
                is_service_account=False,
            )
        )
        out = await namespace_worklist.handle_namespace_worklist(
            NamespaceWorklistInput(org=ORG, namespace=COLLECTION, kinds=kinds, count_only=True)
        )
    assert out.not_listed == []
    assert [(k.kind, k.total, k.capped) for k in out.kinds] == [
        (DISCUSSION_DECISION, 1000, False),
        (DECISION_OWNER_INACTIVE, 1, False),
        (DECISION_OWNER_UNADMITTED, 1, False),
    ]
    reads += world.reads
    assert sorted(reads) == sorted(
        [
            f"queue_keys:{COLLECTION}",
            f"queue_keys:{MIRROR}",  # discussion_decision's per-item leg
            "open_owned_rows",  # the departed owners' decisions
            "open_owned_rows",  # every owned decision, for owner_unadmitted
            "records:" + ",".join(sorted(r.memory_key for r in world.rows)),
            "admission_plan",
            "admitted_copies",
            "participants_of",
            "home_of",
            "people_holding",  # the collection's writers, for the no-reviewer check
            # The participants of the items Cy reviews none of, then the owners who took
            # part in their items: their accounts, and which of those read the collection.
            *["verified_ties", "holding"] * 2,
            "people_reading",  # Bo, who took part in none
            "identify_principals",
        ]
    )
    # The no-reviewer check, then the owner check: one list read each.
    assert (len(world.asked), world.first_only) == (2, [True, False])
    assert ch.calls == []


@pytest.mark.parametrize("role", ["viewer", "writer", "admin"])
async def test_a_caller_admitted_to_no_per_item_decision_reads_the_same_whatever_the_mirror_holds(
    world: World, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Fails when a count-only `namespace.worklist` call naming the per-item kinds, a
    listing of `discussion_decision`, or a collection admin's count of decisions no one may
    review, by a caller whose lists admit no per-item decision, counts a different number
    of statements or bytes in the request's work bag (`Server-Timing`) when the mirror
    holds refused decisions than when it holds none, or marks the request as one that read
    a mirror: each read of the mirror, of its decisions' records and participants and of
    who left runs as private work. The listing must serve the collection's own decisions
    alike when the mirror holds more newer rows than its leg reads: a worklist has no next
    page, so none of them is left past the leg's bound."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import ch_request_cost, per_item_scope, request_work
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.identity.api.models_worklist import NamespaceWorklistInput
    from server.identity.app import namespace_worklist
    from server.memory.app import decision_owners, decision_trust
    from server.memory.app import review_queue as rq
    from server.memory.app import worklist as worklist_app
    from server.memory.domain.worklist import (
        DECISION_OWNER_INACTIVE,
        DECISION_OWNER_UNADMITTED,
        DISCUSSION_DECISION,
        Caller,
    )
    from server.memory.store import review_queue as queue_store
    from server.operations.base import Role

    def stated(read: Any, rows: Any = len) -> Any:
        """`read`, noting in the work bag one statement whose bytes grow with its rows."""

        async def reading(*args: Any, **kw: Any) -> Any:
            found = await read(*args, **kw)
            n = rows(found)
            summary = {"read_rows": n, "read_bytes": 100 * n + 10, "elapsed_ns": 1_000}
            ch_request_cost.note_result_summary(SimpleNamespace(summary=summary))
            return found

        return reading

    def key(r: OwnedRow, namespace: str, item: str) -> queue_store.QueueKey:
        return queue_store.QueueKey(
            r.memory_key,
            r.memory_id,
            namespace,
            item,
            "chat",
            r.said,
            False,
            False,
            ("unconfirmed",),
            EXTRACTOR[0],
        )

    # The collection's own decisions, newest first, said ten days before every mirror row.
    days = [T0 - timedelta(days=10, hours=n) for n in range(15)]
    own = [
        key(
            OwnedRow(f"own-{n}", f"m-own-{n}", EXTRACTOR, at, (), "", False),
            COLLECTION,
            f"chat://{n}",
        )
        for n, at in enumerate(days)
    ]

    async def queue_keys(org: str, namespace: str, f: Any, *, limit: int, **_: Any) -> Any:
        if namespace != MIRROR:
            return queue_store.KeyPage(own[: limit + 1], len(own), 0)
        held = [
            key(r, MIRROR, world.records[r.memory_id]["origin_item"])
            for r in sorted(world.rows, key=lambda r: (-r.said.timestamp(), r.memory_key))
        ]
        return queue_store.KeyPage(held[: limit + 1], len(held), 0)

    async def count_by_owner(org: str, namespace: Any, owners: Any, **_: Any) -> list[Any]:
        return []

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        bound = {("s1", MIRROR): COLLECTION}
        return SimpleNamespace(sources=bound, marked=True, failed=False, unread=False)

    async def admitted_copies(plan: Any, namespace: str, copies: list[Any]) -> list[Any]:
        return []  # the caller's lists refuse every item

    async def item_mirror(org: str, collection: str) -> str:
        return MIRROR if collection == COLLECTION else ""

    async def caller_ids(org: str, actor: Any) -> decision_trust.CallerIds:
        return decision_trust.CallerIds(("cy@example.com",), frozenset({"k-cy"}))

    async def caller_on(org: str, namespace: str) -> Caller:
        return Caller(role, "cy@example.com")

    async def ready() -> bool:
        return True

    for module, name, rows in (
        (rr.owners_store, "open_owned_rows", len),
        (rr, "active_decision_records", len),
        (rr.discussion_reads, "participants_of", len),
        (rr.decision_owners, "inactive_keys", lambda found: len(found.owner_tags)),
    ):
        monkeypatch.setattr(module, name, stated(getattr(module, name), rows))
    monkeypatch.setattr(queue_store, "queue_keys", stated(queue_keys, lambda p: len(p.rows)))
    monkeypatch.setattr(decision_owners.store, "count_by_owner", stated(count_by_owner))
    monkeypatch.setattr(rr.decision_mirror, "admit", _ADMIT)
    monkeypatch.setattr(rr.decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(rr.decision_mirror.source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(rr.decision_mirror.source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(rr.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(worklist_app, "caller_ids", caller_ids)
    monkeypatch.setattr(decision_trust, "caller_ids", caller_ids)
    monkeypatch.setattr(worklist_app, "review_fleet_ready", ready)
    monkeypatch.setattr(namespace_worklist, "caller_on", caller_on)
    kinds = [DISCUSSION_DECISION, DECISION_OWNER_INACTIVE, DECISION_OWNER_UNADMITTED]
    granted = Role[role.upper()]

    async def read() -> tuple[int, int, bool, list[tuple[str, int]], Any, Any]:
        bag = request_work.begin()
        with (
            request_work.bind(bag),
            per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)),
        ):
            set_current_auth(
                AuthInfo(
                    subject="cy@example.com",
                    org=ORG,
                    namespaces=(COLLECTION,),
                    roles=(granted,),
                    is_service_account=False,
                )
            )
            out = await namespace_worklist.handle_namespace_worklist(
                NamespaceWorklistInput(org=ORG, namespace=COLLECTION, kinds=kinds, count_only=True)
            )
            listed = await worklist_app._discussion_decisions(
                ORG, COLLECTION, 20, Caller(role, "cy@example.com")
            )
            grants = rq._Grants(role != "viewer", role == "admin")
            waiting = await rq._no_reviewer_count(ORG, COLLECTION, MIRROR, grants)
        totals = [(k.kind, k.total) for k in out.kinds]
        return bag.ch_statements, bag.ch_read_bytes, bag.mirror_marked, totals, listed, waiting

    world.left = {"decision:owner:k-gone": 7}  # the directory reads the same both times
    empty = await read()
    # More refused rows than a leg reads, all newer than the collection's own decisions.
    bound = rr.decision_mirror.MIRROR_FETCH_MAX
    world.rows = [
        _row(n, (f"decision:owner:{'k-gone' if n % 3 else 'k-ana'}",)) for n in range(bound + 5)
    ]
    world.records = {r.memory_id: _record(ITEM_A) for r in world.rows}
    world.lists = {ITEM_A: set()}  # nobody may review them: an admin counts them
    refused = await read()
    assert refused[:5] == empty[:5] and not refused[2]
    assert empty[3] == [(DISCUSSION_DECISION, 15), (DECISION_OWNER_INACTIVE, 0)] + [
        (DECISION_OWNER_UNADMITTED, 0)
    ]
    total, capped, entries = empty[4]
    assert (total, capped) == (15, False)
    assert [e.ref for e in entries] == [k.memory_id for k in own]
    # An admin counts the newest `bound` of them, a floor.
    assert (empty[5], refused[5]) == ((0, False), (bound, True) if role == "admin" else (0, False))


@pytest.mark.parametrize("scoped", [False, True])
async def test_a_request_no_per_item_decision_may_be_served_to_reads_none_of_the_mirror(
    world: World, monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    """Fails when a read outside a request, as the findings pass's worklist read is, or one
    under a scope that serves no per-item content, reads the mirror's key page, owned rows
    or records though its list check could admit none of them, an admin's count of the
    decisions no one may review included."""
    from contextlib import nullcontext

    from server.core import per_item_scope
    from server.core.per_item_scope import Items, PerItemScope, Rows
    from server.memory.app import review_queue as rq
    from server.memory.app.decision_trust import CallerIds

    async def queue_keys(*_: Any, **__: Any) -> Any:
        world.reads.append("queue_keys")
        return rq.store.KeyPage([], 0, 0)

    monkeypatch.setattr(rr.decision_mirror, "serves_items", _SERVES)
    monkeypatch.setattr(rq.store, "queue_keys", queue_keys)
    world.rows = [_row(n) for n in (1, 2, 3)]
    world.records = {r.memory_id: _record(ITEM_A) for r in world.rows}
    f = rq.store.QueueFilters(origins=("chat",), since=None, kinds=("unconfirmed",))
    left = {"decision:owner:k-ana": 1}
    none = PerItemScope(Items.NONE, Rows.NONE)
    with per_item_scope.bound(none) if scoped else nullcontext():
        leg = await rq.per_item_leg(
            ORG, COLLECTION, MIRROR, f, caller="", ids=CallerIds(), writes=True, size=10
        )
        owned = await rr.unadmitted_owners(
            ORG, COLLECTION, MIRROR, writes=True, spellings=(), keys=()
        )
        inactive = await rr.inactive_owned(
            ORG, COLLECTION, MIRROR, left, writes=True, spellings=(), keys=()
        )
        waiting = await rq._no_reviewer_count(ORG, COLLECTION, MIRROR, rq._Grants(True, True))
    assert (leg.keys, leg.bound, owned, inactive) == ([], None, ([], None), ([], False))
    assert waiting == (0, False)
    assert world.reads == []


@pytest.mark.parametrize("failed", ["before", "during"])
async def test_a_page_whose_list_check_failed_raises_rather_than_admit_none(
    world: World, monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    """Fails when the list check of a page of per-item decisions answers none admitted once
    its plan's read failed, before the check or during it: a queue page or a count would
    then leave every private decision out with no note that they went unchecked."""
    from server.core import per_item_scope, request_work
    from server.core.errors import BackendUnavailableError
    from server.core.per_item_scope import Items, PerItemScope, Rows

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        bound = {("s1", MIRROR): COLLECTION}
        return SimpleNamespace(sources=bound, marked=True, failed=failed == "before", unread=False)

    async def admitted_copies(plan: Any, namespace: str, copies: list[Any]) -> list[Any]:
        plan.failed = True
        return []

    monkeypatch.setattr(rr.decision_mirror, "admit", _ADMIT)
    monkeypatch.setattr(rr.decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(rr.decision_mirror.source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(rr.decision_mirror.source_documents, "admitted_copies", admitted_copies)
    world.rows = [_row(1)]
    world.records = {"m-1": _record(ITEM_A)}
    with (
        request_work.bind(request_work.begin()),
        per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)),
        pytest.raises(BackendUnavailableError),
    ):
        await rr.page_rights(
            ORG,
            COLLECTION,
            MIRROR,
            {"m-1": ("key-1", EXTRACTOR[0])},
            writes=True,
            spellings=(),
            keys=(),
        )
