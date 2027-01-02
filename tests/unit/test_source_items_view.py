"""What one caller is shown of a chat source's channels and a tracker source's teams: each
judged by the catalogue's visibility rule, counted from the catalogue's count rows, over a
fake count read and a stand-in mirror plan."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

import pytest

from server.auth import reach
from server.core import ch
from server.knowledge.api.models_sources import (
    KnowledgeSourceChannel,
    KnowledgeSourceCheck,
    KnowledgeSourceMissingScope,
    KnowledgeSourceProbe,
    KnowledgeSourceRepository,
    KnowledgeSourceTeam,
)
from server.knowledge.app import catalog, mirrors, source_access, source_items_view
from server.knowledge.app.source_items_view import ItemsView
from server.knowledge.domain import kinds, listing_visibility
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.native_proof import NATIVE_PERSON_LISTING
from server.knowledge.domain.sources import (
    ITEM_FIELDS,
    PRIVATE_OPTION,
    KnowledgeSource,
    mirror_capable,
)
from server.observability import degradations
from server.settings import settings

ORG, NS, MIRROR = "acme", "team", "acl-" + "a" * 24
SID = "22222222-2222-4222-8222-222222222222"
SECRET, QUIET, WAITING, CAPPED = "G0SEEDED01", "G0SEEDED02", "G0SEEDED03", "G0SEEDED04"
PENDING = "pending_notice"
MEMBER = to_json(AccessList(emails=("member@example.com",)))
OTHER = to_json(AccessList(emails=("other@example.com",)))


def _source(access: str, name: str = "chat", sid: str = SID) -> KnowledgeSource:
    options = {"private_channels": {"access": access}} if access else {}
    mode = "mirrored" if access == "members" else "namespace"
    return KnowledgeSource(ORG, NS, name, "slack", sid, access=mode, kind_options=options)


MEMBERS, ATTESTED, PUBLIC = _source("members"), _source("namespace"), _source("")
CHANNELS = [
    KnowledgeSourceChannel(
        id=SECRET, name="seeded-private", oldest_seen="2026-11-02", acl_state="ok"
    ),
    KnowledgeSourceChannel(id=QUIET, name="seeded-quiet", acl_state="unread"),
]


def _row(namespace: str, channel: str, access_json: str, documents: int) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_id": SID,
        "kind": "count",
        "item_key": f"channel:{channel}",
        "access_json": access_json,
        "documents": documents,
    }


async def _unasked(src: KnowledgeSource) -> bool:
    raise AssertionError("no source of private channels: no admin check")


async def _unasked_role(src: KnowledgeSource) -> bool:
    raise AssertionError("no source with a propose item: no admin role check")


class _Plan:
    """A marked mirror plan: `sources` the (mirror, source id) it binds with a current
    listing, `lists` the stored lists whose access sets admit its reader."""

    def __init__(self, *, bound: bool = True, lists: Sequence[str] = (), marked: bool = True):
        self.sources = {(MIRROR, SID): NS} if bound else {}
        self.lists = frozenset(lists)
        self.marked, self.unread, self.failed = marked, False, False
        self.asked: list[list[Any]] = []

    def serves(self, namespace: str, source: str) -> bool:
        return (MIRROR, source) in self.sources and namespace == NS

    async def admits(self, sets: Sequence[tuple[str, str, str]]) -> frozenset[Any]:
        self.asked.append(list(sets))
        ch.set_query_tag("knowledge.mirror.check")  # as the evidence read tags its statements
        return frozenset(s for s in sets if s[2] in self.lists)


class _FailingPlan(_Plan):
    """A plan whose evidence read fails while it judges the access lists: it admits
    nothing and is failed from then on, as `ReadPlan.admits` leaves it."""

    async def admits(self, sets: Sequence[tuple[str, str, str]]) -> frozenset[Any]:
        self.asked.append(list(sets))
        self.failed = True
        return frozenset()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The count rows by namespace (`rows`; an exception raises), the plan `prepare`
    answers, the mirrored sources' own sync states (`states`; an exception raises), and
    the reads made."""
    state: dict[str, Any] = {
        "rows": {
            MIRROR: [_row(MIRROR, SECRET, MEMBER, 2), _row(MIRROR, SECRET, OTHER, 3)],
            NS: [_row(NS, SECRET, "", 4), _row(NS, QUIET, "", 1)],
        },
        "plan": _Plan(lists=[MEMBER]),
        "read": [],
        "prepared": 0,
        "states": {},
        "state_reads": [],
    }

    async def read_stats(
        org: str, namespace: str, ids: Sequence[str], kinds: Sequence[str], pin: Any
    ) -> Any:
        assert SID in ids and (tuple(kinds), pin) == (("count",), None)
        state["read"].append(namespace)
        found = state["rows"][namespace]
        if isinstance(found, Exception):
            raise found
        return catalog._StatsRead({SID: catalog._Stats(counts=list(found), counted=True)})

    async def prepare(org: str, namespaces: list[str]) -> Any:
        assert (org, namespaces) == (ORG, [NS])
        state["prepared"] += 1
        return state["plan"]

    async def live_mirror(org: str, namespace: str) -> str:
        return MIRROR

    async def read_states(org: str, namespace: str, names: Any, **kw: Any) -> Any:
        state["state_reads"].append((namespace, dict(names), kw))
        if isinstance(state["states"], Exception):
            raise state["states"]
        return state["states"]

    monkeypatch.setattr(source_items_view.store, "read_states", read_states)
    monkeypatch.setattr(catalog, "_read_stats", read_stats)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    return state


async def _view(
    src: KnowledgeSource,
    *,
    admin: bool = False,
    channels: Sequence[KnowledgeSourceChannel] = CHANNELS,
) -> ItemsView:
    async def is_admin(s: KnowledgeSource) -> bool:
        return admin

    seen = await source_items_view.read(
        ORG,
        NS,
        [src],
        admin=is_admin,
        admin_role=_unasked_role,
        counted=True,
        op="knowledge.source.list",
    )
    return seen.view(src, channels)


async def test_a_member_sees_its_channel_counted_over_the_copies_that_admit_it(world) -> None:
    view = await _view(MEMBERS)
    assert view.visibility == {SECRET: "full", QUIET: "hidden"}
    assert view.documents == {SECRET: 2}
    assert (view.listing_state, view.shows_follow_names) == ("fresh", False)
    assert world["read"] == [MIRROR]


async def test_a_reader_the_copies_do_not_admit_sees_nothing(world) -> None:
    world["plan"] = _Plan(lists=[])
    view = await _view(MEMBERS)
    assert view.visibility == {SECRET: "hidden", QUIET: "hidden"} and view.documents == {}


async def test_a_namespace_admin_who_is_not_a_member_sees_names_and_no_count(world) -> None:
    world["plan"] = _Plan(lists=[])
    view = await _view(MEMBERS, admin=True)
    assert view.visibility == {SECRET: "name_only", QUIET: "name_only"}
    assert view.documents == {} and view.shows_follow_names is True


async def test_a_read_narrowed_to_an_audience_counts_only_the_copies_that_admit_it(
    world,
) -> None:
    """Fails when a read narrowed to an audience shows a channel no copy admits the caller
    to, or counts one over the copies that do not admit it."""
    audience = reach.Audience("group", name="g", sent="group:g")
    with reach.bound(reach.Reach(org=ORG, audience=audience)):
        member = await _view(MEMBERS)
        world["plan"] = _Plan(lists=[])
        stranger = await _view(MEMBERS)
    assert member.visibility == {SECRET: "full", QUIET: "hidden"}
    assert member.documents == {SECRET: 2}
    assert stranger.visibility == {SECRET: "hidden", QUIET: "hidden"}
    assert stranger.documents == {}


async def test_a_stale_listing_admits_nobody(world) -> None:
    """Fails when a list past its bound still admits a member: the plan binds no source
    whose listing is stale, so its rows are not read for a reader and admit nobody."""
    world["plan"] = _Plan(bound=False, lists=[MEMBER])
    member = await _view(MEMBERS)
    assert member.visibility[SECRET] == "hidden" and member.listing_state == "stale"
    admin = await _view(MEMBERS, admin=True)
    assert admin.visibility[SECRET] == "name_only" and admin.listing_state == "stale"
    assert world["read"] == []


@pytest.mark.parametrize("admin", [False, True])
async def test_counts_that_cannot_be_read_admit_nobody_and_count_nothing(
    world, admin: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda op, effect, *_: noted.append((op, effect)))
    world["rows"][MIRROR] = RuntimeError("the stats table did not answer")
    view = await _view(MEMBERS, admin=admin)
    assert set(view.visibility.values()) == {"name_only" if admin else "hidden"}
    assert view.documents == {}
    assert noted == [("knowledge.source.list", "container_counts_unread")]


async def test_access_lists_the_plan_cannot_judge_admit_nobody_and_are_named(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a member's channel vanishes without a word: the counts were read, but
    the evidence read that judges their access lists failed, so they admit nobody, and
    the answer names it as it names a count read that failed."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda op, effect, *_: noted.append((op, effect)))
    world["plan"] = _FailingPlan(lists=[MEMBER])
    view = await _view(MEMBERS)
    assert view.visibility == {SECRET: "hidden", QUIET: "hidden"} and view.documents == {}
    assert world["plan"].asked and view.listing_state == "unknown"
    assert noted == [("knowledge.source.list", "container_counts_unread")]


@pytest.mark.parametrize("src", [PUBLIC, ATTESTED], ids=["public", "attested"])
async def test_a_namespace_count_that_cannot_be_read_shows_the_channels_with_no_count(
    world, src: KnowledgeSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source every reader of the namespace reads shows them its channels whether or
    not its copies were counted: a failed count read leaves `documents` out and is named."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda op, effect, *_: noted.append((op, effect)))
    world["rows"][NS] = RuntimeError("the stats table did not answer")
    view = await _view(src)
    assert view.visibility == {SECRET: "full", QUIET: "full"} and view.documents == {}
    assert noted == [("knowledge.source.list", "container_counts_unread")]


async def test_a_private_channel_with_no_copies_is_hidden_from_a_member(world) -> None:
    view = await _view(MEMBERS)
    assert view.visibility[QUIET] == "hidden" and QUIET not in view.documents


CONFIRMED_AT = "2026-11-01T00:00:00+00:00"


@pytest.mark.parametrize(
    "followed",
    [
        {"follow": "pending_notice"},
        {"follow": "follow_capped"},  # left out by the follow limit before it was read
        {"follow": "overlap"},  # read by an older source, maybe one for its members alone
        {"follow": "stopped", "confirmed_at": CONFIRMED_AT},
    ],
    ids=["waiting", "capped-unread", "overlap", "stopped"],
)
async def test_an_attested_source_shows_every_reader_the_channels_it_reads_alone(
    world, followed: dict[str, str]
) -> None:
    """Every reader of the namespace reads an attested source's copies, so each sees the
    channels it reads counted over every copy, one the follow limit left out after it
    was read included. A followed channel it does not read was never shown to them,
    and may be another source's private channel, so only an admin sees it, by name."""
    unread = KnowledgeSourceChannel(id=WAITING, name="seeded-waiting", **followed)
    capped = KnowledgeSourceChannel(
        id=CAPPED, name="seeded-capped", follow="follow_capped", confirmed_at=CONFIRMED_AT
    )
    channels = [*CHANNELS, unread, capped]
    reader = await _view(ATTESTED, channels=channels)
    assert reader.visibility == {SECRET: "full", QUIET: "full", WAITING: "hidden", CAPPED: "full"}
    assert reader.documents == {SECRET: 4, QUIET: 1, CAPPED: 0}
    assert (reader.listing_state, reader.shows_follow_names) == ("", False)
    admin = await _view(ATTESTED, admin=True, channels=channels)
    assert admin.visibility[WAITING] == "name_only" and WAITING not in admin.documents
    # No mirror holds its copies: no plan is prepared and no mirror is read.
    assert world["prepared"] == 0 and world["read"] == [NS, NS]


async def test_each_source_of_private_channels_is_asked_for_its_own_admin(world) -> None:
    """Fails when one source's admin verdict stands for another's on the same page: with
    sign-in off the caller reads a namespace-read source as its admin
    (`sources._channel_admin`) and no mirrored one, so the first shows a channel it waits
    to read by name and the second hides its channels."""
    members = _source("members", name="chat-two", sid="33333333-3333-4333-8333-333333333333")
    asked: list[str] = []

    async def admin(s: KnowledgeSource) -> bool:
        asked.append(s.name)
        return s.access == "namespace"

    waiting = KnowledgeSourceChannel(id=WAITING, name="seeded-waiting", follow="pending_notice")
    seen = await source_items_view.read(
        ORG, NS, [ATTESTED, members], admin=admin, admin_role=_unasked_role, counted=True, op="op"
    )
    assert asked == ["chat", "chat-two"]
    attested = seen.view(ATTESTED, [*CHANNELS, waiting])
    assert attested.visibility == {SECRET: "full", QUIET: "full", WAITING: "name_only"}
    assert attested.shows_follow_names is True
    mirrored = seen.view(members, CHANNELS)
    assert set(mirrored.visibility.values()) == {"hidden"} and mirrored.shows_follow_names is False


async def test_an_update_narrowed_to_an_audience_shows_the_channels_a_reader_is_shown(
    world,
) -> None:
    """An update shows the admin who sent it a channel waiting for its notice by name,
    the follow item and the offers of a propose item. On a request narrowed to an
    audience its view is the one a list answers a reader who is no admin: the waiting
    channel, the follow item and each offer are left out, and `audience_channels` and
    `audience_ids` keep the channels that view shows. An audience that names the person
    read as narrows nothing: the admin's view, and every channel."""
    items = [
        {"type": "channel", "id": SECRET, "read_from": CONFIRMED_AT},
        {"type": "follow", "include": ["seeded-*"]},
    ]
    attested = dataclasses.replace(ATTESTED, items=items)
    waiting = KnowledgeSourceChannel(id=WAITING, name="seeded-waiting", follow=PENDING)
    channels = [*CHANNELS, waiting]
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    alone = await source_items_view.update_view(attested, channels)
    assert (alone.visibility[WAITING], alone.shows_follow_names) == ("name_only", True)
    assert source_items_view.apply_items(items, alone) == items
    with reach.bound(audience):
        narrowed = await source_items_view.update_view(attested, channels)
        assert narrowed == await _view(attested, channels=channels)
        assert source_items_view.audience_channels(channels, narrowed) == CHANNELS
        # In the order given; an id the view does not hold is left out.
        sent = [WAITING, QUIET, "C0NOTHELD1", SECRET]
        assert source_items_view.audience_ids(sent, narrowed) == [QUIET, SECRET]
    assert (narrowed.visibility[WAITING], narrowed.shows_follow_names) == ("hidden", False)
    assert source_items_view.apply_items(items, narrowed) == [items[0]]
    shown = source_items_view.apply_channels(channels, narrowed)
    assert [c.id for c in shown] == [SECRET, QUIET]

    person = reach.Audience("user", name="u1", sent="user:u1")
    with reach.bound(reach.Reach(org=ORG, person="u1", audience=person)):
        assert await source_items_view.update_view(attested, channels) == alone
        assert source_items_view.audience_channels(channels, narrowed) == channels
        # Not narrowed: every id sent, one the view does not hold too.
        sent = [WAITING, "C0NOTHELD1", SECRET]
        assert source_items_view.audience_ids(sent, narrowed) == sent

    proposing = KnowledgeSource(
        ORG, NS, "chat", "slack", SID, items=[{"type": "propose", "include": ["seeded-*"]}]
    )
    offer = KnowledgeSourceChannel(
        id=WAITING, name="seeded-waiting", follow="proposed", origin="propose"
    )
    alone = await source_items_view.update_view(proposing, [*CHANNELS, offer])
    assert (alone.proposals, alone.visibility[WAITING]) == (True, "name_only")
    with reach.bound(audience):
        narrowed = await source_items_view.update_view(proposing, [*CHANNELS, offer])
        assert source_items_view.audience_ids([WAITING], narrowed) == []
    assert (narrowed.proposals, narrowed.visibility[WAITING]) == (False, "hidden")


async def test_an_update_of_a_mirrored_source_narrowed_to_an_audience_marks_its_request(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update of a mirrored source of private channels marks its request where an
    admin may read a listing, as a list marks its own: for the caller alone, who is
    shown each channel by name, and on a request narrowed to an audience, which is
    shown no channel and no follow name."""
    world["plan"] = _Plan(lists=[])
    marks: list[str] = []
    monkeypatch.setattr(source_access, "admin_reads_listing", lambda auth, src: True)
    monkeypatch.setattr(source_items_view, "mark_mirrored", lambda: not marks.append("marked"))

    alone = await source_items_view.update_view(MEMBERS, CHANNELS)
    assert marks == ["marked"]
    assert alone.visibility == {SECRET: "name_only", QUIET: "name_only"}
    assert alone.shows_follow_names is True
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))
    with reach.bound(audience):
        narrowed = await source_items_view.update_view(MEMBERS, CHANNELS)
    assert marks == ["marked", "marked"]
    assert narrowed.visibility == {SECRET: "hidden", QUIET: "hidden"}
    assert narrowed.shows_follow_names is False


def test_refusal_channels_names_the_sent_ids_alone_on_a_request_narrowed_to_an_audience() -> None:
    """Fails when the `channels` of a refusal of an update narrowed to an audience hold
    more than each channel the call sent by its id, with the `reason` its entry has, or
    when the caller alone, or an audience that names the person read as, is not answered
    the channels the source reads beside the call's and then the call's, each as given. An
    audience that names another person narrows the request too, and so does one that names
    the person a call by attribution acts for."""
    kept = [{"id": SECRET, "name": "seeded-private", "status": "ok"}]
    sent = [
        {"id": WAITING, "name": "seeded-waiting", "status": PENDING},
        {"id": QUIET, "name": "seeded-quiet", "reason": "archived"},
    ]
    assert source_items_view.refusal_channels(sent, beside=kept) == [*kept, *sent]
    assert source_items_view.refusal_channels(sent) == sent
    person = reach.Audience("user", name="u1", sent="user:u1")
    with reach.bound(reach.Reach(org=ORG, person="u1", audience=person)):
        assert source_items_view.refusal_channels(sent, beside=kept) == [*kept, *sent]
    other = reach.Audience("user", name="u2", sent="user:u2")
    by_id = [{"id": WAITING}, {"id": QUIET, "reason": "archived"}]
    for narrowed in (
        reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g")),
        reach.Reach(org=ORG, person="u1", audience=other),
        reach.Reach(org=ORG, mode="attribution", person="u1", audience=person),
    ):
        with reach.bound(narrowed):
            assert source_items_view.refusal_channels(sent, beside=kept) == by_id
            assert source_items_view.refusal_channels([], beside=kept) == []


async def test_a_mirrored_count_read_keeps_the_answer_s_query_tag(world) -> None:
    """Fails when the statements an answer runs after judging a member's access lists
    are tagged as the mirror check's rather than the answer's own op."""
    ch.set_query_tag("knowledge.source.list")
    view = await _view(MEMBERS)
    assert view.documents == {SECRET: 2} and world["plan"].asked
    assert ch.current_query_tag() == "knowledge.source.list"


async def test_channel_items_alone_are_judged_by_their_id(world) -> None:
    """An answer naming channel items with no entry of their own (a card update's, an
    update's removed ones) judges each as list judges the channel: one whose copies admit
    the admin in full, another by its id alone."""
    world["plan"] = _Plan(lists=[MEMBER])
    items = [
        {"type": "channel", "id": SECRET, "read_from": CONFIRMED_AT},
        {"type": "channel", "id": QUIET, "read_from": CONFIRMED_AT},
        {"type": "follow", "include": ["seeded-*"]},
    ]
    channels = source_items_view.item_channels(items)
    assert [c.id for c in channels] == [SECRET, QUIET]
    view = await _view(MEMBERS, admin=True, channels=channels)
    assert source_items_view.apply_items(items, view) == [
        items[0],
        {"type": "channel", "id": QUIET},
        items[2],
    ]


async def test_a_public_source_asks_no_admin_and_prepares_no_plan(world) -> None:
    seen = await source_items_view.read(
        ORG, NS, [PUBLIC], admin=_unasked, admin_role=_unasked_role, counted=True, op="op"
    )
    view = seen.view(PUBLIC, CHANNELS)
    assert view.visibility == {SECRET: "full", QUIET: "full"}
    assert view.documents == {SECRET: 4, QUIET: 1} and view.shows_follow_names is True
    assert world["prepared"] == 0


async def test_a_namespace_with_no_chat_source_reads_nothing(world) -> None:
    folder = KnowledgeSource(ORG, NS, "drive", "gdrive", SID, access="mirrored")
    seen = await source_items_view.read(
        ORG, NS, [folder], admin=_unasked, admin_role=_unasked_role, counted=True, op="op"
    )
    assert (seen.plan, seen.counts, world["prepared"], world["read"]) == (None, {}, 0, [])


async def test_a_count_read_for_the_list_is_one_per_namespace(world) -> None:
    other = _source("", name="chat-two", sid="33333333-3333-4333-8333-333333333333")
    seen = await source_items_view.read(
        ORG, NS, [PUBLIC, other], admin=_unasked, admin_role=_unasked_role, counted=True, op="op"
    )
    assert world["read"] == [NS] and set(seen.counts) == {SID}


async def test_an_offer_of_a_propose_item_is_named_to_an_admin_and_hidden_from_others(
    world,
) -> None:
    """Fails when a channel a propose item offered, which no turn reads yet, is shown to
    a reader who cannot confirm it, or counted for an admin who can, one waiting for its
    notice again after it changed included."""
    proposing = KnowledgeSource(
        ORG, NS, "chat", "slack", SID, items=[{"type": "propose", "include": ["seeded-*"]}]
    )
    offers = {WAITING: "proposed", "C0SEEDED04": "awaiting_member", "C0SEEDED05": PENDING}
    channels = [
        *CHANNELS,
        *(
            KnowledgeSourceChannel(id=cid, name=cid.lower(), follow=state, origin="propose")
            for cid, state in offers.items()
        ),
        # The follow item's waiting channel of the same source: the container rule.
        KnowledgeSourceChannel(id="C0SEEDED06", name="seeded-six", follow=PENDING, origin="follow"),
    ]

    async def role(answer: bool) -> Any:
        async def asked(src: KnowledgeSource) -> bool:
            assert src is proposing
            return answer

        return asked

    for answer, shown in ((True, "name_only"), (False, "hidden")):
        seen = await source_items_view.read(
            ORG,
            NS,
            [proposing],
            admin=_unasked,
            admin_role=await role(answer),
            counted=True,
            op="op",
        )
        view = seen.view(proposing, channels)
        assert view.proposals is answer
        assert view.visibility == {
            SECRET: "full",
            QUIET: "full",
            **dict.fromkeys(offers, shown),
            "C0SEEDED06": "full",
        }
        assert view.documents == {SECRET: 4, QUIET: 1, "C0SEEDED06": 0}


def test_channels_and_items_are_projected_as_their_view_says() -> None:
    view = ItemsView(
        {SECRET: "full", QUIET: "name_only"},
        {SECRET: 2},
        listing_state="fresh",
        shows_follow_names=False,
        walked=True,
    )
    secret, quiet = source_items_view.apply_channels(CHANNELS, view)
    assert (secret.documents, secret.oldest_seen, secret.listing_state, secret.acl_state) == (
        2,
        "2026-11-02",
        "fresh",
        "ok",
    )
    # The name-only entry tells nothing of how the channel's members were read.
    assert (quiet.name, quiet.documents, quiet.listing_state, quiet.acl_state) == (
        "seeded-quiet",
        None,
        "fresh",
        "",
    )
    items = [
        {"type": "channel", "id": SECRET, "read_from": "2026-12-01T00:00:00+00:00"},
        {"type": "channel", "id": QUIET, "read_from": "2026-12-01T00:00:00+00:00"},
        {"type": "channel", "id": WAITING, "read_from": "2026-12-01T00:00:00+00:00"},
        {"type": "follow", "include": ["seeded-*"]},
    ]
    assert source_items_view.apply_items(items, view) == [
        items[0],
        {"type": "channel", "id": QUIET},
    ]
    named = ItemsView(view.visibility, {}, listing_state="", shows_follow_names=True, walked=True)
    assert source_items_view.apply_items(items, named)[-1] == items[-1]


def test_an_audit_row_names_a_follow_item_of_a_source_of_private_channels_by_its_type() -> None:
    """An audit row names the items of an add's or an update's answer as the answer does,
    each a copy one level deep, except a follow or a propose item of an answer that states
    private channels, of either access, or no options: that item by its type; a channel
    item of an answer that states member access, or no options: by its type; and a team
    item of an answer that states member access, no options, or `items` that name no team
    and no workspace: by its type."""
    audit_items = source_items_view.audit_items
    channel = {"type": "channel", "id": SECRET, "read_from": "2026-12-01T00:00:00+00:00"}
    follow = {"type": "follow", "include": ["plans-*"], "exclude": ["plans-old-*"]}
    propose = {"type": "propose", "include": ["plans-*"], "exclude": []}
    items = [channel, follow, propose]
    by_type = [{"type": "channel"}, {"type": "follow"}, {"type": "propose"}]
    # A later item type of the chat kind fails here: its author decides how a row names it.
    assert source_items_view._PATTERN_ITEMS == {"follow", "propose"}
    namespace = {"kind_options": {"private_channels": {"access": "namespace"}}, "added": items}
    assert audit_items(namespace, "added") == [channel, *by_type[1:]]
    members = {"kind_options": {"private_channels": {"access": "members"}}, "added": items}
    assert audit_items(members, "added") == by_type
    assert by_type[1] == listing_visibility.project_item(follow, "name_only")
    # A source of public channels: every item as the answer names it.
    public = {"kind_options": {"private_channels": None, "author_tags": True}, "items": items}
    named = audit_items(public, "items")
    assert named == items
    named[1]["include"] = []
    assert follow["include"] == ["plans-*"]
    for unstated in ({"removed": items}, {"kind_options": None, "removed": items}):
        assert audit_items(unstated, "removed") == by_type
    folder = [{"type": "folder", "id": "f", "recursive": True}]
    assert audit_items({"kind_options": None, "items": folder}, "items") == folder
    # A tracker source: each answer states its `items`, as an add's and an update's do.
    team = {"type": "team", "id": "T-SEC", "include": ["issues"]}
    workspace = {"type": "workspace", "include": ["issues"]}
    project = {"type": "project", "id": "p1"}
    mirrored = {"private_teams": {"access": "members"}}
    answer = {"kind_options": mirrored, "items": [team], "added": [team, workspace]}
    assert audit_items(answer, "added") == [{"type": "team"}, workspace]
    for options in ({"private_teams": {"access": "namespace"}}, {"private_teams": None}):
        answer = {"kind_options": options, "items": [team, workspace]}
        assert audit_items(answer, "items") == [team, workspace]
    answer = {"kind_options": {"private_teams": None}, "items": [team], "removed": [team]}
    assert audit_items(answer, "removed") == [team]
    # An update that leaves the source with project items alone states no team option.
    left = {"kind_options": {"private_teams": None}, "items": [project]}
    left |= {"removed": [team, workspace], "added": [project]}
    assert audit_items(left, "removed") == [{"type": "team"}, workspace]
    assert audit_items(left, "added") == [project]
    unstated = {"kind_options": None, "removed": [team, workspace, project]}
    assert audit_items(unstated, "removed") == [{"type": "team"}, workspace, project]


# A tracker source's teams.


TRACKER = KnowledgeSource(
    ORG,
    NS,
    "tracker",
    "linear",
    SID,
    items=[{"type": "team", "id": "T-SEC"}],
    access="mirrored",
    kind_options={"private_teams": {"access": "members"}},
)
TEAMS = [
    KnowledgeSourceTeam(id="T-SEC", name="Security", private=True, acl_state="ok"),
    KnowledgeSourceTeam(id="T-OPS", name="Operations"),
]


def _team_row(namespace: str, team: str, access_json: str, documents: int) -> dict[str, Any]:
    return _row(namespace, "", access_json, documents) | {"item_key": f"team:{team}"}


async def _team_view(src: KnowledgeSource, *, admin: bool = False) -> ItemsView:
    asked: list[str] = []

    async def is_admin(s: KnowledgeSource) -> bool:
        asked.append(s.name)
        return admin

    seen = await source_items_view.read(
        ORG,
        NS,
        [src],
        admin=is_admin,
        admin_role=_unasked_role,
        counted=True,
        op="knowledge.source.list",
    )
    assert asked == [src.name]  # every tracker source of teams is judged
    return seen.team_view(src, TEAMS)


@pytest.mark.parametrize(
    ("viewer", "visibility", "documents"),
    [
        ("member", {"T-SEC": "full", "T-OPS": "hidden"}, {"T-SEC": 2}),
        ("admin", {"T-SEC": "name_only", "T-OPS": "name_only"}, {}),
        ("other", {"T-SEC": "hidden", "T-OPS": "hidden"}, {}),
    ],
)
async def test_each_viewer_sees_a_mirrored_tracker_s_teams_by_the_catalogue_s_rule(
    world, viewer: str, visibility: dict[str, str], documents: dict[str, int]
) -> None:
    world["rows"][MIRROR] = [
        _team_row(MIRROR, "T-SEC", MEMBER, 2),
        _team_row(MIRROR, "T-SEC", OTHER, 3),
    ]
    world["plan"] = _Plan(lists=[MEMBER] if viewer == "member" else [])
    view = await _team_view(TRACKER, admin=viewer == "admin")
    assert (view.visibility, view.documents) == (visibility, documents)
    assert view.listing_state == "fresh"


async def test_a_tracker_every_reader_reads_shows_its_turn_s_counts_and_reads_none(world) -> None:
    shared = KnowledgeSource(ORG, NS, "tracker", "linear", SID, items=[{"type": "workspace"}])
    teams = [
        KnowledgeSourceTeam(id="T-OPS", name="Operations", documents=4),
        KnowledgeSourceTeam(id="T-SEC", status="private_withheld", private=True, withheld=3),
    ]

    async def is_admin(s: KnowledgeSource) -> bool:
        return False

    seen = await source_items_view.read(
        ORG,
        NS,
        [shared],
        admin=is_admin,
        admin_role=_unasked_role,
        counted=True,
        op="knowledge.source.list",
    )
    view = seen.team_view(shared, teams)
    assert view.visibility == {"T-OPS": "full", "T-SEC": "hidden"}
    assert view.documents == {"T-OPS": 4} and view.listing_state == ""
    assert world["read"] == [] and world["prepared"] == 0


@pytest.mark.parametrize("mode", ["shared", "connected", "worker"])
@pytest.mark.parametrize("counted", [True, False], ids=["counted", "withheld"])
def test_a_namespace_source_s_walk_figures_follow_the_decision_whatever_its_mode(
    mode: str, counted: bool
) -> None:
    """A source whose copies live in the namespace counts its channels and teams over every
    copy, a hidden one's included, whatever its credential mode. Fails when a read whose
    counts are withheld is shown a channel's or a team's figure of such a source that
    `served` does not name, so the figures fail open for a mode this build serves no
    other way; or when a counted read is not shown them."""
    chat = dataclasses.replace(PUBLIC, credential_mode=mode)
    tracker = KnowledgeSource(
        ORG, NS, "tracker", "linear", SID, items=[{"type": "workspace"}], credential_mode=mode
    )
    counts = {SID: {f"channel:{QUIET}": 4}}
    seen = source_items_view.Seen(
        frozenset(), "knowledge.source.list", counts=counts, counted=counted
    )
    channels = seen.view(chat, [KnowledgeSourceChannel(id=QUIET, name="seeded-quiet")])
    teams = seen.team_view(tracker, [KnowledgeSourceTeam(id="T-OPS", name="Ops", documents=4)])
    figures = (channels.documents, teams.documents, channels.walked, teams.walked)
    assert figures == (
        ({QUIET: 4}, {"T-OPS": 4}, True, True) if counted else ({}, {}, False, False)
    )


def test_an_audit_row_names_whole_the_items_a_list_shows_a_reader_no_copy_admits() -> None:
    """An audit row names whole the items a list shows a reader of the namespace whom no
    copy admits, and every other item by its type: of a chat source of member access, of
    private channels the namespace reads and of public channels, and of a tracker source
    of member access and of one the namespace reads, with team items no turn has listed
    and with the workspace item."""
    # A later item type of the tracker kind fails here: its author decides how a row names it.
    assert set(ITEM_FIELDS["linear"]) == {"project", "team", "workspace"}
    # A kind with a private option whose shared source the mirror can hold without it fails here:
    # the author who proves that access decides how a row names its items.
    assert not any(mirror_capable(k) or k in NATIVE_PERSON_LISTING for k in PRIVATE_OPTION)
    reader = source_items_view.Seen(frozenset(), "knowledge.source.list", counted=True)
    chat = [
        {"type": "channel", "id": SECRET, "read_from": "2026-12-01T00:00:00+00:00"},
        {"type": "follow", "include": ["plans-*"], "exclude": []},
    ]
    listed = []
    for src in (MEMBERS, ATTESTED, PUBLIC):
        view = reader.view(src, source_items_view.item_channels(chat))
        listed.append((src, chat, source_items_view.apply_items(chat, view)))
    teams = [{"type": "team", "id": t, "include": ["issues"]} for t in ("T-SEC", "T-OPS")]
    workspace = [{"type": "workspace", "include": ["issues"]}]
    for src in (TRACKER, dataclasses.replace(TRACKER, access="namespace", kind_options={})):
        view = reader.team_view(src, [])
        for items in (teams, workspace):
            held = dataclasses.replace(src, items=items)
            listed.append((held, items, source_items_view.apply_team_items(items, view)))
    whole = []
    for src, items, shown in listed:
        answer = {"kind_options": kinds.entry_options(src), "items": items}
        named = source_items_view.audit_items(answer, "items")
        assert [n for n, i in zip(named, items, strict=True) if n == i] == shown
        assert all(n in (i, {"type": i["type"]}) for n, i in zip(named, items, strict=True))
        whole.append(len(shown))
    # Each source is told from the others: no item, one and both shown.
    assert whole == [0, 1, 2, 0, 1, 2, 1]


def test_an_update_narrowed_to_an_audience_answers_a_tracker_s_items_as_a_reader_no_copy_admits_is_shown_them() -> (
    None
):
    """A request that is not narrowed is answered a tracker source's items whole, one
    whose audience names the person read as included. An update narrowed to an audience,
    a group, a person other than the one read as or any audience of a bot that acts for a
    person by attribution, answers them as a list shows them to a reader of the namespace
    whom no copy admits, with no team listed: no team item of a source of member access,
    its workspace and project items whole, and every item of a source the namespace
    reads."""
    teams = [{"type": "team", "id": t, "include": ["issues"]} for t in ("T-SEC", "T-OPS")]
    workspace = [{"type": "workspace", "include": ["issues"]}]
    project = {"type": "project", "id": "p1"}
    items = [*teams, *workspace, project]
    whole = [dict(i) for i in items]  # a copy: a cut made in place on `items` differs from it
    reader = source_items_view.Seen(frozenset(), "knowledge.source.list", counted=True)
    group = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))
    person = reach.Audience("user", name="u1", sent="user:u1")
    other = reach.Audience("user", name="u2", sent="user:u2")
    shared = dataclasses.replace(TRACKER, access="namespace", kind_options={})
    for src, shown in ((TRACKER, [*workspace, project]), (shared, whole)):
        assert source_items_view.update_team_items(src, items) == whole
        with reach.bound(group):
            narrowed = source_items_view.update_team_items(src, items)
        assert narrowed == shown
        assert narrowed == source_items_view.apply_team_items(whole, reader.team_view(src, []))
        with reach.bound(reach.Reach(org=ORG, person="u1", audience=other)):
            assert source_items_view.update_team_items(src, items) == shown
        with reach.bound(reach.Reach(org=ORG, mode="attribution", person="u1", audience=person)):
            assert source_items_view.update_team_items(src, items) == shown
        with reach.bound(reach.Reach(org=ORG, person="u1", audience=person)):
            assert source_items_view.update_team_items(src, items) == whole


def test_an_update_narrowed_to_an_audience_answers_an_empty_probe_of_a_mirrored_source() -> None:
    """A request that is not narrowed is answered the probe of its update whole, one whose
    audience names the person read as included. An update narrowed to an audience, a
    group, a person other than the one read as or any audience of a bot that acts for a
    person by attribution, answers an empty probe of a source whose copies live in the
    mirror, a tracker source of member access and a recording source alike, and the probe
    whole of a source the namespace reads."""
    found = KnowledgeSourceProbe(
        documents=2,
        more=True,
        sample=["made-up title one"],
        checked=1,
        sampled=True,
        channels=CHANNELS[:1],
        participants="unavailable",
        missing_scope="made-up:scope",
        missing_scopes=[KnowledgeSourceMissingScope(feature="summaries", scope="made-up:scope")],
        users=3,
        users_estimated=True,
        repositories=[KnowledgeSourceRepository(repository="acme/made-up", id=7, private=True)],
        checks=[KnowledgeSourceCheck(name="credential", outcome="passed", detail="made-up")],
    )
    # Every field holds a value of its own, so an answer that keeps one is not empty.
    unset = KnowledgeSourceProbe()
    assert all(getattr(found, name) != getattr(unset, name) for name in type(found).model_fields)
    person = reach.Audience("user", name="u1", sent="user:u1")
    narrowed = [
        reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g")),
        reach.Reach(
            org=ORG, person="u1", audience=reach.Audience("user", name="u2", sent="user:u2")
        ),
        reach.Reach(org=ORG, mode="attribution", person="u1", audience=person),
    ]
    recording = dataclasses.replace(TRACKER, kind="recording", kind_options={})
    shared = dataclasses.replace(TRACKER, access="namespace", kind_options={})
    for src, empty in ((TRACKER, True), (recording, True), (shared, False)):
        assert source_items_view.update_probe(src, found) == found
        with reach.bound(reach.Reach(org=ORG, person="u1", audience=person)):
            assert source_items_view.update_probe(src, found) == found
        for held in narrowed:
            with reach.bound(held):
                answered = source_items_view.update_probe(src, found)
            assert answered == (KnowledgeSourceProbe() if empty else found)


async def test_the_mirrored_trackers_own_states_are_read_in_one_statement(world) -> None:
    other = dataclasses.replace(TRACKER, name="tracker-2", source_id="sid-2")
    world["states"] = {SID: {"detail": "{}"}}
    seen = await source_items_view.read(
        ORG, NS, [TRACKER, other], admin=_no_admin, admin_role=_unasked_role, counted=True, op="op"
    )
    assert world["state_reads"] == [(MIRROR, {SID: SID, "sid-2": "sid-2"}, {})]
    assert seen.team_states == {SID: {"detail": "{}"}}


async def test_a_mirror_state_that_cannot_be_read_names_the_op_and_fails_no_answer(
    world, monkeypatch: pytest.MonkeyPatch
) -> None:
    world["states"] = RuntimeError("down")
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(degradations, "partial", lambda op, code, *a: noted.append((op, code)))
    seen = await source_items_view.read(
        ORG,
        NS,
        [TRACKER],
        admin=_no_admin,
        admin_role=_unasked_role,
        counted=True,
        op="knowledge.source.list",
    )
    assert seen.team_states == {}
    assert noted == [("knowledge.source.list", "container_state_unread")]


async def _no_admin(src: KnowledgeSource) -> bool:
    return False
