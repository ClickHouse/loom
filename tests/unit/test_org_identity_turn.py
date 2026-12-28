"""The org identity source's writes over fakes: a page and a turn's end hold out every
address a keep-out list holds and write nothing when a list cannot be read; a turn's end
reads a subtree its pages share once, plans each walk once and joins its walks off the
event loop a page's members at a time, and runs its retirement and its over-cap count
outside the sources lease; a clear writes the option off before it retires and retires again when nothing is
designated; the retirement pass goes on past an org whose retirement fails; the stale
count reads every designated source; a group entry of a source declaring the org's
evidence is judged by the org's rows."""

from __future__ import annotations

import dataclasses
import json
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import alias_rows
from server.code.app.index.pass_budget import PassBudget
from server.core.errors import ClaimLostError, ValidationError
from server.knowledge.app import identity_stream, source_access
from server.knowledge.app import org_identity as app
from server.knowledge.domain import group_cap
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.org_identity import (
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
    Key,
    Nesting,
    address_hash,
    join_members,
)
from server.knowledge.domain.sources import GroupEvidence, KnowledgeSource
from tests.unit._group_read import answered

ORG = "acme"
AT = datetime(2026, 3, 4, 10, 0, tzinfo=UTC)
SRC = KnowledgeSource(
    org=ORG,
    namespace="directory",
    name="people",
    kind="mcp",
    source_id="s1",
    credential_mode="worker",
    identity_stream=True,
    org_identity=True,
)
ANN, ANN2, BOB, CAL = "ann@example.com", "ann.lee@example.com", "bob@example.com", "cal@example.com"


def _hash(address: str) -> str:
    return address_hash(ORG, address)


def _user(primary: str, *others: str) -> Any:
    return SimpleNamespace(
        id=primary, email=primary, email_verified=True, emails=list(others), active=True
    )


def _group(gid: str, *members: str) -> Any:
    return SimpleNamespace(
        id=gid, members=list(members), complete=True, display_name=gid, emails=[], member_groups=[]
    )


class _Lease:
    """`sources_lease` that counts its holds and records what ran inside one."""

    def __init__(self) -> None:
        self.held = 0

    @asynccontextmanager
    async def __call__(self, org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        self.held += 1
        try:
            yield
        finally:
            self.held -= 1


class World(SimpleNamespace):
    pass


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(
        lease=_Lease(),
        erased=set(),
        suppressed=set(),
        unreadable=False,
        people=[],
        groups=[],
        keyed={},
        aliases=[],
        under_lease={},
        taken=set(),
    )

    async def suppressor(org: str, namespace: str) -> Any:
        if w.unreadable:
            raise OSError("the keep-out entries did not answer")
        person = SimpleNamespace(emails=frozenset(w.suppressed))
        return SimpleNamespace(entries=[SimpleNamespace(person=person)])

    async def erased(org: str, hashes: Any) -> set[str]:
        return set(hashes) & w.erased

    async def write_keyed(key: Any, groups: Any, read_at: datetime, *, capped: bool) -> int:
        w.keyed.setdefault(key.source_id, {}).update(groups)
        return len(groups)

    async def directory_rows(org: str, claims: Any, removals: Any, confirms: Any, at: Any) -> Any:
        rows = [
            alias_rows.AliasRow(org, c.person, c.address, c.origin, c.state, "", at, 1)
            for c in claims
            if c.address not in w.taken
        ]
        return rows, {c.person for c in claims if c.address in w.taken}

    @asynccontextmanager
    async def claim_lease(org: str) -> AsyncIterator[None]:
        yield

    def recorded(name: str, answer: Any = None) -> AsyncMock:
        async def run(*_: Any, **__: Any) -> Any:
            w.under_lease[name] = w.lease.held
            return answer

        return AsyncMock(side_effect=run)

    monkeypatch.setattr(app.source_ops, "sources_lease", w.lease)
    monkeypatch.setattr(app.suppression, "suppressor", suppressor)
    monkeypatch.setattr(app.store, "erased", erased)
    monkeypatch.setattr(app.store, "insert_people", AsyncMock(side_effect=w.people.extend))
    monkeypatch.setattr(app.store, "insert_groups", AsyncMock(side_effect=w.groups.extend))
    monkeypatch.setattr(app.identity_stream, "write_keyed", write_keyed)
    monkeypatch.setattr(
        app.alias_rows, "persons_of", AsyncMock(return_value={ANN: "ann", BOB: "bob"})
    )
    monkeypatch.setattr(app.alias_rows, "own", AsyncMock(return_value=[]))
    monkeypatch.setattr(app.alias_rows, "claim_lease", claim_lease)
    monkeypatch.setattr(app.alias_rows, "directory_rows", directory_rows)
    monkeypatch.setattr(app.alias_rows, "write", AsyncMock(side_effect=w.aliases.extend))
    monkeypatch.setattr(app.identity_stream, "retire_keyed", recorded("retire_keyed", 0))
    monkeypatch.setattr(app, "retire", recorded("retire", 0))
    monkeypatch.setattr(app.identity_stream, "write_cap_keyed", recorded("write_cap", True))
    return w


async def _prove() -> KnowledgeSource:
    return SRC


async def _page(
    world: World, *, counted: tuple[int, ...] = ()
) -> tuple[app.Page, identity_stream.Written]:
    written = identity_stream.Written()
    page = await app.write_page(
        SRC,
        [_user(ANN, ANN2), _user(BOB, "bob.k@example.com"), _user(CAL)],
        [_group("g-eng", ANN, BOB, CAL)],
        AT,
        written,
        room=10,
        prove=_prove,
        counted=counted,
    )
    return page, written


async def test_a_page_holds_an_erased_person_out_of_every_row(world: World) -> None:
    """Fails when an erased person is a member, gets an alias or a people row, or when the
    count misses their addresses or counts the person more than once."""
    world.erased = {_hash(ANN), _hash(ANN2)}
    page, written = await _page(world)
    assert world.keyed["org-identity-direct"] == {"g-eng": [BOB, CAL]}
    assert {a.person for a in world.aliases} == {"bob"}
    assert {r["address_sha256"] for r in world.people} == {
        _hash(BOB),
        _hash("bob.k@example.com"),
        _hash(CAL),
    }
    assert (page.kept_out, written.users_refused, page.unread) == (2, 1, False)


@pytest.mark.parametrize(
    ("counted", "refused"),
    [
        # Ann held out and Bob's alias refused: one each, however many addresses.
        ((), 2),
        # Ann's entity record was refused for the same keep-out entry, counted already.
        ((0,), 1),
        # Cal's entity record was refused, and the page refuses him nothing.
        ((0, 2), 1),
    ],
)
async def test_a_page_counts_each_user_it_refuses_once(
    world: World, counted: tuple[int, ...], refused: int
) -> None:
    """Fails when `users_refused` counts a user once per address held out or per alias
    refused, so it can pass the users the page sent, or counts again a user whose entity
    record was refused."""
    world.suppressed = {_hash(ANN), _hash(ANN2)}
    world.taken = {"bob.k@example.com"}
    page, written = await _page(world, counted=counted)
    assert (page.kept_out, written.users_refused) == (2, refused)
    assert world.aliases == []


async def test_a_page_holds_a_kept_out_person_out_of_memberships_and_aliases(
    world: World,
) -> None:
    """A keep-out entry of the source's namespace holds the person out of every membership
    and alias; only an erasure's `erased` row keeps their people row out too."""
    world.suppressed = {_hash(ANN)}
    page, _written = await _page(world)
    assert world.keyed["org-identity-direct"] == {"g-eng": [BOB, CAL]}
    assert {a.person for a in world.aliases} == {"bob"}
    assert _hash(ANN) in {r["address_sha256"] for r in world.people}
    assert page.kept_out == 1


async def test_a_page_whose_keep_out_list_cannot_be_read_writes_nothing(world: World) -> None:
    world.unreadable = True
    page, written = await _page(world)
    assert (world.keyed, world.aliases, world.people, world.groups) == ({}, [], [], [])
    assert page.unread and written.users_status == "records_pending"
    assert written.groups_incomplete == 1


def _listed(monkeypatch: pytest.MonkeyPatch, groups: dict[str, list[str]]) -> AsyncMock:
    """The turn's groups as `turn_groups` reads them, each holding the groups `groups`
    names, and their own members: each group's id as its one member."""
    rows = [
        {"group_id": gid, "member_groups": held, "complete": 1}
        for gid, held in sorted(groups.items())
    ]
    monkeypatch.setattr(app.store, "turn_groups", AsyncMock(return_value=rows))

    async def direct(org: str, wanted: Any, read_at: datetime) -> dict[str, list[str]]:
        return {g: [f"{g}@example.com"] for g in wanted}

    read = AsyncMock(side_effect=direct)
    monkeypatch.setattr(app.store, "direct_members", read)
    return read


async def test_a_turns_end_flattens_holds_out_and_retires_outside_the_lease(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a held-out address joins a flattened membership, or when the retirement
    or the over-cap count runs inside the sources lease, whose hold is bounded for a few
    statements."""
    _listed(monkeypatch, {"g1": ["g2"], "g2": []})
    world.erased = {_hash("g2@example.com")}
    ended = await app.end_turn(SRC, AT, whole=True, prove=_prove)
    assert world.keyed["org-identity"] == {"g1": ["g1@example.com"], "g2": []}
    assert world.under_lease == {"retire_keyed": 0, "retire": 0, "write_cap": 0}
    assert ended.whole and not ended.unread


async def test_a_turns_end_that_cannot_read_a_keep_out_list_retires_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _listed(monkeypatch, {"g1": []})
    world.unreadable = True
    ended = await app.end_turn(SRC, AT, whole=True, prove=_prove)
    assert (ended.whole, ended.unread) == (False, True)
    assert world.keyed == {} and world.under_lease == {}


async def test_a_turns_end_reads_a_subtree_its_pages_share_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two roots on two pages both hold g3: its members are read and joined once, before
    either, and every root still gets them."""
    monkeypatch.setattr(app, "PAGE", 1)
    read = _listed(monkeypatch, {"g1": ["g3"], "g2": ["g3"], "g3": []})
    await app.end_turn(SRC, AT, whole=True, prove=_prove)
    assert [sorted(c.args[1]) for c in read.await_args_list] == [["g3"], ["g1"], ["g2"]]
    assert world.keyed["org-identity"]["g2"] == ["g2@example.com", "g3@example.com"]


async def test_a_group_many_groups_hold_is_read_and_joined_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when each holder walks the hub's subtree again, so a directory where many
    groups hold one large group costs the holders times the subtree, or when the hub's
    walk is dropped before its last holder, on a later page, is joined."""
    edges = {f"h{i}": ["hub"] for i in range(50)} | {"hub": [f"t{i}" for i in range(50)]}
    edges |= {f"t{i}": [] for i in range(50)}
    read = _listed(monkeypatch, edges)
    joined: list[list[str] | None] = []

    def join(own: list[str] | None, held: Any, bound: int) -> frozenset[str] | None:
        joined.append(own)
        return join_members(own, held, bound)

    monkeypatch.setattr(app, "join_members", join)
    monkeypatch.setattr(app, "PAGE", 10)
    walks = app._Walks(ORG, AT, app.Nesting.of(edges, 10), dict.fromkeys(edges, True))
    found: dict[str, list[str] | None] = {}
    while not walks.done:
        found |= await walks.page()
    assert sorted(g for c in read.await_args_list for g in c.args[1]) == sorted(edges)
    assert len(joined) == len(edges) and joined.count(["hub@example.com"]) == 1
    subtree = ["hub@example.com", *(f"t{i}@example.com" for i in range(50))]
    assert found["h49"] == sorted(["h49@example.com", *subtree])


async def test_a_root_through_a_group_not_read_whole_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = AsyncMock(return_value={})
    monkeypatch.setattr(app.store, "direct_members", read)
    nesting = app.Nesting.of({"g1": ["g2"], "g2": []}, 3)
    walks = app._Walks(ORG, AT, nesting, {"g1": True, "g2": False})
    assert await walks.page() == {"g1": None, "g2": None}
    assert walks.done
    read.assert_not_awaited()


async def test_a_page_stops_once_its_walks_hold_a_pages_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page joins every walk of its window whatever their members, so a
    directory where many groups hold one large group joins and answers tens of millions
    of members in one page, when a walk the page read past is read again, or when a page
    plans again the walks of its window an earlier page planned, so pages that stop after
    a few walks each cost a whole window."""
    edges = {f"h{i}": ["hub"] for i in range(4)} | {"hub": []}
    read = _listed(monkeypatch, edges)
    monkeypatch.setattr(app, "IDENTITY_MEMBERS_MAX", 3)
    walks = app._Walks(ORG, AT, app.Nesting.of(edges, 10), dict.fromkeys(edges, True))
    planned: Counter[Key] = Counter()
    held = Nesting.held

    def counted(nesting: Nesting, key: Key) -> list[Key]:
        planned[key] += 1
        return held(nesting, key)

    monkeypatch.setattr(Nesting, "held", counted)
    pages: list[dict[str, list[str] | None]] = []
    while not walks.done:
        pages.append(await walks.page())
    # The hub's walk holds one member and each holder's two: a page stops at three.
    assert [sorted(p) for p in pages] == [["h0", "hub"], ["h1", "h2"], ["h3"]]
    assert sorted(g for c in read.await_args_list for g in c.args[1]) == sorted(edges)
    assert pages[2]["h3"] == ["h3@example.com", "hub@example.com"]
    assert planned == Counter(walks.order)


async def test_a_turns_end_plans_and_joins_its_walks_off_the_event_loop(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the nesting, the walk order, the cut edges, a page's plan of its walks or
    its joins run on the event loop's thread, which a directory of many nested groups
    blocks for seconds."""
    _listed(monkeypatch, {"g1": ["g2"], "g2": []})
    loop_thread = threading.get_ident()
    on_loop: dict[str, bool] = {}

    def recorded(name: str, run: Any) -> Any:
        def call(*args: Any) -> Any:
            on_loop[name] = on_loop.get(name, False) or threading.get_ident() == loop_thread
            return run(*args)

        return call

    monkeypatch.setattr(app.Nesting, "of", recorded("nesting", app.Nesting.of))
    monkeypatch.setattr(app, "cut_edges", recorded("cut", app.cut_edges))
    monkeypatch.setattr(app, "join_members", recorded("join", app.join_members))
    monkeypatch.setattr(app.Nesting, "held", recorded("held", app.Nesting.held))
    await app.end_turn(SRC, AT, whole=False, prove=_prove)
    assert on_loop == {"nesting": False, "cut": False, "join": False, "held": False}


@pytest.mark.parametrize(
    ("page", "reads"),
    [
        # An earlier page joined the walk past the bound: its holder is not read.
        (1, [["a"], ["b"], ["mid"]]),
        # One page reads the holder's own members before it joins the walk it holds.
        (app.PAGE, [["a", "b", "mid", "top"]]),
    ],
)
async def test_a_group_holding_a_walk_past_the_bound_admits_nobody(
    world: World, monkeypatch: pytest.MonkeyPatch, page: int, reads: list[list[str]]
) -> None:
    """Fails when a group that holds one past the members bound admits anyone, or reads
    its own members once an earlier page found that walk admits nobody."""
    monkeypatch.setattr(app, "PAGE", page)
    monkeypatch.setattr(app, "GROUP_MEMBERS_MAX", 2)
    read = _listed(monkeypatch, {"top": ["mid"], "mid": ["a", "b"], "a": [], "b": []})
    await app.end_turn(SRC, AT, whole=False, prove=_prove)
    assert world.keyed["org-identity"]["mid"] is None
    assert world.keyed["org-identity"]["top"] is None
    assert [sorted(c.args[1]) for c in read.await_args_list] == reads


@pytest.mark.parametrize("bound", [10, 1])
async def test_a_cut_edge_is_counted_once_whatever_its_groups_admit(
    world: World, monkeypatch: pytest.MonkeyPatch, bound: int
) -> None:
    """Two groups that hold each other: the cycle is cut once, not once for each group
    whose walk crosses it, whether or not they admit anyone past the members bound."""
    monkeypatch.setattr(app, "GROUP_MEMBERS_MAX", bound)
    _listed(monkeypatch, {"a": ["b"], "b": ["a"], "c": []})
    ended = await app.end_turn(SRC, AT, whole=False, prove=_prove)
    assert (ended.cycle_cut, ended.depth_cut) == (1, 0)
    assert world.keyed["org-identity"]["a"] == (
        ["a@example.com", "b@example.com"] if bound == 10 else None
    )


@pytest.mark.parametrize(
    "now", [dataclasses.replace(SRC, org_identity=False), dataclasses.replace(SRC, active=False)]
)
async def test_a_write_after_a_clear_or_a_removal_is_refused_by_its_proof(
    world: World, monkeypatch: pytest.MonkeyPatch, now: KnowledgeSource
) -> None:
    """Fails when a page or a turn's end of a source whose row no longer holds the
    designation, or is inactive, inserts anything: a clear or a removal lands under the
    same sources lease, so the write's proof is what refuses it."""
    _listed(monkeypatch, {"g1": []})

    async def prove() -> KnowledgeSource:
        return now

    with pytest.raises(ClaimLostError):
        await app.write_page(
            SRC,
            [_user(ANN)],
            [_group("g1", ANN)],
            AT,
            identity_stream.Written(),
            room=10,
            prove=prove,
        )
    with pytest.raises(ClaimLostError):
        await app.end_turn(SRC, AT, whole=True, prove=prove)
    assert (world.keyed, world.aliases, world.people, world.groups) == ({}, [], [], [])
    assert world.under_lease == {}


async def test_a_turns_end_writes_within_a_pages_members_and_hashes_outside_the_lease(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one write of a turn's end inserts more members than one page of the turn
    sends, hashes its addresses inside the sources lease, or hashes again an address an
    earlier write of the turn's end hashed."""
    monkeypatch.setattr(app, "IDENTITY_MEMBERS_MAX", 2)
    _listed(monkeypatch, {"g1": ["g2"], "g2": [], "g3": []})
    writes: list[dict[str, Any]] = []
    hashed_under: set[int] = set()
    hashed_addresses: list[str] = []

    async def write_keyed(key: Any, groups: Any, read_at: datetime, *, capped: bool) -> int:
        writes.append(dict(groups))
        return len(groups)

    def hashed(org: str, address: str) -> str:
        hashed_under.add(world.lease.held)
        hashed_addresses.append(address)
        return address_hash(org, address)

    monkeypatch.setattr(app.identity_stream, "write_keyed", write_keyed)
    monkeypatch.setattr(app, "address_hash", hashed)
    await app.end_turn(SRC, AT, whole=False, prove=_prove)
    # g1 holds two members, g2 and g3 one each: the first page stops at g1, whose two
    # with g2's one pass the bound, so it writes them apart; g3 is the next page's.
    assert [sorted(w) for w in writes] == [["g1"], ["g2"], ["g3"]]
    assert hashed_under == {0}
    # g2's member is in both writes, and hashed by the first alone.
    assert sorted(hashed_addresses) == [f"{g}@example.com" for g in ("g1", "g2", "g3")]


async def test_a_replace_clears_the_old_source_before_it_sets_the_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replace sets the new source before the old one is cleared, which a
    crash between would leave with two designated, writes either outside its own sources
    lease, or clears the old one for a new source refused for its stream."""
    old = dataclasses.replace(SRC, namespace="old-directory", name="people-old", source_id="s0")
    lease, ran = _Lease(), []

    @asynccontextmanager
    async def designation(org: str) -> AsyncIterator[None]:
        yield

    @asynccontextmanager
    async def sources_lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        async with lease(org, namespace):
            ran.append(("lease", namespace))
            yield

    async def write_option(src: KnowledgeSource, on: bool) -> None:
        ran.append(("option", src.name, on, lease.held))

    async def found(org: str, namespace: str, name: str) -> KnowledgeSource:
        return new

    monkeypatch.setattr(app.machines, "require_fleet", AsyncMock())
    monkeypatch.setattr(app, "get_client", lambda: None)
    monkeypatch.setattr(app, "designation_lease", designation)
    monkeypatch.setattr(app, "_designated", AsyncMock(return_value=[old]))
    monkeypatch.setattr(app.source_ops, "_source_or_404", found)
    monkeypatch.setattr(app.source_ops, "sources_lease", sources_lease)
    monkeypatch.setattr(app, "_write_option", write_option)
    new = SRC
    assert await app.designate(ORG, SRC.namespace, SRC.name) == app.Change(
        SRC, (old,), changed=True
    )
    assert ran == [
        ("lease", "old-directory"),
        ("option", "people-old", False, 1),
        ("lease", "directory"),
        ("option", "people", True, 1),
    ]
    ran.clear()
    new = dataclasses.replace(SRC, identity_stream=False)
    with pytest.raises(ValidationError) as refused:
        await app.designate(ORG, SRC.namespace, SRC.name)
    assert refused.value.extra["reason"] == "identity_stream_off" and ran == []


async def test_a_designation_of_the_designated_source_ends_none_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a designation of the source the org already has designated writes the
    option off on any source, or says it changed the designation: its audit row would not
    tell it from a first designation."""
    lease, ran = _Lease(), []

    @asynccontextmanager
    async def designation(org: str) -> AsyncIterator[None]:
        yield

    @asynccontextmanager
    async def sources_lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        async with lease(org, namespace):
            ran.append(("lease", namespace))
            yield

    async def write_option(src: KnowledgeSource, on: bool) -> None:
        ran.append(("option", src.name, on, lease.held))

    monkeypatch.setattr(app.machines, "require_fleet", AsyncMock())
    monkeypatch.setattr(app, "get_client", lambda: None)
    monkeypatch.setattr(app, "designation_lease", designation)
    monkeypatch.setattr(app, "_designated", AsyncMock(return_value=[SRC]))
    monkeypatch.setattr(app.source_ops, "_source_or_404", AsyncMock(return_value=SRC))
    monkeypatch.setattr(app.source_ops, "sources_lease", sources_lease)
    monkeypatch.setattr(app, "_write_option", write_option)
    assert await app.designate(ORG, SRC.namespace, SRC.name) == app.Change(SRC, (), changed=False)
    # The source's own write, which finds the option on and writes nothing.
    assert ran == [("lease", "directory"), ("option", "people", True, 1)]


async def test_a_designation_records_itself_before_the_option_and_again_on_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the option is written before the source's sync state records the
    designation, so a failed state write leaves a designated source showing an earlier
    designation's last whole turn that a retry, finding the option on, never clears; when a
    retry after a failed option write does not record the designation again at its own
    time; or when a source whose stream was turned off since is designated."""
    stored = {"row": dataclasses.replace(SRC, org_identity=False)}
    ran: list[tuple[str, str]] = []
    retry_at = AT + timedelta(minutes=5)
    clock = iter([AT, retry_at])
    failing = [OSError("the option write did not land")]

    async def fresh(src: KnowledgeSource, op: str) -> KnowledgeSource:
        return stored["row"]

    async def read_state(src: KnowledgeSource) -> dict[str, str]:
        detail = schedule._with_identities(
            {}, schedule.IdentityState(org_turn=schedule.OrgTurn(read_at=AT.isoformat()))
        )
        return {"detail": json.dumps(detail)}

    async def update_state(src: KnowledgeSource, state: Any, detail: dict[str, Any]) -> None:
        turn = schedule.identity_state(detail).org_turn
        assert turn.read_at == ""
        ran.append(("state", turn.designated_at))

    async def insert(row: KnowledgeSource) -> None:
        if failing:
            raise failing.pop()
        ran.append(("option", ""))
        stored["row"] = row

    monkeypatch.setattr(app, "utc_now", lambda: next(clock))
    monkeypatch.setattr(app.source_ops, "fresh_under_lease", fresh)
    monkeypatch.setattr(app.source_ops, "_read_state", read_state)
    monkeypatch.setattr(app.source_ops, "_update_state", update_state)
    monkeypatch.setattr(app.source_store, "insert_assigned_source", insert)
    monkeypatch.setattr(app, "with_options", dataclasses.replace)
    with pytest.raises(OSError):
        await app._write_option(SRC, True)
    assert ran == [("state", AT.isoformat())] and not stored["row"].org_identity
    await app._write_option(SRC, True)
    written = [("state", AT.isoformat()), ("state", retry_at.isoformat()), ("option", "")]
    assert ran == written and stored["row"].org_identity
    # Once the option is on, a call writes nothing.
    await app._write_option(SRC, True)
    assert ran == written
    stored["row"] = dataclasses.replace(SRC, org_identity=False, identity_stream=False)
    with pytest.raises(ValidationError):
        await app._write_option(SRC, True)
    assert ran == written


@pytest.mark.parametrize("designated", [[SRC], []])
async def test_a_clear_writes_the_option_off_then_retires_outside_the_lease(
    monkeypatch: pytest.MonkeyPatch, designated: list[KnowledgeSource]
) -> None:
    """Fails when the retirement runs before the option is off, inside the sources lease,
    or not at all once nothing is designated, which leaves a clear that failed part way
    with no way to finish."""
    lease, ran = _Lease(), []

    @asynccontextmanager
    async def designation(org: str) -> AsyncIterator[None]:
        yield

    async def write_option(src: KnowledgeSource, on: bool) -> None:
        ran.append(("option", on, lease.held))

    async def retire_all(org: str) -> bool:
        ran.append(("retire", org, lease.held))
        return True

    monkeypatch.setattr(app, "designation_lease", designation)
    monkeypatch.setattr(app, "_designated", AsyncMock(return_value=designated))
    monkeypatch.setattr(app.source_ops, "sources_lease", lease)
    monkeypatch.setattr(app, "_write_option", write_option)
    monkeypatch.setattr(app, "_retire_all", retire_all)
    ended = tuple(designated)
    assert await app.clear(ORG) == app.Change(None, ended, changed=bool(ended))
    assert ran == [("option", False, 1)] * len(designated) + [("retire", ORG, 0)]


async def test_an_orgs_failed_retirement_is_counted_and_the_next_org_still_retires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org whose retirement raises stops the pass before the next org's
    removed source is retired, or goes uncounted."""
    removed = [dataclasses.replace(SRC, org=org, active=False) for org in ("acme", "globex")]
    retired: list[str] = []

    async def retire_org(org: str, rows: Any, budget: PassBudget) -> bool:
        if org == "acme":
            raise OSError("the store did not answer")
        retired.append(org)
        return True

    monkeypatch.setattr(
        app.source_store, "retired_org_identity_sources", AsyncMock(return_value=removed)
    )
    monkeypatch.setattr(app, "_retire_org", retire_org)
    started = time.monotonic()
    done = await app.retire_orphaned(
        PassBudget(started, started + 60), worker="knowledge_source_retire", actor="sync"
    )
    assert (done.cut, done.failed) == (False, 1)
    assert retired == ["globex"]


async def test_the_stale_count_reads_every_designated_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a designated source past the first read's bound is never counted, or
    when one designated within its bound, which has had no time for a whole turn, is."""
    sources = [
        KnowledgeSource(org=f"org{i}", namespace="dir", name="people", kind="mcp", source_id=str(i))
        for i in range(5)
    ]
    fresh = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    turns = {
        # org0's last whole turn under the org's key is within its bound; org1 has run none
        # but was designated within it; org2 was designated past it and org3 and org4
        # hold no state.
        "org0": schedule.OrgTurn(read_at=fresh, designated_at=old),
        "org1": schedule.OrgTurn(designated_at=fresh),
        "org2": schedule.OrgTurn(designated_at=old),
    }

    async def designated(*, after: tuple[str, str, str], limit: int) -> list[KnowledgeSource]:
        return [s for s in sources if (s.org, s.namespace, s.name) > after][:limit]

    async def states(keys: Any) -> dict[Any, Any]:
        return {
            key: {
                "detail": json.dumps(
                    schedule._with_identities({}, schedule.IdentityState(org_turn=turns[key[0]]))
                )
            }
            for key in keys
            if key[0] in turns
        }

    monkeypatch.setattr(app, "ORPHANS_MAX", 2)
    monkeypatch.setattr(app.source_store, "designated_sources", designated)
    monkeypatch.setattr(app.source_store, "read_states_across", states)
    monkeypatch.setattr(app, "decode_assigned_source", lambda src: ({}, []))
    monkeypatch.setattr(app, "assigned_bound_s", lambda config: 3600)
    assert await app.stale_sources() == 3


def _alias(
    address: str,
    origin: str = alias_rows.DIRECTORY,
    state: str = alias_rows.VERIFIED,
    proved_at: datetime | None = None,
) -> alias_rows.AliasRow:
    return alias_rows.AliasRow(ORG, "ann", address, origin, state, "ops", proved_at, 1)


def test_a_directory_page_leaves_an_admins_alias_as_the_admin_wrote_it() -> None:
    """Fails when the directory claims an address an admin entered for the person, pending
    or verified, which would later let a directory turn remove the admin's alias."""
    held = [
        _alias("a1@example.com", alias_rows.ADMIN, alias_rows.PENDING),
        _alias("a2@example.com", alias_rows.ADMIN),
        _alias("d1@example.com"),
        _alias("d2@example.com"),
    ]
    wanted = {"ann": {"a1@example.com", "a2@example.com", "d1@example.com", "new@example.com"}}
    claims, removals, confirms = alias_rows.directory_changes(held, wanted, AT)
    assert [c.address for c in claims] == ["new@example.com"]
    assert removals == [("ann", "d2@example.com")]
    assert confirms == [("ann", "d1@example.com")]


def test_a_page_proves_again_each_directory_alias_its_record_lists() -> None:
    """Fails when a page leaves unproved a directory alias its record still lists, which
    the turn's retirement would remove, or proves again one a page of the same turn proved
    already, which takes the alias lease for nothing."""
    naive = AT.replace(tzinfo=None)
    held = [
        _alias("old@example.com", proved_at=naive - timedelta(hours=1)),
        _alias("this-turn@example.com", proved_at=naive),
        _alias("never@example.com"),
    ]
    wanted = {"ann": {a.address for a in held}}
    claims, removals, confirms = alias_rows.directory_changes(held, wanted, AT)
    assert (claims, removals) == ([], [])
    assert confirms == [("ann", "old@example.com"), ("ann", "never@example.com")]
    proved = {"ann": {"this-turn@example.com"}}
    assert alias_rows.directory_changes(held[1:2], proved, AT) == ([], [], [])


async def test_a_page_proves_an_alias_only_while_it_stands_as_the_directorys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page's proof writes over an alias an admin took over or a removal
    landed on since the page read the person's aliases, or proves one at another time than
    its turn's claim."""
    stored = [
        _alias("kept@example.com", proved_at=AT.replace(tzinfo=None) - timedelta(days=1)),
        _alias("admin@example.com", alias_rows.ADMIN, alias_rows.PENDING),
        _alias("gone@example.com", state=alias_rows.REMOVED),
    ]

    async def read_for_check(org: str, addresses: Any, persons: Any) -> Any:
        assert persons == {"ann"}
        return stored, []

    monkeypatch.setattr(alias_rows, "_read_for_check", read_for_check)
    confirms = [("ann", a.address) for a in stored]
    rows, refused = await alias_rows.directory_rows(ORG, [], [], confirms, AT)
    assert [(r.address, r.state, r.proved_at) for r in rows] == [
        ("kept@example.com", alias_rows.VERIFIED, AT.replace(tzinfo=None))
    ]
    assert rows[0].version > stored[0].version and refused == set()


async def test_an_admins_alias_entered_after_the_page_read_stays_the_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an alias an admin enters between the page's read of the person's aliases
    and its alias lease is taken over by the directory: the page claimed the address as
    new, and only the read under the lease finds the admin's `pending` row."""
    wanted = {"ann": {"a1@example.com", "new@example.com"}}
    claims, _, _ = alias_rows.directory_changes([], wanted, AT)
    admin = _alias("a1@example.com", alias_rows.ADMIN, alias_rows.PENDING)
    account = {"owner_email": "ann", "contact_email": ANN, "verified": True, "active": True}

    async def read_for_check(org: str, addresses: Any, persons: Any) -> Any:
        return [admin], [account]

    monkeypatch.setattr(alias_rows, "_read_for_check", read_for_check)
    rows, refused = await alias_rows.directory_rows(ORG, claims, [], [], AT)
    assert [(r.address, r.origin, r.state, r.proved_at) for r in rows] == [
        ("new@example.com", alias_rows.DIRECTORY, alias_rows.VERIFIED, AT.replace(tzinfo=None))
    ]
    assert refused == set()


# -- a group entry of a source that declares the org's evidence ---------------------------

MIRROR = "acl-" + "1" * 24
FRESH = AT - timedelta(minutes=1)


def _row(namespace: str, source_id: str, group: str, *members: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_id": source_id,
        "group": group,
        "members": list(members),
        "read_at": FRESH,
        "deleted": False,
    }


@pytest.fixture
def memberships(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows = [
        # The source's own evidence leaves Ann out; the org's directory lists her.
        _row(MIRROR, "s9", "g-eng", BOB),
        _row(ORG_NAMESPACE, ORG_SOURCE_ID, "g-eng", ANN, BOB),
    ]

    async def group_members(org: str, groups: Any, emails: frozenset[str]) -> Any:
        return answered(
            [r for r in rows if (r["namespace"], r["source_id"], r["group"]) in groups], emails
        )

    by_email = AsyncMock(return_value={"eng@example.com": {"g-eng"}})
    monkeypatch.setattr(source_access.store, "group_members", group_members)
    monkeypatch.setattr(source_access.org_store, "groups_by_email", by_email)
    return rows


async def _admitted(entry: str, evidence: GroupEvidence | None) -> set[str]:
    key = (MIRROR, "s9")
    declared = {key: evidence} if evidence is not None else {}
    rows, asked = await source_access.org_groups(ORG, [(*key, entry)], declared, frozenset({ANN}))
    judged = group_cap.admission(rows, requested=asked, bound_s=lambda _k: 3600, now=AT)
    return set(judged.groups.get(key, {}))


@pytest.mark.parametrize(
    ("entry", "evidence", "admitted"),
    [
        # The source's own rows: Ann is not a member.
        ("g-eng", None, set()),
        # The org's rows, by the directory's stable id.
        ("g-eng", GroupEvidence("org"), {"g-eng"}),
        # By one of the group's addresses, only where the directory is authoritative.
        ("eng@example.com", GroupEvidence("org"), set()),
        ("eng@example.com", GroupEvidence("org", True), {"eng@example.com"}),
        # A display name matches no directory group.
        ("Engineering", GroupEvidence("org", True), set()),
    ],
)
async def test_a_group_entry_reads_the_org_evidence_only_as_its_source_declares(
    memberships: list[dict[str, Any]],
    entry: str,
    evidence: GroupEvidence | None,
    admitted: set[str],
) -> None:
    assert await _admitted(entry, evidence) == admitted


async def test_a_bots_read_finds_the_org_group_under_its_source_and_asks_no_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bot's read of a source declaring `group_evidence: org` does not find
    the directory's group under the source's key, or asks an over-cap row, which names no
    bot."""
    asked: list[Any] = []
    row = _row(ORG_NAMESPACE, ORG_SOURCE_ID, "g-eng", BOB)

    async def group_members(org: str, groups: Any, emails: frozenset[str]) -> Any:
        asked.append(groups)
        return answered([row], emails)

    monkeypatch.setattr(source_access.store, "group_members", group_members)
    key = (MIRROR, "s9")
    rows, _asked = await source_access.org_groups(
        ORG, [(*key, "g-eng")], {key: GroupEvidence("org")}, frozenset(), capped=False
    )
    assert asked == [[(ORG_NAMESPACE, ORG_SOURCE_ID, "g-eng")]]
    assert [(r["namespace"], r["source_id"], r["group"]) for r in rows] == [(*key, "g-eng")]


# -- a user erasure -----------------------------------------------------------------------


@pytest.mark.parametrize("designated", [True, False])
async def test_a_user_erasure_writes_erased_rows_then_waits_then_rewrites(
    monkeypatch: pytest.MonkeyPatch, designated: bool
) -> None:
    """Fails when the rewrite reads before the turns that read the lists before the
    `erased` rows have ended, or when a step waits with no source designated."""
    from server.erasure.app import saga_steps

    ran: list[str] = []

    def step(name: str, answer: Any = 0) -> AsyncMock:
        async def run(*_: Any, **__: Any) -> Any:
            ran.append(name)
            return answer

        return AsyncMock(side_effect=run)

    monkeypatch.setattr(saga_steps, "folded_spellings", AsyncMock(return_value=[ANN, "ann"]))
    monkeypatch.setattr(saga_steps.org_identity, "write_erased", step("erased"))
    monkeypatch.setattr(
        saga_steps.org_identity, "source_of", AsyncMock(return_value=SRC if designated else None)
    )
    monkeypatch.setattr(saga_steps.speaker_documents, "running_turns", step("running", {}))
    monkeypatch.setattr(saga_steps.speaker_documents, "wait_turns_end", step("waited"))
    monkeypatch.setattr(saga_steps.org_identity, "rewrite_members", step("rewritten", 2))
    monkeypatch.setattr(
        saga_steps.ledger_steps, "delete_org_identity_members_by_user", step("deleted", 1)
    )
    assert await saga_steps._step_rewrite_org_identity_members_by_user(ORG, "ann") == 3
    waited = ["running", "waited"] if designated else []
    assert ran == ["erased", *waited, "rewritten", "deleted"]
    assert saga_steps.org_identity.write_erased.await_args.args == (ORG, [ANN])


async def test_a_turn_running_past_the_wait_fails_the_step_before_it_rewrites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import saga_steps
    from server.knowledge.app.speaker_documents import SpeakerTurnsRunning

    rewrite = AsyncMock(return_value=0)
    monkeypatch.setattr(saga_steps, "folded_spellings", AsyncMock(return_value=[ANN]))
    monkeypatch.setattr(saga_steps.org_identity, "write_erased", AsyncMock(return_value=1))
    monkeypatch.setattr(saga_steps.org_identity, "source_of", AsyncMock(return_value=SRC))
    monkeypatch.setattr(
        saga_steps.speaker_documents,
        "running_turns",
        AsyncMock(return_value={"turn": ("holder", AT)}),
    )
    monkeypatch.setattr(
        saga_steps.speaker_documents,
        "wait_turns_end",
        AsyncMock(side_effect=SpeakerTurnsRunning("a turn still runs")),
    )
    monkeypatch.setattr(saga_steps.org_identity, "rewrite_members", rewrite)
    with pytest.raises(SpeakerTurnsRunning):
        await saga_steps._step_rewrite_org_identity_members_by_user(ORG, "ann")
    rewrite.assert_not_awaited()
