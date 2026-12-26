"""`person_identity.identify`: a participant is keyed by its own verified email and by the
person record its own upstream id names in the writing source's identity stream, never
by a name, an unverified email or the directory; and a map is never refused for what
cannot be read."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from server.auth import aliases
from server.core import instances, keyed_hash
from server.memory.app import entity_key, person_identity

# Taken at import, before the conftest's autouse fixture replaces the module attribute.
from server.memory.app.person_identity import identities_open as real_identities_open
from server.memory.domain.entity_kinds import EntitySpec, MatchKeySpec
from server.memory.domain.person_identity import (
    IDENTITIES_MAX,
    PERSON_IDENTITY_MIGRATION,
    PERSON_KEYS_MAX,
    IdentityScope,
    ParticipantRef,
    PersonIdentity,
    email_keys,
)
from server.memory.store import entity_records
from server.observability import metrics
from server.settings import settings

ORG = "acme"
SCOPE = IdentityScope("people", "stream:chat")
PERSON = EntitySpec(
    key_pattern="[A-Za-z0-9]{1,32}",
    names=["name"],
    match_keys=[MatchKeySpec(name="email", contact=True)],
    person=True,
)
TEAM = EntitySpec(key_pattern="[a-z]{1,32}", names=["name"])


class _Counter:
    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, Any]]] = []

    def add(self, n: int, attributes: dict[str, Any]) -> None:
        self.calls.append((n, attributes))

    def by_basis(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for n, attrs in self.calls:
            out[attrs["basis"]] = out.get(attrs["basis"], 0) + n
        return out


class World:
    """The records the scope's identity stream keyed by store id, the reads made, and the
    counter of identities."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.records: dict[str, tuple[str, ...]] = {}
        self.reads: list[dict[str, Any]] = []
        self.kinds: dict[str, EntitySpec] = {"employee": PERSON, "team": TEAM}
        self.counter = _Counter()
        self.fail_read = False
        monkeypatch.setattr(entity_records, "store_id_records", self._store_id_records)
        monkeypatch.setattr(person_identity, "load_entity_kinds", self._kinds)
        monkeypatch.setattr(metrics, "_person_identified", self.counter)

    async def _kinds(self, org: str, namespace: str) -> Mapping[str, EntitySpec]:
        return self.kinds

    async def _store_id_records(
        self,
        org: str,
        namespace: str,
        kinds: Sequence[str],
        store_ids: Sequence[str],
        *,
        origin: str,
        history_days: int,
    ) -> dict[str, tuple[str, ...]]:
        self.reads.append(
            {
                "org": org,
                "namespace": namespace,
                "kinds": list(kinds),
                "store_ids": list(store_ids),
                "origin": origin,
                "history_days": history_days,
            }
        )
        if self.fail_read:
            raise RuntimeError("store down")
        return {i: self.records[i] for i in store_ids if i in self.records}


@pytest.fixture
def entity_hash_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> None:
    async def yes() -> bool:
        return True

    monkeypatch.setattr(person_identity, "identities_open", yes)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, entity_hash_key: None, opened: None) -> World:
    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("a participant is never identified through the directory")

    monkeypatch.setattr(aliases, "verified_tie", never)
    monkeypatch.setattr(aliases, "_rows", never)
    return World(monkeypatch)


def _key(email: str) -> str:
    [key] = email_keys(ORG, [email])
    return key


def ana(**over: Any) -> ParticipantRef:
    return ParticipantRef(**({"email": "ana@example.com"} | over))


def member(store_id: str, **over: Any) -> ParticipantRef:
    """A chat member: its store id an upstream author id."""
    fields: dict[str, Any] = {"store_id": store_id, "linkable": True}
    return ParticipantRef(**(fields | over))


async def test_a_verified_email_gives_its_key_and_an_unverified_one_none(world: World) -> None:
    verified, unverified = await person_identity.identify(
        ORG, [ana(email_verified=True), ana()], scope=SCOPE
    )
    assert verified == PersonIdentity((_key("ana@example.com"),), frozenset({"email"}))
    assert unverified == PersonIdentity()
    assert world.reads == []  # no store id to link
    assert world.counter.by_basis() == {"email": 1, "none": 1}


async def test_a_chat_member_links_the_keys_of_its_record_in_the_sources_own_stream(
    world: World, settings_override: Any
) -> None:
    settings_override(knowledge_entity_catalog_history_days=30)
    linked = (_key("ada@example.com"), _key("ada.ruiz@example.com"))
    world.records["U01ADA"] = tuple(sorted(linked))
    [ada] = await person_identity.identify(ORG, [member("U01ADA")], scope=SCOPE)
    assert ada == PersonIdentity(tuple(sorted(linked)), frozenset({"upstream_id"}))
    # Only the person kinds of the source's registration namespace, under its own origin,
    # in the history window: another source's record of the same id is never read.
    assert world.reads == [
        {
            "org": ORG,
            "namespace": "people",
            "kinds": ["employee"],
            "store_ids": ["U01ADA"],
            "origin": "stream:chat",
            "history_days": settings.knowledge_entity_catalog_history_days,
        }
    ]
    assert world.counter.by_basis() == {"upstream_id": 1}


async def test_an_email_and_a_linked_record_give_both_keys_counted_once_each(
    world: World,
) -> None:
    world.records["U01ADA"] = (_key("ada@example.com"),)
    [ada] = await person_identity.identify(
        ORG, [member("U01ADA", email="ada@example.com", email_verified=True)], scope=SCOPE
    )
    assert ada == PersonIdentity((_key("ada@example.com"),), frozenset({"email", "upstream_id"}))
    assert world.counter.by_basis() == {"email": 1, "upstream_id": 1}


async def test_a_store_id_that_is_no_upstream_author_id_links_nothing(world: World) -> None:
    """A meeting store's user id: the speaker erasure does not match a participant by it."""
    world.records["u1"] = (_key("ana@example.com"),)
    [meeting] = await person_identity.identify(
        ORG, [ana(store_id="u1", email="", email_verified=False)], scope=SCOPE
    )
    assert meeting == PersonIdentity()
    assert world.reads == []


async def test_a_name_never_identifies_anyone(world: World) -> None:
    """A participant known only by the name `Ada Ruiz` hands identification no
    identifier, and a store id the store answers no keys for links nothing, though another
    store id's record holds a verified email. That the store answers none for a record
    with names only is test_entity_records_store_ids.py's."""
    world.records["U02ADA"] = (_key("ada@example.com"),)
    by_name, named_only = await person_identity.identify(
        ORG, [ParticipantRef(), member("U01ADA")], scope=SCOPE
    )
    assert by_name == named_only == PersonIdentity()
    assert [r["store_ids"] for r in world.reads] == [["U01ADA"]]
    assert world.counter.by_basis() == {"none": 2}


async def test_without_a_scope_a_store_id_links_nothing(world: World) -> None:
    world.records["U01ADA"] = (_key("ada@example.com"),)
    [ada] = await person_identity.identify(ORG, [member("U01ADA")], scope=None)
    assert ada == PersonIdentity() and world.reads == []


async def test_a_namespace_with_no_person_kind_reads_no_record(world: World) -> None:
    world.kinds = {"team": TEAM}
    [ada] = await person_identity.identify(ORG, [member("U01ADA")], scope=SCOPE)
    assert ada == PersonIdentity() and world.reads == []


async def test_a_record_past_the_keys_bound_is_cut_after_the_own_email_and_counted(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    many = sorted(_key(f"ada{i}@example.com") for i in range(20))
    world.records["U01ADA"] = tuple(many)
    own = _key("zed@example.com")
    with caplog.at_level(logging.INFO, logger=person_identity.log.name):
        [ada] = await person_identity.identify(
            ORG, [member("U01ADA", email="zed@example.com", email_verified=True)], scope=SCOPE
        )
    assert len(ada.keys) == PERSON_KEYS_MAX and list(ada.keys) == sorted(ada.keys)
    assert own in ada.keys
    assert set(ada.keys) - {own} == set(many[: PERSON_KEYS_MAX - 1])
    assert "keys_cut=1" in caplog.text
    assert "example.com" not in caplog.text and "Ada" not in caplog.text


async def test_a_call_with_nothing_cut_or_unread_logs_no_line(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.records["U01ADA"] = (_key("ada@example.com"),)
    with caplog.at_level(logging.INFO, logger=person_identity.log.name):
        await person_identity.identify(
            ORG, [ana(email_verified=True), member("U01ADA"), ParticipantRef()], scope=SCOPE
        )
    assert caplog.records == []
    assert world.counter.by_basis() == {"email": 1, "upstream_id": 1, "none": 1}


async def test_before_the_fleet_runs_the_mark_nothing_is_identified_or_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no() -> bool:
        return False

    async def no_key() -> None:
        raise AssertionError("the entity key is not loaded before the fleet runs the mark")

    monkeypatch.setattr(person_identity, "identities_open", no)
    monkeypatch.setattr(entity_key, "ensure", no_key)
    world.records["U01ADA"] = (_key("ada@example.com"),)
    found = await person_identity.identify(
        ORG, [ana(email_verified=True), member("U01ADA"), ParticipantRef()], scope=SCOPE
    )
    assert found == [PersonIdentity()] * 3
    assert world.reads == []
    assert world.counter.by_basis() == {"fleet_wait": 2, "none": 1}


async def test_an_unloaded_entity_key_identifies_no_one_and_raises_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The call logs one warning, and no counts line besides it."""

    async def unavailable() -> None:
        raise keyed_hash.EntityKeyUnavailable("drawing", retry_after_s=5)

    monkeypatch.setattr(entity_key, "ensure", unavailable)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    with caplog.at_level(logging.INFO, logger=person_identity.log.name):
        found = await person_identity.identify(
            ORG, [ana(email_verified=True), member("U01ADA")], scope=SCOPE
        )
    assert found == [PersonIdentity()] * 2
    assert world.reads == []
    assert world.counter.by_basis() == {"unavailable": 2}
    assert [r.levelname for r in caplog.records] == ["WARNING"]


async def test_a_failed_record_read_keeps_the_own_emails_key(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.fail_read = True
    with caplog.at_level(logging.INFO, logger=person_identity.log.name):
        with_email, without = await person_identity.identify(
            ORG,
            [member("U01ADA", email="ada@example.com", email_verified=True), member("U02BO")],
            scope=SCOPE,
        )
    assert with_email == PersonIdentity((_key("ada@example.com"),), frozenset({"email"}))
    assert without == PersonIdentity()
    assert world.counter.by_basis() == {"email": 1, "unavailable": 2}
    # the read's own warning, and no counts line besides it: the metric counts the ids
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert "example.com" not in caplog.text


async def test_calls_that_share_their_records_read_each_store_id_once(world: World) -> None:
    """A sync turn keeps what its writes read: an id it holds, linked or not, is not read
    again."""
    world.records["U01ADA"] = (_key("ada@example.com"),)
    linked: dict[str, tuple[str, ...]] = {}
    [first] = await person_identity.identify(ORG, [member("U01ADA")], scope=SCOPE, linked=linked)
    again, bo = await person_identity.identify(
        ORG, [member("U01ADA"), member("U02BO")], scope=SCOPE, linked=linked
    )
    assert first == again == PersonIdentity((_key("ada@example.com"),), frozenset({"upstream_id"}))
    assert bo == PersonIdentity()
    assert [r["store_ids"] for r in world.reads] == [["U01ADA"], ["U02BO"]]
    assert linked == {"U01ADA": (_key("ada@example.com"),), "U02BO": ()}


async def test_a_failed_record_read_is_not_kept(world: World) -> None:
    world.records["U01ADA"] = (_key("ada@example.com"),)
    world.fail_read = True
    linked: dict[str, tuple[str, ...]] = {}
    assert await person_identity.identify(ORG, [member("U01ADA")], scope=SCOPE, linked=linked) == [
        PersonIdentity()
    ]
    assert linked == {}
    world.fail_read = False
    [ada] = await person_identity.identify(ORG, [member("U01ADA")], scope=SCOPE, linked=linked)
    assert ada.keys == (_key("ada@example.com"),)
    assert len(world.reads) == 2


async def test_the_linked_keys_read_is_the_one_identify_makes_and_raises_when_it_fails(
    world: World,
) -> None:
    """The person erasure's preview reads the keys of the records the person's ids name
    as a participant is linked, but a failed read raises there, never answering no link."""
    world.records["U01ADA"] = (_key("ada@example.com"),)
    found = await person_identity.linked_keys(ORG, SCOPE, ["U01ADA", "U02BO"])
    assert found == {"U01ADA": (_key("ada@example.com"),)}
    assert [(r["namespace"], r["kinds"], r["origin"]) for r in world.reads] == [
        (SCOPE.namespace, ["employee"], SCOPE.origin)
    ]
    world.fail_read = True
    with pytest.raises(RuntimeError):
        await person_identity.linked_keys(ORG, SCOPE, ["U01ADA"])


async def test_one_call_takes_at_most_its_bound(world: World) -> None:
    refs = [ParticipantRef()] * (IDENTITIES_MAX + 1)
    with pytest.raises(ValueError, match=str(IDENTITIES_MAX)):
        await person_identity.identify(ORG, refs, scope=SCOPE)
    assert len(await person_identity.identify(ORG, refs[:IDENTITIES_MAX], scope=SCOPE)) == (
        IDENTITIES_MAX
    )


async def test_the_gate_waits_for_the_person_identity_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    assert await real_identities_open() is False
    assert asked == [PERSON_IDENTITY_MIGRATION]
