"""Person identities stamped on a turn map's participants: only by a write that holds its
source (`write_item`, the turn backfill in test_turn_backfill.py), after the speaker
suppression and the attribution opt-out, in the source's registration namespace; a map
recorded with no source in hand (a move's copy, a carried rewrite, an upload) keeps the
keys it holds."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from server.knowledge.app import discussion_writes, identity_stream, source_gate, source_sync
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, Participant, TurnMap
from server.memory.app import person_identity
from server.memory.domain.person_identity import (
    IDENTITIES_MAX,
    IdentityScope,
    ParticipantRef,
    PersonIdentity,
)
from tests.unit import speaker_world as sw
from tests.unit.test_discussion_writes import (
    MIRRORED_SRC,
    SPEAKER_SRC,
    F,
    OptOuts,
    Suppressed,
    _doc,
    _gate,
)

ANA = replace(sw.ANA, email_verified=True)
BEN = replace(sw.BEN, email_verified=True)
# The sources with their identity stream on, whose writes read the records it keyed.
STREAM_SRC = replace(SPEAKER_SRC, identity_stream=True)
MIRRORED_STREAM_SRC = replace(MIRRORED_SRC, identity_stream=True)


class Identified:
    """Each `identify` call (its refs and scope), answering a verified email's key, and
    the maps `write_item` handed to the document write."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[list[ParticipantRef], IdentityScope | None]] = []
        self.written: list[TurnMap] = []

        async def identify(
            org: str,
            refs: Sequence[ParticipantRef],
            *,
            scope: IdentityScope | None,
            linked: dict[str, tuple[str, ...]] | None = None,
        ) -> list[PersonIdentity]:
            self.calls.append((list(refs), scope))
            return [
                PersonIdentity((f"key-{r.email}",), frozenset({"email"}))
                if r.email_verified
                else PersonIdentity()
                for r in refs
            ]

        monkeypatch.setattr(person_identity, "identify", identify)

    def capture(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Record each map `write_document` is handed, after any other fake of it."""
        inner = source_sync.write_document

        async def write_document(*args: Any, **kw: Any) -> bool:
            self.written.append(kw["turn_map"])
            return await inner(*args, **kw)

        monkeypatch.setattr(source_sync, "write_document", write_document)

    def emails(self) -> list[list[str]]:
        return [[r.email for r in refs] for refs, _ in self.calls]


def _item(*people: Participant) -> DiscussionItem:
    d = sw.meeting("zoom://m/1", [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)], people)
    meta = ItemMeta("rec1", d.source_uri, d.item_type, d.item_time, d.row.title)
    return DiscussionItem(meta, d.row.title, d.text, d.turn_map, {})


async def test_a_write_stamps_after_the_suppression_in_the_sources_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A participant a keep-out entry names is gone before identification, and the one
    left is stamped with what its own verified email gives, in the registration's scope."""
    Suppressed(monkeypatch)
    ident = Identified(monkeypatch)
    ident.capture(monkeypatch)
    await discussion_writes.write_item(STREAM_SRC, F, _item(ANA, BEN), ingested_format="t")
    [(refs, scope)] = ident.calls
    assert scope == IdentityScope("eng", identity_stream.origin(STREAM_SRC))
    assert refs == [ParticipantRef("ben@acme.com", email_verified=True)]
    [tm] = ident.written
    assert [(p.name, p.person_keys) for p in tm.participants] == [
        ("Ben Ode", ("key-ben@acme.com",))
    ]


async def test_a_person_on_the_opt_out_list_is_never_identified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opt-out reads a listed person's turns as `Participant` and drops the
    participant before identification, so no key of that person is stored."""
    OptOuts(monkeypatch)
    ident = Identified(monkeypatch)

    async def write_document(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(source_sync, "write_document", write_document)
    ident.capture(monkeypatch)
    await discussion_writes.write_item(SPEAKER_SRC, F, _item(ANA, BEN), ingested_format="t")
    assert ident.emails() == [["ben@acme.com"]]
    [tm] = ident.written
    assert [(p.name, p.person_keys) for p in tm.participants] == [
        ("Ben Ode", ("key-ben@acme.com",))
    ]


async def test_a_mirrored_sources_scope_is_its_registrations_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its document lives in the mirror, while its identity stream writes the records its
    store ids name into the namespace the source is registered in."""
    Suppressed(monkeypatch, sources={"calls": (4,)})
    ident = Identified(monkeypatch)
    await discussion_writes.write_item(MIRRORED_STREAM_SRC, F, _item(ANA, BEN), ingested_format="t")
    [(_, scope)] = ident.calls
    assert scope == IdentityScope("eng", identity_stream.origin(MIRRORED_STREAM_SRC))


async def test_a_held_items_participants_are_stamped_like_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The write reads the holds itself: they name another source, and a hold covers its address.
    s = Suppressed(monkeypatch, holds=(4,), sources={"other": (4,)})
    ident = Identified(monkeypatch)
    ident.capture(monkeypatch)
    with source_gate.bound(_gate(SPEAKER_SRC, s.entry, {})):
        await discussion_writes.write_item(SPEAKER_SRC, F, _item(ANA, BEN), ingested_format="t")
    assert ident.emails() == [["ana@acme.com", "ben@acme.com"]]
    [tm] = ident.written
    assert [p.person_keys for p in tm.participants] == [
        ("key-ana@acme.com",),
        ("key-ben@acme.com",),
    ]


async def test_stamp_keeps_each_map_and_batches_the_participants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = Identified(monkeypatch)
    many = tuple(
        Participant(f"p{i}", f"p{i}@acme.com", "", email_verified=True) for i in range(600)
    )
    first, second = sw.meeting("zoom://a", []).turn_map, sw.meeting("zoom://b", []).turn_map
    maps = [replace(first, participants=many[:550]), replace(second, participants=many[550:])]
    out = await discussion_writes.stamp(SPEAKER_SRC, maps)
    assert [len(refs) for refs, _ in ident.calls] == [IDENTITIES_MAX, 100]
    assert [len(tm.participants) for tm in out] == [550, 50]
    assert [p.person_keys for tm in out for p in tm.participants] == [
        (f"key-p{i}@acme.com",) for i in range(600)
    ]
    assert [replace(tm, participants=()) for tm in out] == [
        replace(tm, participants=()) for tm in maps
    ]


async def test_an_unkeyed_participant_is_handed_no_identifier_and_gets_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A participant `unkeyed` names reaches identification with no identifier, so none
    of its identifiers is hashed or read; the others of its map and every other map's are
    stamped as usual."""
    ident = Identified(monkeypatch)
    first = replace(sw.meeting("zoom://a", []).turn_map, participants=(ANA, BEN))
    second = replace(sw.meeting("zoom://b", []).turn_map, participants=(ANA,))
    out = await discussion_writes.stamp(SPEAKER_SRC, [first, second], unkeyed=[(0,), ()])
    assert ident.emails() == [["", "ben@acme.com", "ana@acme.com"]]
    assert [[p.person_keys for p in tm.participants] for tm in out] == [
        [(), ("key-ben@acme.com",)],
        [("key-ana@acme.com",)],
    ]
    assert [p.email for tm in out for p in tm.participants] == [
        "ana@acme.com",
        "ben@acme.com",
        "ana@acme.com",
    ]


async def test_only_an_upstream_author_id_may_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chat member's id and a code-host or tracker author's id may link their records;
    a meeting store's user id and an id of a kind that keys no author never do, as
    `Participant.upstream_id` says."""
    ident = Identified(monkeypatch)
    people = (
        Participant("Ada", "", "U01ADA", store_kind="slack"),
        Participant("Ada Ruiz", "", "1001", store_kind="github"),
        Participant("Ada Ruiz", "", "5d3c2b1a-0001", store_kind="linear"),
        Participant("Ana Ruiz", "", "u1"),
        Participant("Ana Ruiz", "", "u2", store_kind="recording"),
    )
    tm = replace(sw.meeting("zoom://m/1", []).turn_map, participants=people)
    await discussion_writes.stamp(SPEAKER_SRC, [tm])
    [(refs, _)] = ident.calls
    assert refs == [
        ParticipantRef(store_id="U01ADA", linkable=True),
        ParticipantRef(store_id="1001", linkable=True),
        ParticipantRef(store_id="5d3c2b1a-0001", linkable=True),
        ParticipantRef(store_id="u1", linkable=False),
        ParticipantRef(store_id="u2", linkable=False),
    ]


def _record_world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Real identification over a fake record store whose stream keyed `U01ADA`."""
    from server.core import keyed_hash
    from tests.unit.test_person_identify import World

    async def opened() -> bool:
        return True

    monkeypatch.setattr(person_identity, "identities_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    world = World(monkeypatch)
    world.records["U01ADA"] = ("key-ada",)
    return world


async def test_a_turns_stamps_read_a_store_ids_record_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stamps of one sync turn keep what they read, so a member of many of its items
    is read once; a stamp outside the turn reads the record again."""
    world = _record_world(monkeypatch)
    member = Participant("Ada", "", "U01ADA", store_kind="slack")
    tm = replace(sw.meeting("zoom://m/1", []).turn_map, participants=(member,))
    with discussion_writes.turn_reads():
        first = await discussion_writes.stamp(STREAM_SRC, [tm])
        second = await discussion_writes.stamp(STREAM_SRC, [tm])
    assert [r["store_ids"] for r in world.reads] == [["U01ADA"]]
    outside = await discussion_writes.stamp(STREAM_SRC, [tm])
    assert [r["store_ids"] for r in world.reads] == [["U01ADA"], ["U01ADA"]]
    assert [m.participants[0].person_keys for m in (*first, *second, *outside)] == [
        ("key-ada",)
    ] * 3


async def test_a_source_whose_identity_stream_is_off_reads_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a source's own identity stream keys records its writes link by, so a source
    whose stream is off stamps a member id with no key and reads nothing for it, while a
    verified email still gives its key."""
    world = _record_world(monkeypatch)
    member = Participant("Ada", "", "U01ADA", store_kind="slack")
    tm = replace(sw.meeting("zoom://m/1", []).turn_map, participants=(member, BEN))
    [out] = await discussion_writes.stamp(SPEAKER_SRC, [tm])
    assert world.reads == []
    ada, ben = out.participants
    assert ada.person_keys == () and len(ben.person_keys) == 1


async def test_a_recorded_map_keeps_its_keys_and_identifies_no_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move's copy, a carried rewrite and an upload record their map with no source in
    hand: a copy moved beside a source of the same name, whose stream keys the same store
    id, keeps the keys its own source's write stamped and gets none from that stream."""
    ident = Identified(monkeypatch)
    inserted: list[list[tuple[Any, TurnMap]]] = []

    async def write(items: Any, **_: Any) -> None:
        inserted.append(list(items))

    monkeypatch.setattr(discussion_writes.discussion_turns, "write_turn_maps", write)
    member = Participant("Ada", "", "U01ADA", store_kind="slack", person_keys=("key-a",))
    tm = replace(sw.meeting("zoom://m/1", []).turn_map, participants=(member,))
    assert await discussion_writes.record_turn_map(_doc(namespace="other"), tm)
    assert await discussion_writes.record_turn_maps([(_doc(namespace="other"), tm)])
    assert [[m.participants for _, m in call] for call in inserted] == [[(member,)], [(member,)]]
    assert ident.calls == []
