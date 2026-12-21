"""The sync turn of a `slack` source of private channels: nothing read of a channel
before its notice is confirmed, each channel's access list from its human members'
confirmed emails, an unread or oversized member list that admits nobody and writes no
listing row, the lists rewritten when a member leaves, a channel that turns public or
shared removed, and the copies and the state of a member-access source in the mirror,
over the fake Slack and the recording document fakes of the Slack sync tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.knowledge.app import (
    private_sync,
    source_sync,
    source_sync_mirror,
    source_sync_slack,
)
from server.knowledge.domain import access_list
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.unit.slack_fake import TEAM, refused
from tests.unit.test_knowledge_source_slack import TITLE, _stored, _turn, _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import DAY, _Docs, _thread
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_slack_private_options import MEMBERS, MIRROR, NAMESPACE, SECRET, _added
from tests.unit.test_slack_private_options import private as private

ANN, BOT, GONE, UNCONFIRMED, APP = "U0000ANN1", "U0000BOT1", "U0000GON1", "U0000UNC1", "U0000APP1"
CAT = "U0000CAT1"


class _Mirror:
    """What a member-access turn does in the mirror: the lists it rewrites and the
    listing rows it records."""

    def __init__(self) -> None:
        self.lists: list[dict[str, access_list.AccessList]] = []
        self.listings: list[tuple[str, str]] = []
        self.unwritten: set[str] = set()
        self.owed = False


@pytest.fixture
def mirror(
    world: _World, docs: _Docs, private: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> _Mirror:
    m = _Mirror()
    monkeypatch.setattr(source_sync, "store", world.store)

    @contextlib.asynccontextmanager
    async def _costs(org: str, namespace: str, worker: str) -> AsyncIterator[None]:
        assert namespace == MIRROR
        yield

    async def _write_lists(src: KnowledgeSource, lists: dict[str, Any]) -> set[str]:
        assert src.mirror == MIRROR
        m.lists.append(dict(lists))
        return set(m.unwritten)

    async def _owed(org: str, namespace: str, suffix: str) -> bool:
        return m.owed

    async def _record(org: str, namespace: str, source_id: str, name: str, started: Any) -> None:
        m.listings.append((namespace, source_id))

    monkeypatch.setattr(private_sync, "mirror_costs", _costs)
    monkeypatch.setattr(source_sync_mirror, "write_lists", _write_lists)
    monkeypatch.setattr(source_sync_slack.documents, "publications_owed", _owed)
    monkeypatch.setattr(source_sync_slack.mirror_store, "record_listing", _record)
    people = {
        ANN: {"id": ANN, "is_email_confirmed": True, "profile": {"email": "ann@example.com"}},
        CAT: {"id": CAT, "is_email_confirmed": True, "profile": {"email": "cat@example.com"}},
        BOT: {
            "id": BOT,
            "is_bot": True,
            "is_email_confirmed": True,
            "profile": {"email": "b@x.io"},
        },
        GONE: {
            "id": GONE,
            "deleted": True,
            "is_email_confirmed": True,
            "profile": {"email": "g@x.io"},
        },
        UNCONFIRMED: {"id": UNCONFIRMED, "profile": {"email": "u@example.com"}},
        APP: {
            "id": APP,
            "is_app_user": True,
            "is_email_confirmed": True,
            "profile": {"email": "p@x.io"},
        },
    }
    world.slack.users.update(people)
    world.slack.members[SECRET] = [ANN, CAT, BOT, GONE, UNCONFIRMED, APP]
    source_sync_slack._IDENTITIES.clear()
    return m


def _requests(world: _World, method: str) -> list[str]:
    return [
        str(r.url.params.get("channel"))
        for r in world.slack.requests
        if r.url.path.endswith(method)
    ]


def _own(world: _World, src: KnowledgeSource) -> dict[str, Any]:
    return json.loads(world.store.states[src.source_id]["detail"])


def test_a_channel_list_holds_its_human_members_confirmed_emails(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, MEMBERS)
    src = _stored(world)
    ts = _thread(world, SECRET, DAY, [DAY + timedelta(minutes=5)])
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and result.mirror == MIRROR
    want = access_list.AccessList(emails=("ann@example.com", "cat@example.com"))
    # The copy is written under the source's suffix, with the channel's list.
    uri = slack_domain.thread_address(TEAM, SECRET, ts)
    assert docs.written()[0] == domain.mirror_uri(uri, src.source_id)
    assert slack_domain.parse_address(docs.written()[0]) == slack_domain.parse_address(uri)
    assert docs.items[0][2]["permissions"] == want
    entry = _own(world, src)["slack_channels"][SECRET]
    assert (entry["acl_state"], entry["members_count"]) == ("ok", "6")
    assert entry["acl_sha256"] == sha256_text(access_list.to_json(want))
    # A complete turn that wrote every list records the listing row in the mirror.
    assert mirror.listings == [(MIRROR, src.source_id)]
    # The state is under the mirror; the namespace row names no channel.
    assert SECRET not in world.store.states["eng-slack"]["detail"]
    # Members are read before the history.
    methods = world.slack.methods()
    assert methods.index("conversations.members") < methods.index("conversations.history")


def test_a_failed_members_read_leaves_every_list_unread_and_writes_no_listing(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, MEMBERS)
    src = _stored(world)
    ts = slack_domain.ts_of(DAY)
    docs.put(
        domain.mirror_uri(slack_domain.thread_address(TEAM, SECRET, ts), src.source_id),
        f"{SECRET}/{ts}",
    )
    world.slack.queue("conversations.members", refused("internal_error"))
    result = _turn(world, src, monkeypatch)
    assert result.status == "failed"
    stored = next(iter(docs.rows))
    assert mirror.lists[-1] == {stored: access_list.UNREAD}
    assert _own(world, src)["slack_channels"][SECRET]["acl_state"] == "unread"
    assert mirror.listings == []
    assert _requests(world, "conversations.history") == []


def test_a_channel_past_the_list_limit_reads_no_history(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_acl_max_entries", 3)
    _added(world, MEMBERS)
    src = _stored(world)
    _thread(world, SECRET, DAY, [])
    result = _turn(world, src, monkeypatch)
    assert result.status == "failed"
    assert _own(world, src)["slack_channels"][SECRET]["acl_state"] == "members_over_limit"
    assert _requests(world, "conversations.history") == []
    assert _requests(world, "users.info") == []
    assert mirror.listings == []


def test_a_member_who_leaves_drops_from_every_copy_at_the_next_turn(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, MEMBERS)
    src = _stored(world)
    _thread(world, SECRET, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    written = docs.written()[0]
    # An unchanged list writes nothing again.
    _turn(world, src, monkeypatch)
    assert all(written not in lists for lists in mirror.lists)
    world.slack.members[SECRET] = [ANN]
    _turn(world, src, monkeypatch)
    assert mirror.lists[-1] == {written: access_list.AccessList(emails=("ann@example.com",))}
    assert len(mirror.listings) == 3
    # A list left unwritten keeps its digest, so the next turn writes it, and no listing.
    world.slack.members[SECRET] = [CAT]
    mirror.unwritten = {"busy"}
    _turn(world, src, monkeypatch)
    assert len(mirror.listings) == 3
    mirror.unwritten = set()
    _turn(world, src, monkeypatch)
    assert mirror.lists[-1] == {written: access_list.AccessList(emails=("cat@example.com",))}
    assert len(mirror.listings) == 4


def test_an_owed_publication_writes_no_listing(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, MEMBERS)
    mirror.owed = True
    _turn(world, _stored(world), monkeypatch)
    assert mirror.listings == []


@pytest.mark.parametrize(
    ("change", "status"),
    [({"private": False}, "channel_public"), ({"external": True}, "channel_external")],
)
def test_a_channel_that_turns_public_or_shared_is_stopped_and_its_copies_removed(
    world: _World,
    docs: _Docs,
    mirror: _Mirror,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, bool],
    status: str,
) -> None:
    _added(world, MEMBERS)
    src = _stored(world)
    _thread(world, SECRET, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    written = docs.written()[0]
    world.slack.channel(SECRET, "secret-project", **{"private": True, **change})
    _turn(world, src, monkeypatch)
    assert _own(world, src)["slack_channels"][SECRET]["status"] == status
    assert docs.removals == [("channel_change", [written])]


def test_a_waiting_private_channel_gets_no_history_or_members_call(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _added(world, MEMBERS, items=[{"type": "follow", "include": ["secret-*"]}])
    src = _stored(world)
    _thread(world, SECRET, DAY, [])
    _turn(world, src, monkeypatch)
    entry = _own(world, src)["slack_channels"][SECRET]
    assert entry["follow"] == "pending_notice"
    assert _requests(world, "conversations.history") == []
    assert _requests(world, "conversations.members") == []
    assert "People who are not members of this channel cannot find them." in out.notice
    # The namespace row keeps when the oldest channel began to wait, and nothing else.
    row = json.loads(world.store.states["eng-slack"]["detail"])
    assert set(row["follow_pending_oldest"]) == {"since"}
    assert SECRET not in json.dumps(row) and "secret-project" not in json.dumps(row)


def test_with_no_channel_waiting_the_namespace_row_holds_no_waiting_time(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, MEMBERS)
    _turn(world, _stored(world), monkeypatch)
    assert "follow_pending_oldest" not in json.loads(world.store.states["eng-slack"]["detail"])


def test_a_namespace_access_source_writes_in_the_namespace_with_no_list(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _added(world, NAMESPACE)
    src = _stored(world)
    assert not domain.slack_mirrored(src)
    assert f"access to {TITLE}" in out.notice
    _thread(world, SECRET, DAY, [])
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and not result.mirror
    assert "#" not in docs.written()[0]
    assert "permissions" not in docs.items[0][2]
    assert _requests(world, "conversations.members") == []
    assert mirror.listings == []


def test_the_switch_off_stops_every_private_source_s_turns(
    world: _World, docs: _Docs, mirror: _Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world, MEMBERS)
    src = _stored(world)

    async def _active(pairs: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(world.store, "inactive_namespaces", _active, raising=False)
    assert asyncio.run(source_sync._usable([src])) == [src]
    monkeypatch.setattr(settings, "knowledge_slack_private_channels_enabled", False)
    assert asyncio.run(source_sync._usable([src])) == []


def test_a_member_access_turn_routes_to_the_slack_turn() -> None:
    src = KnowledgeSource(
        org="acme",
        namespace="ns",
        name="s",
        kind="slack",
        source_id="0b0e6a9e-3c1d-4b8e-9f00-5a1b2c3d4e5f",
        access=domain.MIRRORED_ACCESS,
        kind_options=MEMBERS,
    )
    # Before the folder mirror's turn, which cannot read a channel.
    assert source_sync._turn_of(src) is source_sync_slack.turn
    address = slack_domain.thread_address(TEAM, SECRET, "1765627200.000000")
    bound = source_sync.bound_source_uri(src, address)
    assert bound == f"{address}#{src.source_id}"
    assert slack_domain.parse_address(bound) == slack_domain.parse_address(address)
    public = KnowledgeSource(org="acme", namespace="ns", name="p", kind="slack", source_id="x")
    assert source_sync.bound_source_uri(public, address) == address
