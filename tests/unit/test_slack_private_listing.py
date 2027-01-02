"""What list, inspect and update show of a `slack` source of private channels, per viewer:
a member its channel in full, counted over the copies that admit it; a namespace admin the
copies do not admit each channel's name and state alone; anyone else nothing, whose follow
block names no channel and no pattern either. A source whose copies every reader of the
namespace reads shows its channels to all of them, over the in-memory registry and the fake
Slack of `test_knowledge_source_slack`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, reach
from server.core import request_work
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import (
    catalog,
    served_counts,
    slack_sources,
    source_access,
    source_items_view,
    source_probes,
    source_titles,
)
from server.knowledge.app import sources as app
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.listing_visibility import NAME_ONLY_FIELDS
from server.observability import degradations, events
from server.transport import arg_check
from tests.unit.slack_fake import TOKEN
from tests.unit.test_knowledge_source_slack import _refusal, _stored, _update, _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_sources import NS, ORG
from tests.unit.test_slack_private_options import (
    MEMBERS,
    MIRROR,
    NAMESPACE,
    OTHER_SECRET,
    SECRET,
    _added,
    _private_add,
    _waiting,
)
from tests.unit.test_slack_private_options import private as private
from tests.unit.test_source_counts_served import _install

MEMBER = to_json(AccessList(emails=("member@example.com",)))
OTHER = to_json(AccessList(emails=("other@example.com",)))
# The ts of the oldest message the last walk of the channel saw: a reading position.
OLDEST_TS = "1765000000.000100"
# Followed channels a source does not read: one an older source reads, one the follow
# limit left out before it was read.
OVERLAP, CAPPED = "G0123THRE", "G0123FOUR"
# Followed channels waiting for their notice: one an update confirms, one left waiting.
CONFIRMED, WAITING = "G0123FIVE", "G0123SIXX"
# A private channel the workspace holds archived: a probe finds it unreadable.
ARCHIVED = "G0123ARCH"
# A follow item as an add and an update store it.
PLANS = {"type": "follow", "include": ["plans-*"], "exclude": ["plans-old-*"]}
# Who reads a source's channels as its namespace's admin, before `seen` stands in for it.
_CHANNEL_ADMIN = app._channel_admin


class _Plan:
    """The mirror plan a request prepares: marked, binding the source with a current
    listing unless `stale`, its reader admitted by the stored lists in `lists`."""

    def __init__(self, source_id: str, *, lists: Sequence[str] = (), stale: bool = False):
        self.sources = {} if stale else {(MIRROR, source_id): NS}
        self.lists = frozenset(lists)
        self.marked, self.unread, self.failed = True, False, False

    def serves(self, namespace: str, source: str) -> bool:
        return (MIRROR, source) in self.sources

    async def admits(self, sets: Sequence[tuple[str, str, str]]) -> frozenset[Any]:
        return frozenset(s for s in sets if s[2] in self.lists)


@pytest.fixture
def seen(world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Who the caller is (`admin`, `lists` its access lists admit, `stale`) and the
    catalogue's count rows of the source's one channel: two copies for the member and three
    for another person in the mirror, four in the namespace."""
    state: dict[str, Any] = {"admin": False, "lists": (), "stale": False}
    counted = {MIRROR: [(MEMBER, 2), (OTHER, 3)], NS: [("", 4)]}

    async def read_stats(
        org: str, namespace: str, ids: Sequence[str], kinds: Sequence[str], pin: Any
    ) -> Any:
        rows = [
            {
                "namespace": namespace,
                "item_key": f"channel:{SECRET}",
                "access_json": access_json,
                "documents": n,
            }
            for access_json, n in counted[namespace]
        ]
        return catalog._StatsRead(
            {
                sid: catalog._Stats(counts=[r | {"source_id": sid} for r in rows], counted=True)
                for sid in ids
            }
        )

    async def prepare(org: str, namespaces: list[str]) -> _Plan:
        return _Plan(_stored(world).source_id, lists=state["lists"], stale=state["stale"])

    async def admin(src: Any, viewer: Any) -> bool:
        return bool(state["admin"])

    async def no_titles(*args: Any, **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(catalog, "_read_stats", read_stats)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_titles, "collect", no_titles)
    # Who reads as the namespace's admin: of a source's channels, and of its listing state.
    monkeypatch.setattr(app, "_channel_admin", admin)
    monkeypatch.setattr(app, "_admin_reads", admin)
    return state


def _with_unread_followed(world: _World) -> None:
    """The namespace-read source's state names two followed channels it does not read:
    one an older source reads and one the follow limit left out before it was read."""
    state = world.store.states["eng-slack"]
    detail = json.loads(state["detail"])
    detail.setdefault("slack_channels", {}).update(
        {
            OVERLAP: {"name": "secret-three", "follow": "overlap"},
            CAPPED: {"name": "secret-four", "follow": "follow_capped"},
        }
    )
    world.store.states["eng-slack"] = {**state, "detail": json.dumps(detail)}


def _with_entry(world: _World, **fields: str) -> None:
    """The channel's entry, under the mirror, holds `fields` as a sync turn writes them."""
    src = _stored(world)
    detail = json.loads(world.store.states[src.source_id]["detail"])
    detail["slack_channels"][SECRET].update(fields)
    world.store.states[src.source_id] = {"state_value": "", "detail": json.dumps(detail)}


def _answers(name: str = "eng-slack") -> tuple[Any, Any]:
    """`name`'s entry as knowledge.source.list answers it, and its inspect answer."""
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=name)
        )
    )
    return next(s for s in listed.sources if s.name == name), inspected


def test_a_member_sees_its_channel_counted_over_the_copies_that_admit_it(
    world: _World, seen: dict[str, Any]
) -> None:
    _added(world, MEMBERS)
    _with_entry(world, oldest_seen=OLDEST_TS)
    seen["lists"] = (MEMBER,)
    for answer in _answers():
        [channel] = answer.channels
        assert (channel.id, channel.name, channel.documents) == (SECRET, "secret-project", 2)
        assert channel.listing_state == "fresh" and channel.oldest_seen and channel.read_from
        [item] = answer.items
        assert (item["id"], bool(item["read_from"])) == (SECRET, True)


def test_a_reader_the_copies_do_not_admit_sees_neither_the_channel_nor_its_id(
    world: _World, seen: dict[str, Any]
) -> None:
    _added(world, MEMBERS)
    for answer in _answers():
        assert (answer.channels, answer.items) == ([], [])
        assert SECRET not in answer.model_dump_json()


def test_a_namespace_admin_who_is_not_a_member_sees_names_and_states_alone(
    world: _World, seen: dict[str, Any]
) -> None:
    _added(world, MEMBERS)
    _with_entry(world, oldest_seen=OLDEST_TS)
    seen["admin"] = True
    for answer in _answers():
        [channel] = answer.channels
        assert (channel.id, channel.name, channel.status) == (SECRET, "secret-project", "ok")
        assert (channel.documents, channel.oldest_seen, channel.read_from) == (None, "", "")
        assert channel.listing_state == "fresh"
        shown = {k for k, v in channel.model_dump().items() if v not in ("", 0, None)}
        assert shown <= NAME_ONLY_FIELDS
        # The items name each channel alone, with no reading position.
        assert answer.items == [{"type": "channel", "id": SECRET}]


def test_a_channel_s_members_read_shows_only_to_a_caller_shown_the_channel_in_full(
    world: _World, seen: dict[str, Any]
) -> None:
    """Fails when a namespace admin the copies do not admit is told how the channel's
    members were read, which the name-only entry leaves out, or when a member is not told
    it."""
    _added(world, MEMBERS)
    _with_entry(world, acl_state="members_over_limit")
    seen["admin"] = True
    for answer in _answers():
        assert [c.acl_state for c in answer.channels] == [""]
    seen.update(admin=False, lists=(MEMBER,))
    _with_entry(world, acl_state="ok")
    for answer in _answers():
        assert [c.acl_state for c in answer.channels] == ["ok"]


def test_a_stale_listing_shows_the_channel_to_no_member_and_says_so_to_the_admin(
    world: _World, seen: dict[str, Any]
) -> None:
    _added(world, MEMBERS)
    seen.update(lists=(MEMBER,), stale=True)
    for answer in _answers():
        assert answer.channels == []
    seen["admin"] = True
    for answer in _answers():
        [channel] = answer.channels
        assert (channel.listing_state, channel.documents) == ("stale", None)


def test_every_reader_of_an_attested_source_sees_its_channels_with_their_count(
    world: _World, seen: dict[str, Any]
) -> None:
    """Every reader of the namespace reads an attested source's copies, so its channels
    show to each of them in full, counted over every copy in the namespace."""
    _added(world, NAMESPACE)
    for answer in _answers():
        [channel] = answer.channels
        assert (channel.id, channel.documents, channel.listing_state) == (SECRET, 4, "")
        [item] = answer.items
        assert bool(item["read_from"]) is True


def test_a_channel_an_attested_source_does_not_read_shows_to_admins_alone(
    world: _World, seen: dict[str, Any]
) -> None:
    """Fails when every reader of the namespace is shown a followed channel the attested
    source does not read: one an older source reads, maybe for its members alone, or one the
    follow limit left out before it was read, whose members were never told. An admin sees
    each by name alone."""
    follow = {"type": "follow", "include": ["secret-*"]}
    _added(world, NAMESPACE, items=[{"type": "channel", "id": SECRET}, follow])
    _with_unread_followed(world)
    for answer in _answers():
        assert [c.id for c in answer.channels] == [SECRET]
        text = answer.model_dump_json()
        assert all(hidden not in text for hidden in (OVERLAP, CAPPED, "secret-three"))
    seen["admin"] = True
    _, inspected = _answers()
    named = {c.id: c for c in inspected.channels if c.id != SECRET}
    assert {c.follow for c in named.values()} == {"overlap", "follow_capped"}
    for c in named.values():
        assert {k for k, v in c.model_dump().items() if v not in ("", 0, None)} <= NAME_ONLY_FIELDS


def test_with_sign_in_off_the_caller_reads_a_namespace_read_source_as_its_admin(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, with sign-in off, the caller is not shown by name the followed channels
    a namespace-read source does not read, or its follow item: the update that confirms
    a waiting channel and the work list that names it take that caller as the
    namespace's admin, and so do list, inspect and an update's answer."""
    follow = {"type": "follow", "include": ["secret-*"], "exclude": []}
    _added(world, NAMESPACE, items=[{"type": "channel", "id": SECRET}, follow])
    _with_unread_followed(world)
    monkeypatch.setattr(app, "_channel_admin", _CHANNEL_ADMIN)
    monkeypatch.setattr(type(app.settings), "auth_actually_required", lambda self: False)
    listed, inspected = _answers()
    unread = {c.id: c.follow for c in inspected.channels if c.id != SECRET}
    assert unread == {OVERLAP: "overlap", CAPPED: "follow_capped"}
    for answer in (listed, inspected):
        assert answer.items[-1] == follow and answer.follow.include == ["secret-*"]
    rated = _update(rate_budget={"declared_rps": 0.5})
    assert asyncio.run(app.handle_knowledge_source_update(rated)).items[-1] == follow


def test_an_update_answers_the_admin_who_sent_it_as_list_shows_an_admin(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an update's `channels`, `items` or `added` show the admin who sent it
    more of a channel than list and inspect show that admin: a reading position of a
    channel its copies do not admit the admin to."""
    monkeypatch.setattr(source_access, "admin_reads_listing", lambda auth, src: True)
    monkeypatch.setattr(source_items_view, "mark_mirrored", lambda: True)
    _added(world, MEMBERS)
    out = asyncio.run(
        app.handle_knowledge_source_update(_update(backfill_days=90, members_notified=True))
    )
    [channel] = out.channels
    assert (channel.id, channel.documents, channel.read_from) == (SECRET, None, "")
    assert out.items == [{"type": "channel", "id": SECRET}]
    seen["lists"] = (MEMBER,)
    out = asyncio.run(
        app.handle_knowledge_source_update(_update(backfill_days=60, members_notified=True))
    )
    [channel] = out.channels
    assert (channel.documents, bool(channel.read_from)) == (2, True)
    [item] = out.items
    assert (item["id"], bool(item["read_from"])) == (SECRET, True)
    # A channel this call adds holds no copy yet, so none admits the admin to it.
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    added = _update(add_items=[{"type": "channel", "id": OTHER_SECRET}], members_notified=True)
    out = asyncio.run(app.handle_knowledge_source_update(added))
    assert out.added == [{"type": "channel", "id": OTHER_SECRET}]
    assert [i for i in out.items if i["id"] == OTHER_SECRET] == out.added
    assert [(c.id, c.name) for c in out.probe.channels] == [(OTHER_SECRET, "secret-two")]
    # A channel the call removes is shown as its item was: this one by its id alone.
    removed = _update(remove_items=[{"type": "channel", "id": OTHER_SECRET}])
    out = asyncio.run(app.handle_knowledge_source_update(removed))
    assert out.removed == [{"type": "channel", "id": OTHER_SECRET}]


def test_an_update_that_leaves_the_channels_answers_them_as_list_shows_an_admin(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an update of a declared rate, a card, the secret policy or discovery,
    which answers the source's registration as it leaves it, shows the admin who sent it
    a reading position of a channel whose copies do not admit that admin."""
    monkeypatch.setattr(source_access, "admin_reads_listing", lambda auth, src: True)
    monkeypatch.setattr(source_items_view, "mark_mirrored", lambda: True)
    _added(world, MEMBERS)
    rated = _update(rate_budget={"declared_rps": 0.5})
    assert asyncio.run(app.handle_knowledge_source_update(rated)).items == [
        {"type": "channel", "id": SECRET}
    ]
    seen["lists"] = (MEMBER,)
    [item] = asyncio.run(app.handle_knowledge_source_update(rated)).items
    assert (item["id"], bool(item["read_from"])) == (SECRET, True)


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_an_update_and_a_confirmation_mark_the_channel_counts_they_withhold(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """A namespace-read source's channel counts take every copy, a hidden one's included,
    so an update answers an admin whose labels may hide a document of the namespace none
    of them. Fails when the answer of a window change or of a confirmation, the two that
    carry the channels, does not say so (`counts_withheld`), so a client reads its nulls
    as counts, or marks an answer to an admin served every row."""
    _install(monkeypatch, partial=partial)
    follow = {"type": "follow", "include": ["secret-*"], "exclude": []}
    _added(world, NAMESPACE, items=[{"type": "channel", "id": SECRET}, follow])
    _waiting(world, _stored(world), CONFIRMED)
    confirmed = asyncio.run(
        app.handle_knowledge_source_update(
            _update(confirm_channels=[CONFIRMED], members_notified=True)
        )
    )
    window = asyncio.run(
        app.handle_knowledge_source_update(_update(backfill_days=60, members_notified=True))
    )
    for out in (confirmed, window):
        secret = next(c for c in out.channels if c.id == SECRET)
        assert (out.counts_withheld, secret.documents) == ((True, None) if partial else (False, 4))


def test_a_card_update_of_a_shared_chat_source_makes_no_count_decision(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card update answers a chat source's channel items by their visibility alone
    (`source_items_view.apply_items`), with no walk figure. Fails when it makes the count
    decision, which loads the caller's label scope, holds the request's store figures back
    and notes a scope it cannot read, for an answer that withholds nothing; when it reads
    the source's count rows, which it shows no figure of; or when it leaves the channel
    item out."""
    decided: list[str] = []
    counted: list[list[str]] = []

    async def counts_whole(org: str, namespace: str, *, op: str) -> bool:
        decided.append(namespace)
        return False

    async def counted_rows(org: str, namespace: str, ids: Sequence[str]) -> dict[str, Any]:
        counted.append(list(ids))
        return {}

    monkeypatch.setattr(served_counts, "counts_whole", counts_whole)
    monkeypatch.setattr(catalog, "counted_rows", counted_rows)
    _added(world, NAMESPACE, items=[{"type": "channel", "id": SECRET}])
    work = request_work.RequestWork()

    async def answer() -> dict[str, Any]:
        with request_work.bind(work):
            return await app.card_update_registration(_stored(world))

    items = asyncio.run(answer())["items"]
    assert [i["id"] for i in items if i.get("type") == "channel"] == [SECRET]
    assert (decided, work.store_parts_withheld, counted) == ([], False, [])


@pytest.mark.parametrize("options", [MEMBERS, NAMESPACE], ids=["members", "namespace"])
def test_a_confirmation_answers_the_admin_who_sent_it_as_list_shows_an_admin(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    """Fails when a confirmation's `channels` or `items` show the admin who sent it more
    of a channel than list and inspect show that admin: on a mirrored source whose copies
    do not admit the admin, each channel by name and each channel item by its id, with no
    reading position. A namespace-read source reads the confirmed channel for every
    reader, so it shows in full, and the one still waiting by name."""
    monkeypatch.setattr(source_access, "admin_reads_listing", lambda auth, src: True)
    monkeypatch.setattr(source_items_view, "mark_mirrored", lambda: True)
    follow = {"type": "follow", "include": ["secret-*"], "exclude": []}
    _added(world, options, items=[{"type": "channel", "id": SECRET}, follow])
    for cid in (CONFIRMED, WAITING):
        _waiting(world, _stored(world), cid)
    body = _update(confirm_channels=[CONFIRMED], members_notified=True)
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.confirmed == [CONFIRMED]
    channels = {c.id: c for c in out.channels}
    assert set(channels) == {SECRET, CONFIRMED, WAITING}
    assert (channels[CONFIRMED].follow, channels[WAITING].follow) == ("reading", "pending_notice")
    full = set() if options is MEMBERS else {SECRET, CONFIRMED}
    for cid, c in channels.items():
        assert bool(c.read_from) is (cid in full)
        if cid not in full:
            shown = {k for k, v in c.model_dump().items() if v not in ("", 0, None)}
            assert shown <= NAME_ONLY_FIELDS
    [item, followed] = out.items
    assert (item["id"], bool(item.get("read_from")), followed) == (SECRET, bool(full), follow)
    if not full:
        assert item == {"type": "channel", "id": SECRET}


def test_an_update_narrowed_to_an_audience_answers_the_channels_and_items_a_reader_is_shown(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update narrowed to an audience answers the `channels` and `items` a list shows
    a reader who is no admin: a confirmation names the channel it confirmed and leaves
    out the one still waiting and the follow item, and a declared rate, which answers the
    registration as it leaves it, leaves the follow item out, where the admin who sends
    one for itself is answered it."""

    async def read_by(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    # The gate asks whether the audience reads the namespace.
    monkeypatch.setattr(reach, "_namespaces", read_by)
    follow = {"type": "follow", "include": ["secret-*"], "exclude": []}
    _added(world, NAMESPACE, items=[{"type": "channel", "id": SECRET}, follow])
    for cid in (CONFIRMED, WAITING):
        _waiting(world, _stored(world), cid)
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    async def narrowed(body: Any) -> tuple[Any, Any]:
        """The update's answer and the source's entry on a list, for one audience."""
        with reach.bound(audience):
            out = await app.handle_knowledge_source_update(body)
            listed = await app.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=NS)
            )
        return out, next(s for s in listed.sources if s.name == "eng-slack")

    confirmation = _update(confirm_channels=[CONFIRMED], members_notified=True)
    out, listed = asyncio.run(narrowed(confirmation))
    assert out.confirmed == [CONFIRMED]
    assert [c.id for c in out.channels] == [SECRET, CONFIRMED]
    assert (out.channels, out.items) == (listed.channels, listed.items)
    assert [i["type"] for i in out.items] == ["channel"]

    rated = _update(rate_budget={"declared_rps": 0.5})
    assert asyncio.run(app.handle_knowledge_source_update(rated)).items[-1] == follow
    out, listed = asyncio.run(narrowed(rated))
    assert out.items == listed.items == _answers()[0].items
    assert [i["type"] for i in out.items] == ["channel"]


def test_a_confirmation_on_a_mirrored_source_narrowed_to_an_audience_marks_its_request(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmation on a mirrored source of private channels marks its request when it
    is narrowed to an audience, as one for the caller alone does: its audit row names the
    source and no channel, and its answer shows no channel and no item and names no
    channel in `confirmed`, while the confirmation is stored."""

    async def read_by(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    # The gate asks whether the audience reads the namespace.
    monkeypatch.setattr(reach, "_namespaces", read_by)
    monkeypatch.setattr(source_access, "admin_reads_listing", lambda auth, src: True)
    follow = {"type": "follow", "include": ["secret-*"], "exclude": []}
    _added(world, MEMBERS, items=[{"type": "channel", "id": SECRET}, follow])
    for cid in (CONFIRMED, WAITING):
        _waiting(world, _stored(world), cid)
    body = _update(confirm_channels=[CONFIRMED], members_notified=True)
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    async def narrowed() -> tuple[Any, bool, dict[str, Any]]:
        """The answer, whether the request is marked, and the audit row's subject."""
        with request_work.bind(request_work.RequestWork()), reach.bound(audience):
            out = await app.handle_knowledge_source_update(body)
            subject = app.source_update_audit_subject(body, out.model_dump())
            return out, request_work.mirror_marked(), subject

    out, marked, subject = asyncio.run(narrowed())
    assert (out.confirmed, out.proposed_channels) == ([], []) and marked is True
    assert (out.channels, out.items) == ([], [])
    assert subject == {"org": ORG, "namespace": NS, "name": "eng-slack"}
    detail = json.loads(world.store.states[_stored(world).source_id]["detail"])
    assert list(detail["follow_confirmed"]) == [CONFIRMED]


def test_an_update_narrowed_to_an_audience_names_and_counts_the_channels_its_view_shows(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update of a mirrored source of private channels narrowed to an audience names in
    its probe, and counts for its mining hint, the channels its view shows: a channel it
    adds, whose copies admit no reader yet, is stored and is in neither `added` nor the
    probe, and turning mining on answers no hint while the channels that wait for their
    notice are none of them."""

    async def read_by(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    # The gate asks whether the audience reads the namespace.
    monkeypatch.setattr(reach, "_namespaces", read_by)
    _added(world, MEMBERS, mine_decisions=False)
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    async def narrowed(body: Any) -> Any:
        with reach.bound(audience):
            return await app.handle_knowledge_source_update(body)

    added = _update(add_items=[{"type": "channel", "id": OTHER_SECRET}], members_notified=True)
    out = asyncio.run(narrowed(added))
    assert [i["id"] for i in _stored(world).items] == [SECRET, OTHER_SECRET]
    assert (out.added, out.probe.channels, out.probe.checked) == ([], [], 0)

    # One probed channel its view shows and one it does not: the probe names and counts the first.
    seen["lists"] = (MEMBER,)
    again = _update(read_again=[SECRET, OTHER_SECRET], members_notified=True)
    out = asyncio.run(narrowed(again))
    assert ([c.id for c in out.probe.channels], out.probe.checked) == ([SECRET], 1)
    seen["lists"] = ()

    out = asyncio.run(narrowed(_update(mine_decisions=True)))
    entries = json.loads(world.store.states[_stored(world).source_id]["detail"])["slack_channels"]
    assert {entries[cid]["mining_notice"] for cid in (SECRET, OTHER_SECRET)} == {"pending"}
    assert (out.channels, out.hint) == ([], "")


def test_an_update_narrowed_to_an_audience_keeps_the_channels_its_view_shows_in_full(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an update narrowed to an audience, of a source whose copies every
    reader of the namespace reads, leaves out of `added` or of its probe the channel it
    adds, which its view shows in full, does not count it, or answers no mining hint
    while the channels that view shows wait for their notice."""

    async def read_by(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    # The gate asks whether the audience reads the namespace.
    monkeypatch.setattr(reach, "_namespaces", read_by)
    _added(world, NAMESPACE, mine_decisions=False)
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    async def narrowed(body: Any) -> Any:
        with reach.bound(audience):
            return await app.handle_knowledge_source_update(body)

    added = _update(add_items=[{"type": "channel", "id": OTHER_SECRET}], members_notified=True)
    out = asyncio.run(narrowed(added))
    assert [item["id"] for item in out.added] == [OTHER_SECRET]
    assert [(c.id, c.name) for c in out.probe.channels] == [(OTHER_SECRET, "secret-two")]
    assert out.probe.checked == 1

    out = asyncio.run(narrowed(_update(mine_decisions=True)))
    waiting = dict.fromkeys((SECRET, OTHER_SECRET), "mining_pending_notice")
    assert {c.id: c.status for c in out.channels} == waiting
    assert out.hint == slack_sources.MINING_NOTICE_HINT


@pytest.mark.parametrize("options", [MEMBERS, NAMESPACE], ids=["members", "namespace"])
def test_a_refusal_of_an_update_narrowed_to_an_audience_names_each_channel_by_the_id_its_call_sent(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    """Fails when a refusal of an update narrowed to an audience names a channel by more
    than the id its call sent, or a channel its call did not send: a confirmation and an
    update without the attestation, an added channel the probe finds unreadable, which
    keeps its `reason`, and a confirmation of a channel that no longer waits. The caller
    alone is answered each channel with its name and state, and no refusal writes."""

    async def read_by(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    # The gate asks whether the audience reads the namespace.
    monkeypatch.setattr(reach, "_namespaces", read_by)
    monkeypatch.setattr(source_access, "admin_reads_listing", lambda auth, src: True)
    monkeypatch.setattr(source_items_view, "mark_mirrored", lambda: True)
    follow = {"type": "follow", "include": ["secret-*"], "exclude": []}
    _added(world, options, items=[{"type": "channel", "id": SECRET}, follow])
    for cid in (CONFIRMED, WAITING):
        _waiting(world, _stored(world), cid)
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    world.slack.channel(ARCHIVED, "secret-old", private=True, archived=True)
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    async def narrowed(body: Any) -> Any:
        with reach.bound(audience):
            return await app.handle_knowledge_source_update(body)

    def refused(**kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """The refusal of one update, for the caller alone and narrowed to the audience,
        with the source and its state as they were."""
        before = (_stored(world), dict(world.store.states))
        alone = _refusal(app.handle_knowledge_source_update(_update(**kw)))
        bound = _refusal(narrowed(_update(**kw)))
        assert (_stored(world), world.store.states) == before
        return alone, bound

    # A confirmation without the attestation.
    alone, bound = refused(confirm_channels=[CONFIRMED])
    waiting = {"id": CONFIRMED, "name": "secret-project", "status": "pending_notice"}
    assert (alone["reason"], alone["channels"]) == ("members_not_notified", [waiting])
    assert bound == alone | {"channels": [{"id": CONFIRMED}]}
    assert "secret-project" not in json.dumps(bound)

    # A wider window without the attestation: alone, with a channel to add, and a channel
    # to read again in the window as it is.
    alone, bound = refused(backfill_days=3650)
    read = {"id": SECRET, "name": "secret-project", "status": "ok"}
    assert (alone["reason"], alone["channels"]) == ("members_not_notified", [read])
    assert bound == alone | {"channels": []}
    other = {"type": "channel", "id": OTHER_SECRET}
    alone, bound = refused(backfill_days=3650, add_items=[other])
    assert alone["channels"] == [read, {"id": OTHER_SECRET, "name": "secret-two", "status": "ok"}]
    assert bound == alone | {"channels": [{"id": OTHER_SECRET}]}
    alone, bound = refused(read_again=[SECRET])
    assert alone["channels"] == [read]
    assert bound == alone | {"channels": [{"id": SECRET}]}

    # An added channel the probe finds unreadable.
    alone, bound = refused(add_items=[{"type": "channel", "id": ARCHIVED}])
    assert (alone["code"], alone["reason"]) == ("SOURCE_UNREACHABLE", "archived")
    assert alone["channels"] == [{"id": ARCHIVED, "name": "secret-old", "reason": "archived"}]
    assert alone["bot_name"] == "loom" and "#secret-old: archived" in alone["message"]
    words = "archived, an archived channel has nothing new to read"
    assert bound == alone | {
        "channels": [{"id": ARCHIVED, "reason": "archived"}],
        "message": f"the source could not be listed: {ARCHIVED}: {words}",
    }
    assert "secret-old" not in json.dumps(bound)

    # Last, since it writes: a channel confirmed once no longer waits.
    confirmation = {"confirm_channels": [CONFIRMED], "members_notified": True}
    asyncio.run(app.handle_knowledge_source_update(_update(**confirmation)))
    alone, bound = refused(**confirmation)
    stale = {"id": CONFIRMED, "name": "secret-project", "follow": "pending_notice"}
    assert (alone["reason"], alone["channels"]) == ("not_pending", [stale])
    assert bound == alone | {"channels": [{"id": CONFIRMED}]}


async def test_an_unreadable_channel_of_an_update_narrowed_to_an_audience_is_named_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `require_channels_readable`, for an update narrowed to an audience,
    names an unreadable channel by more than its id and status, in `channels` or in the
    message, or when an add, whose probe reads with the credential its own call sends,
    does not name each channel as that probe read it."""
    found = source_probes.Probe(
        documents=0,
        names={ARCHIVED: "secret-old"},
        statuses={ARCHIVED: "archived"},
        bot_name="loom",
    )
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))
    monkeypatch.setattr(source_probes, "probe", AsyncMock(return_value=found))

    with pytest.raises(LoomServerError) as added, reach.bound(audience):
        await slack_sources.probe_for_add([{"type": "channel", "id": ARCHIVED}], 30, TOKEN)
    add = added.value.to_detail()
    assert add["channels"] == [{"id": ARCHIVED, "name": "secret-old", "reason": "archived"}]
    assert "#secret-old: archived" in add["message"]
    with pytest.raises(LoomServerError) as updated, reach.bound(audience):
        slack_sources.require_channels_readable(found, [ARCHIVED], for_update=True)
    update = updated.value.to_detail()
    assert update["channels"] == [{"id": ARCHIVED, "reason": "archived"}]
    assert f"listed: {ARCHIVED}: archived" in update["message"]
    assert "secret-old" not in json.dumps(update)
    assert (update["reason"], update["bot_name"]) == (add["reason"], add["bot_name"])


def test_a_mirror_state_that_cannot_be_read_fails_no_answer_and_is_named(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirror state read that fails takes list or inspect down with it: the
    source is answered without its channels' state, so the admin sees each channel by
    the id its item names and nothing more, nobody else sees any, and the answer names
    the read."""
    _added(world, MEMBERS)

    async def unread(src: Any) -> dict[str, str]:
        raise RuntimeError("the mirror did not answer")

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(slack_sources, "state_of", unread)
    monkeypatch.setattr(degradations, "partial", lambda op, effect, *_: noted.append((op, effect)))
    for answer in _answers():
        assert (answer.channels, answer.items) == ([], [])
    seen["admin"] = True
    for answer in _answers():
        assert [(c.id, c.name, c.documents) for c in answer.channels] == [(SECRET, "", None)]
        assert answer.items == [{"type": "channel", "id": SECRET}]
    for op in ("knowledge.source.list", "knowledge.source.inspect"):
        assert (op, "container_state_unread") in noted


def _follows(name: str = "eng-slack") -> tuple[Any, Any]:
    """The follow block of `name` as knowledge.source.list and inspect answer it."""
    listed, inspected = _answers(name)
    return listed.follow, inspected.follow


def _items(name: str = "eng-slack") -> tuple[list[Any], list[Any]]:
    listed, inspected = _answers(name)
    return listed.items, inspected.items


def test_only_an_admin_sees_the_names_of_the_channels_a_private_follow_skips_or_leaves(
    world: _World, seen: dict[str, Any]
) -> None:
    """Fails when a viewer who is not an admin is told the names of a private source's
    channels past the follow limit, or of those an older source reads, or its follow
    patterns, in its follow block or its items: they name private channels, as its
    channel entries do. A member of one of its channels is no admin either."""
    follow = {"type": "follow", "include": ["secret-*"]}
    _added(world, MEMBERS, items=[{"type": "channel", "id": SECRET}, follow])
    src = _stored(world)
    detail = {
        "follow_skipped": ["secret-two"],
        "follow_skipped_count": 1,
        "slack_channels": {"G0123THRE": {"name": "secret-three", "follow": "overlap"}},
    }
    world.store.states[src.source_id] = {"state_value": "", "detail": json.dumps(detail)}
    seen["lists"] = (MEMBER,)
    for shown in _follows():
        assert (shown.skipped, shown.overlap, shown.skipped_count) == ([], [], 1)
        assert shown.include == []
    for items in _items():
        assert [i["type"] for i in items] == ["channel"]
    seen.update(lists=(), admin=True)
    listed, inspected = _follows()
    assert (listed.skipped, listed.overlap) == ([], ["secret-three"])
    assert (inspected.skipped, inspected.overlap) == (["secret-two"], ["secret-three"])
    assert listed.include == inspected.include == ["secret-*"]
    for items in _items():
        assert items == [{"type": "channel", "id": SECRET}, {**follow, "exclude": []}]


def test_the_audit_row_of_a_follow_item_change_names_the_item_by_its_type(
    world: _World, seen: dict[str, Any]
) -> None:
    """The audit row of an update that sets or removes the follow item of a source of
    private channels read by the whole namespace names that item by its type, built from
    the handler's answer and from the transport's dump of it alike. The admin who sent the
    update is answered the item with its patterns."""
    _added(world, NAMESPACE)
    body = _update(add_items=[PLANS])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.added == [PLANS]
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert (subject["added"], subject["removed"]) == ([{"type": "follow"}], [])
    assert "plans-" not in json.dumps(subject)
    assert app.source_update_audit_subject(body, arg_check.served(out)[1]) == subject
    body = _update(remove_items=[{"type": "follow"}])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.removed == [PLANS]
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert (subject["added"], subject["removed"]) == ([], [{"type": "follow"}])
    assert "plans-" not in json.dumps(subject)
    assert app.source_update_audit_subject(body, arg_check.served(out)[1]) == subject


@pytest.mark.parametrize("options", [NAMESPACE, MEMBERS], ids=["namespace", "members"])
def test_the_audit_row_of_an_add_names_the_follow_item_of_a_source_of_private_channels_by_its_type(
    world: _World, seen: dict[str, Any], options: dict[str, Any]
) -> None:
    """The audit row of the add of a source of private channels, of either access, names
    its follow item by its type and holds as many items as the answer, which names the
    item with its patterns to the admin who sent the add."""
    body = _private_add(options, items=[{"type": "channel", "id": SECRET}, PLANS])
    out = asyncio.run(app.handle_knowledge_source_add(body))
    assert out.items[-1] == PLANS
    subject = app.source_add_audit_subject(body, out.model_dump())
    assert subject["items"][-1] == {"type": "follow"}
    assert len(subject["items"]) == len(out.items)
    assert "plans-" not in json.dumps(subject)
    assert app.source_add_audit_subject(body, arg_check.served(out)[1]) == subject


@pytest.mark.parametrize("options", [NAMESPACE, MEMBERS], ids=["namespace", "members"])
def test_the_audit_row_of_a_dry_run_of_an_add_names_the_follow_item_by_its_type(
    world: _World, seen: dict[str, Any], options: dict[str, Any]
) -> None:
    """A dry run of the add of a source of private channels, of either access, has an
    audit row too, which names the follow item by its type."""
    items = [{"type": "channel", "id": SECRET}, PLANS]
    body = _private_add(options, items=items, dry_run=True)
    out = asyncio.run(app.handle_knowledge_source_add(body))
    assert out.items[-1] == PLANS
    subject = app.source_add_audit_subject(body, out.model_dump())
    assert subject["dry_run"] is True
    assert subject["items"][-1] == {"type": "follow"}
    assert "plans-" not in json.dumps(subject)


@pytest.mark.parametrize(
    ("options", "dry_run"),
    [(MEMBERS, False), (MEMBERS, True), (NAMESPACE, False)],
    ids=["members", "members_dry_run", "namespace"],
)
def test_the_audit_row_of_an_add_names_each_channel_item_of_a_source_with_member_access_by_its_type(
    world: _World, seen: dict[str, Any], options: dict[str, Any], dry_run: bool
) -> None:
    """The audit row of the add of a source with member access, a dry run's included,
    names each channel item by its type, built from the handler's answer and from the
    transport's dump of it alike, and holds as many items as the answer. The row of a
    source of private channels the whole namespace reads names its channel item as the
    answer does."""
    items = [{"type": "channel", "id": SECRET}, PLANS]
    body = _private_add(options, items=items, dry_run=dry_run)
    out = asyncio.run(app.handle_knowledge_source_add(body))
    assert out.items[0]["id"] == SECRET
    subject = app.source_add_audit_subject(body, out.model_dump())
    if options is MEMBERS:
        assert subject["items"] == [{"type": "channel"}, {"type": "follow"}]
        assert SECRET not in json.dumps(subject)
        assert subject["access"] == "mirrored"
    else:
        assert subject["items"] == [out.items[0], {"type": "follow"}]
    assert len(subject["items"]) == len(out.items)
    assert subject["dry_run"] is dry_run
    assert app.source_add_audit_subject(body, arg_check.served(out)[1]) == subject


def test_the_audit_row_of_an_update_names_a_channel_item_of_a_source_with_member_access_by_its_type(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row of an update that removes a channel item of a source with member
    access names that item by its type, on a request the update does not mark: the row of
    a marked request names no item."""
    world.slack.channel(OTHER_SECRET, "secret-two", private=True)
    both = [{"type": "channel", "id": SECRET}, {"type": "channel", "id": OTHER_SECRET}]
    _added(world, MEMBERS, items=both)
    seen["lists"] = (MEMBER,)
    monkeypatch.setattr(source_access, "admin_reads_listing", lambda auth, src: False)
    body = _update(remove_items=[{"type": "channel", "id": SECRET}])

    async def updated() -> tuple[Any, bool, dict[str, Any]]:
        """The answer, whether the request is marked, and the audit row's subject."""
        with request_work.bind(request_work.RequestWork()):
            out = await app.handle_knowledge_source_update(body)
            subject = app.source_update_audit_subject(body, out.model_dump())
            return out, request_work.mirror_marked(), subject

    out, marked, subject = asyncio.run(updated())
    assert marked is False
    assert out.removed[0]["id"] == SECRET
    assert (subject["added"], subject["removed"]) == ([], [{"type": "channel"}])
    assert SECRET not in json.dumps(subject)


def test_the_list_says_whether_private_channels_may_be_added(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    flagged = {"admin": True}

    async def is_admin(org: str, namespace: str) -> bool:
        return flagged["admin"]

    from server.knowledge.app import source_controls

    monkeypatch.setattr(source_controls, "is_admin", is_admin)

    def flag() -> tuple[bool, bool]:
        out = asyncio.run(
            app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
        )
        return out.slack_private_channels, out.slack_private_channel_members

    assert flag() == (True, True)
    flagged["admin"] = False
    assert flag() == (False, False)
    flagged["admin"] = True
    # Member access is offered where an add of it passes: mirrored sources on.
    monkeypatch.setattr(app.settings, "knowledge_mirrored_sources_enabled", False)
    assert flag() == (True, False)
    monkeypatch.setattr(app.settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(type(app.settings), "auth_actually_required", lambda self: False)
    assert flag() == (True, False)
    monkeypatch.setattr(app.settings, "knowledge_slack_private_channels_enabled", False)
    assert flag() == (False, False)


def test_the_transport_refreshes_mirror_readiness_that_the_list_and_an_add_follow(
    world: _World, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a transport stops refreshing mirror readiness before a handler runs, or a
    reader of the switch serves while readiness is not green: with the switch on and the
    fleet mark red, the list offers no member access and a members add is refused naming
    why; once the mark holds and the kept answer expires, the next call over the transport
    refreshes it, and the list's synchronous check serves again."""
    import types

    from server.auth.jwt import mint_token
    from server.core import grant_cache
    from server.knowledge.app import mirror_readiness, source_controls
    from server.operations.base import Role, grant_rank
    from server.transport import mcp_call
    from tests.unit.test_mcp_loom_op import _call, _client
    from tests.unit.test_slack_private_options import _private_add

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={NS: grant_rank("admin")})

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role:
        return Role.ADMIN

    async def defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": ORG, "namespace": NS, "agent": "a"}

    async def is_admin(org: str, namespace: str) -> bool:
        return True

    fleet = {"mark": False}

    def check(name: str) -> mirror_readiness.Check:
        async def _check() -> bool:
            return fleet["mark"] if name == "fleet_mark" else True

        return _check

    now = {"t": 1000.0}
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(mcp_call, "_caller_defaults", defaults)
    monkeypatch.setattr(source_controls, "is_admin", is_admin)
    monkeypatch.setattr(
        mirror_readiness,
        "_registered",
        {n: mirror_readiness.Prerequisite(n, n, check(n)) for n in mirror_readiness.REQUIRED},
    )
    monkeypatch.setattr(mirror_readiness, "time", types.SimpleNamespace(monotonic=lambda: now["t"]))
    monkeypatch.setattr(mirror_readiness, "_kept", (0.0, False))
    monkeypatch.setattr(mirror_readiness, "_evaluating", None)
    token = mint_token(
        subject="human:admin@example.com",
        org=ORG,
        namespaces=[NS],
        roles=[],
        ns_roles={NS: "admin"},
        ttl_seconds=300,
    )
    client = _client(monkeypatch, authed=True)

    def members_offered() -> bool:
        r = client.post(
            "/mcp",
            json=_call("knowledge.source.list", {}),
            headers={"Authorization": f"Bearer {token}"},
        )
        body = r.json()["result"]
        assert not body.get("isError"), body
        return bool(body["structuredContent"].get("slack_private_channel_members", False))

    assert members_offered() is False
    refused = _refusal(app.handle_knowledge_source_add(_private_add(MEMBERS)))
    assert refused["reason"] == "mirrored_sources_off"
    assert mirror_readiness.why_off() in refused["message"]
    fleet["mark"] = True
    assert members_offered() is False  # the kept answer stands until it expires
    now["t"] += mirror_readiness.MIRROR_READINESS_TTL_S
    assert members_offered() is True
    _added(world, MEMBERS)


def test_loom_op_answers_each_viewer_what_list_and_inspect_answer_it(
    world: _World, seen: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the MCP transport adds to or takes from the channels a handler shows a
    caller: an agent on a viewer's token reads through `loom_op` what that viewer reads
    through the op itself, none of a channel it may not see and no count of one, and on
    an admin's token the same entry by name alone."""
    from server.auth.jwt import mint_token
    from server.core import grant_cache
    from server.operations.base import Role, grant_rank
    from server.transport import mcp_call
    from tests.unit.test_mcp_loom_op import _call, _client

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={NS: grant_rank("viewer")})

    async def grant_role_for(org: str, namespace: str, subject: str) -> Role:
        return Role.VIEWER  # the restricted namespace's direct grant

    async def defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": ORG, "namespace": NS, "agent": "a"}

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(mcp_call, "_caller_defaults", defaults)
    # With sign-in on, inspect marks its call on a source that takes an enrolment, whoever
    # asks, and a marked call's event is written before the answer.
    monkeypatch.setattr(events, "write_marked_request_event", AsyncMock())
    _added(world, MEMBERS)
    token = mint_token(
        subject="human:viewer@example.com",
        org=ORG,
        namespaces=[NS],
        roles=[],
        ns_roles={NS: "viewer"},
        ttl_seconds=300,
    )
    client = _client(monkeypatch, authed=True)

    def over_mcp(op: str, arguments: dict[str, Any]) -> dict[str, Any]:
        r = client.post(
            "/mcp", json=_call(op, arguments), headers={"Authorization": f"Bearer {token}"}
        )
        body = r.json()["result"]
        assert not body.get("isError"), body
        return dict(body["structuredContent"])

    for admin in (False, True):
        seen["admin"] = admin
        listed, inspected = _answers()
        [entry] = [s for s in over_mcp("knowledge.source.list", {})["sources"]]
        read = over_mcp("knowledge.source.inspect", {"name": "eng-slack"})
        for answer, direct in ((entry, listed), (read, inspected)):
            # The MCP answer leaves out a field at its default: an empty list, a null.
            channels = answer.get("channels", [])
            assert (
                [c["id"] for c in channels]
                == [c.id for c in direct.channels]
                == ([SECRET] if admin else [])
            )
            for c in channels:
                assert {k for k, v in c.items() if v not in ("", 0, None)} <= NAME_ONLY_FIELDS
            assert answer.get("items", []) == direct.items
            if not admin:
                assert SECRET not in json.dumps(answer)
