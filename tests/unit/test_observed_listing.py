"""The listing pass of an observed source (server/knowledge/app/observed_listing.py) and
its cadence (observed_cadence.py), on a kind fake that lists each person's own items, over
in-memory presenter, listing and set tables.

A defect these fail on: a presenter listed before they are due, or not at once on their
first listing; a person who left or was deactivated whose account still sends a request,
or a failed standing read that changes their row; a failed or empty listing that moves
the presenter's pointer, or retires what they listed; an item stored twice, fetched
through someone who did not list it, or named by a set that was not interned first; a
copy whose set did not change rewritten, or one whose set changed fetched again; a copy
whose revision changed keeping a presenter who lost it while its fetch is given up; an
item one person opens stored without their opt-in; an item a non-enumerating listing
dropped removed while a lookup still opens it; a copy kept once nobody presents; a
presenter who left while their listing was not due still counting toward an item; a stop
raised inside a listing that reaches the pass wrapped, or after which it still writes;
an item one person opens stored by their opt-in while the source does not offer it; a
pass that writes over a present or stop made since it read the row; a waiting presenter
admitted past what the rate lists, or out of the order they presented; a request drawn on
a budget other than the presenter's own connection's, or a listing's requests counted
other than as drawn; a listing no presenter row names left behind, or a current one
deleted; a cadence the rate cannot meet, or one past half the listing bound, taken; a
copy at its listed revision that is not searchable, or is marked to be fetched again,
left unfetched, or a current one fetched or its presenter's account opened; a pass short
of time that reads the same people's standings again; listings that start past their part
of the phase, leaving storing no time to fetch or retire; an item counted stored before its
copy is; a copy written without what its fetch left out, or a turn that does not count
it; the wait of an item no current listing holds kept; a pass that lists while not every
process can erase what it writes; a source's record that leaves the gauges while its own
pass runs, or takes its uncounted requests with it; a record that stays in them once this
process no longer turns its source; an item a collection-wide copy covers stored, or its
stored copy kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.clients import notion as notion_client
from server.clients import upstream_draw
from server.code.app.index import repo_registry
from server.code.app.index.pass_budget import PassBudget
from server.core import instances
from server.core.errors import ValidationError
from server.knowledge.app import connected_accounts, native_write, notion_paths, presenters
from server.knowledge.app import observed_cadence as cadence
from server.knowledge.app import observed_listing as listing
from server.knowledge.app import source_sync as sync
from server.knowledge.app import source_sync_mirror as mirror_turn
from server.knowledge.domain import access_list, failures, observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import ListedItem, NativeDocument
from server.knowledge.domain.kinds.base import SINGLE_PRESENTER_OFFER
from server.knowledge.store import presenters as store
from server.knowledge.store import sources as source_store
from server.observability import metrics, metrics_gauges
from server.settings import settings
from server.workers import leader, pass_context
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

# The sync's own item step, before a fixture fakes it.
_SYNC_ITEM = sync.sync_item
ORG = "acme"
SID = "5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e"
MIRROR = "acl-0123456789abcdef01234567"
A, B, C = "a@example.com", "b@example.com", "c@example.com"
WIKI = domain.KnowledgeSource(
    org=ORG,
    namespace="support",
    name="team-wiki",
    kind="notion",
    source_id=SID,
    access=domain.OBSERVED_ACCESS,
    mirror=MIRROR,
)
EDITED = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _page(n: int) -> str:
    return f"https://www.example.com/page-{n:032x}"


def _item_id(address: str) -> str:
    return address.rsplit("-", 1)[1]


# The draw scope a presenter's requests run in, as the pass opened it.
_DRAWING: ContextVar[SimpleNamespace] = ContextVar("drawing")


def _drawn() -> None:
    """One request drawn in the open scope, as every upstream call draws one."""
    _DRAWING.get().drawn += 1


@dataclasses.dataclass
class Kind:
    """The kind fake: what each person's own account opens, and what it answered. A
    fetch's error reads as the page store's does."""

    opens: dict[str, list[ListedItem]] = dataclasses.field(default_factory=dict)
    complete_enumeration: bool = True
    page_size: int = 100
    documented: Any = notion_client.DOCUMENTED
    failing: set[str] = dataclasses.field(default_factory=set)
    lookups: dict[str, bool] = dataclasses.field(default_factory=dict)
    lookup_fails: bool = False
    private: dict[str, bool | None] = dataclasses.field(default_factory=dict)
    # What a fetch of an address raises, and what its composition left out.
    fetch_raises: dict[str, Exception] = dataclasses.field(default_factory=dict)
    left_out: dict[str, dict[str, int]] = dataclasses.field(default_factory=dict)
    # Each request by person: ("list" | "lookup" | "fetch", address).
    calls: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)

    async def _items(self, person: str) -> AsyncIterator[ListedItem]:
        self.calls.append((person, "list", ""))
        _drawn()
        if person in self.failing:
            raise RuntimeError("the listing failed")
        for item in self.opens.get(person, []):
            yield item

    def list_for(self, presenter_conn: Any) -> AsyncIterator[ListedItem]:
        return self._items(presenter_conn.person)

    async def lookup(self, presenter_conn: Any, address: str) -> bool:
        self.calls.append((presenter_conn.person, "lookup", address))
        _drawn()
        if self.lookup_fails:
            raise RuntimeError("the lookup failed")
        return self.lookups.get(address, False)

    def private_to_one(self, item: ListedItem) -> bool | None:
        return self.private.get(item.address)

    async def fetch(self, presenter_conn: Any, address: str) -> observed.Fetched:
        self.calls.append((presenter_conn.person, "fetch", address))
        _drawn()
        if address in self.fetch_raises:
            raise self.fetch_raises[address]
        doc = NativeDocument(
            source_uri=address,
            item_id=_item_id(address),
            title="Page",
            text="text",
            link=address,
            tags=(),
            revision=EDITED.isoformat(),
            ingested_format="markdown",
            modified_at=EDITED,
            created_at=None,
            author="",
            author_kind="person",
            status="current",
            item_type="page",
            turn_map=None,
            access=None,
            counts={},
        )
        return observed.Fetched(doc, self.left_out.get(address, {}))

    failure_of = staticmethod(notion_paths.PageStoreListing.failure_of)
    refetch = staticmethod(notion_paths.PageStoreListing.refetch)

    def item_id(self, address: str) -> str | None:
        return _item_id(address)

    def requested(self, person: str) -> list[tuple[str, str]]:
        return [(what, address) for who, what, address in self.calls if who == person]


@dataclasses.dataclass
class World:
    """The tables the pass reads and writes, and what it did."""

    kind: Kind = dataclasses.field(default_factory=Kind)
    rows: dict[str, store.PresenterRow] = dataclasses.field(default_factory=dict)
    listing: list[store.ListingRow] = dataclasses.field(default_factory=list)
    sets: dict[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)
    copies: list[dict[str, str]] = dataclasses.field(default_factory=list)
    # Who still presents: True, False (left), or None (the read failed).
    standing: dict[str, bool | None] = dataclasses.field(default_factory=dict)
    # The order the pass interned sets, rewrote lists and wrote copies in.
    events: list[tuple[str, Any]] = dataclasses.field(default_factory=list)
    retired_with: list[dict[str, str]] = dataclasses.field(default_factory=list)
    draws: list[str] = dataclasses.field(default_factory=list)
    # A present or stop the person makes while the pass runs, by person.
    meanwhile: dict[str, store.PresenterRow] = dataclasses.field(default_factory=dict)
    reads: int = 0
    # Each delete of superseded listings: the time it was given, and the pointers it saw.
    deletes: list[tuple[datetime, dict[str, str]]] = dataclasses.field(default_factory=list)
    # Each item the pass handed the sync: its address, its prior copy's id, its revision.
    synced: list[tuple[str, str | None, str]] = dataclasses.field(default_factory=list)
    # The presenters whose account the pass opened.
    opened: list[str] = dataclasses.field(default_factory=list)
    # The metadata each copy was written with, by address.
    metadata: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)


def _row(person: str, **kw: Any) -> store.PresenterRow:
    row = store.presenter_row(
        ORG,
        "support",
        SID,
        person,
        connection_id=f"conn-{person[0]}",
        consented_at=datetime(2026, 12, 1, tzinfo=UTC),
        notice_version=observed.NOTICE_VERSION,
        version=5,
    )
    return dataclasses.replace(row, **kw)


def _complete(person: str, pass_id: str, ago: timedelta, **kw: Any) -> store.PresenterRow:
    return _row(
        person,
        first_listing_state="complete",
        complete_pass=pass_id,
        last_complete_listing_at=datetime.now(UTC) - ago,
        **kw,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    _edges(w, monkeypatch)
    _tables(w, monkeypatch)
    return w


def _tables(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The presenter, listing and set tables, in memory."""

    async def _source_rows(org: str, source_id: str, **_: Any) -> list[store.PresenterRow]:
        w.reads += 1
        if w.reads > 1 and w.meanwhile:
            w.rows |= w.meanwhile
            w.meanwhile = {}
        return [w.rows[p] for p in sorted(w.rows)]

    async def _write(rows: list[store.PresenterRow], **_: Any) -> None:
        for r in rows:
            w.rows[r.person] = r

    async def _write_listing(rows: list[store.ListingRow], **_: Any) -> None:
        w.listing.extend(rows)

    async def _current(org: str, source_id: str, **_: Any) -> list[observed.ListedAddress]:
        # Each presenting person's `complete_pass`, read with the rows the pass wrote.
        current = {
            r.person: r.complete_pass
            for r in w.rows.values()
            if r.state == observed.PresenterState.PRESENTING and r.complete_pass
        }
        held = [r for r in w.listing if current.get(r.presenter) == r.pass_id]
        out = []
        for address in sorted({r.address for r in held}):
            rows = [r for r in held if r.address == address]
            edits = [r.edited_at for r in rows if r.edited_at is not None]
            members = tuple(sorted({r.presenter for r in rows}))
            out.append(
                observed.ListedAddress(
                    address,
                    members,
                    observed.presenter_set_id(members),
                    max(edits) if edits else None,
                    min(rows, key=lambda r: (r.listed_at, r.presenter)).presenter,
                )
            )
        return out

    async def _delete_superseded(org: str, source_id: str, *, before: datetime) -> int:
        # Every listing begun before `before` that no presenting or waiting row names.
        kept = {
            r.person: r.complete_pass
            for r in w.rows.values()
            if observed.joined(r.state) and r.complete_pass
        }
        w.deletes.append((before, dict(kept)))
        gone = {
            r.pass_id
            for r in w.listing
            if r.listed_at < before and kept.get(r.presenter) != r.pass_id
        }
        w.listing = [r for r in w.listing if r.pass_id not in gone]
        return len(gone)

    async def _tally(
        org: str, source_id: str, *, fresh_from: datetime, now: datetime, besides: str = ""
    ) -> store.Tally:
        rows = [r for r in w.rows.values() if r.person != besides]
        presenting = [r for r in rows if r.state == observed.PresenterState.PRESENTING]
        waiting = [r for r in rows if r.state == observed.PresenterState.WAITING]
        return store.Tally(
            presenting=len(presenting),
            waiting=len(waiting),
            fresh=sum(
                bool(r.complete_pass) and fresh_from <= r.last_complete_listing_at <= now
                for r in presenting
            ),
            in_progress=sum(not r.complete_pass for r in presenting),
            listing_requests=max(
                (r.listing_requests for r in rows if observed.joined(r.state)), default=0
            ),
            waiting_since=min((r.consented_at for r in waiting), default=None),
        )

    async def _dropped(
        org: str,
        source_id: str,
        presenter: str,
        *,
        before: str,
        now: str,
        after: str = "",
        limit: int,
    ) -> list[str]:
        def of(pass_id: str) -> set[str]:
            return {
                r.address for r in w.listing if r.presenter == presenter and r.pass_id == pass_id
            }

        return sorted(a for a in of(before) - of(now) if a > after)[:limit]

    async def _known(org: str, mirror: str, ids: Any) -> set[str]:
        return {i for i in ids if i in w.sets}

    async def _write_sets(org: str, mirror: str, sets: Mapping[str, Any], *, at: Any) -> None:
        for set_id, members in sets.items():
            w.events.append(("set", set_id))
            w.sets[set_id] = tuple(sorted(members))

    monkeypatch.setattr(store, "source_rows", _source_rows)
    monkeypatch.setattr(store, "write", _write)
    monkeypatch.setattr(store, "write_listing", _write_listing)
    monkeypatch.setattr(store, "current_addresses", _current)
    monkeypatch.setattr(store, "dropped_addresses", _dropped)
    monkeypatch.setattr(store, "delete_superseded", _delete_superseded)
    monkeypatch.setattr(store, "tally", _tally)
    monkeypatch.setattr(store, "known_sets", _known)
    monkeypatch.setattr(store, "write_sets", _write_sets)


def _edges(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything the pass reaches but its own tables: the kind fake, the copies and
    their lists, the standings, the accounts and the draw scope."""
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", 600)
    monkeypatch.setattr(cadence, "adapter_for", lambda src: w.kind)

    async def _copies(src: Any, turn: sync.TurnResult, **_: Any) -> dict[str, dict[str, str]]:
        # Every copy, and the searchable ones by item id.
        turn.copies = list(w.copies)
        return {c["file_id"]: c for c in w.copies if c.get("searchable", "1")}

    async def _require_current(src: Any) -> None:
        return None

    @contextlib.asynccontextmanager
    async def _lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        yield

    async def _still(src: Any, row: store.PresenterRow) -> bool | None:
        return w.standing.get(row.person, True)

    async def _access(src: Any, person: str, connection_id: str, **_: Any) -> Any:
        w.opened.append(person)
        return SimpleNamespace(person=person)

    async def _refresh(src: Any, copies: Any, list_of: Any, behind: Any = None) -> set[Any]:
        # Each copy brought to its list, one behind its item to what both lists admit.
        for c in copies:
            target = list_of(c)
            if behind is not None and behind(c):
                target = access_list.common(access_list.from_json(c["access_json"]), target)
            w.events.append(("list", (c["source_uri"], target)))
        return set()

    async def _sync_item(
        src: Any,
        f: Any,
        uri: str,
        prior: Any,
        run: Any,
        turn: Any,
        fetch_and_write: Any,
        before_fetch: Any = None,
        *,
        refetch: bool = False,
        **_: Any,
    ) -> bool:
        # As the sync's own: a current copy is skipped unless the kind reads it again
        # (`unchanged_copy`, the sync's own test); the kind's check before the fetch may
        # settle an item; no fetch once the pass's bound is spent, each one taking one; a
        # written item is the turn's.
        w.synced.append((uri, prior and prior["file_id"], str(f["modifiedTime"])))
        if sync.unchanged_copy(prior, str(f["modifiedTime"]), uri, refetch=refetch):
            turn.unchanged += 1
            return True
        if before_fetch is not None and (settled := await before_fetch()):
            return settled != "stop"
        if sync._fetches_stopped(run, turn):
            return False
        run.left -= 1
        outcome = await fetch_and_write()
        if outcome == "written":
            turn.addresses_touched.add(uri)
        return outcome != "stop"

    async def _write_native(
        src: Any, doc: NativeDocument, *, extra_metadata: dict[str, Any], **_: Any
    ) -> str:
        w.events.append(("copy", (doc.source_uri, doc.access)))
        w.metadata[doc.source_uri] = extra_metadata
        return "written"

    async def _retire(src: Any, listed: dict[str, str], gone: Any, run: Any, turn: Any) -> set[str]:
        w.retired_with.append(dict(listed))
        return set()

    @contextlib.contextmanager
    def _scope(org: str, cls: Any, *, credential_id: str, **_: Any) -> Iterator[Any]:
        w.draws.append(credential_id)
        drawing = SimpleNamespace(drawn=0)
        token = _DRAWING.set(drawing)
        try:
            yield drawing
        finally:
            _DRAWING.reset(token)

    monkeypatch.setattr(sync, "stored_copies_with_room", _copies)
    monkeypatch.setattr(sync, "require_current", _require_current)
    monkeypatch.setattr(sync, "sync_item", _sync_item)
    monkeypatch.setattr(sync, "retire_absent", _retire)
    monkeypatch.setattr(listing, "sources_lease", _lease)
    monkeypatch.setattr(presenters, "still_presents", _still)
    monkeypatch.setattr(connected_accounts, "presenter_access", _access)
    monkeypatch.setattr(mirror_turn, "refresh_lists", _refresh)
    monkeypatch.setattr(native_write, "write_native", _write_native)
    monkeypatch.setattr(upstream_draw, "scope", _scope)


def _pass(
    w: World,
    *,
    left: int = 1000,
    run: sync.Pass | None = None,
    standings_from: int = 0,
    cover: Any = None,
) -> sync.TurnResult:
    """One pass over `w`, with `left` of the pass's document bound and `cover` deciding
    what a collection-wide copy covers."""
    result = sync.TurnResult()
    result.full = True
    started = time.monotonic()
    run = run or sync.Pass(budget=PassBudget(started, started + 600), left=left)
    asyncio.run(listing.run_pass(WIKI, run, result, standings_from=standings_from, cover=cover))
    return result


def _in_mirror(monkeypatch: pytest.MonkeyPatch, detail: dict[str, Any]) -> dict[str, bool]:
    """The namespace's mirror, MIRROR, holding the source's sync state `detail` as it
    stands at each turn's start; answers whether every live process runs the listing
    migration, which a test may change."""
    from server.knowledge.app import mirrors

    fleet = {"at": True}

    async def _ensure(org: str, namespace: str, **_: Any) -> str:
        return MIRROR

    async def _state(src: Any, mirror: str) -> dict[str, str]:
        return {"detail": json.dumps(detail), "state_value": ""}

    @contextlib.asynccontextmanager
    async def _charged(*_: Any, **__: Any) -> AsyncIterator[None]:
        yield

    async def _fleet_at(migration: int) -> bool:
        assert migration == observed.LISTING_MIGRATION
        return fleet["at"]

    monkeypatch.setattr(mirrors, "ensure_mirror", _ensure)
    monkeypatch.setattr(sync, "mirror_state", _state)
    monkeypatch.setattr(mirror_turn, "charged_to_mirror", _charged)
    monkeypatch.setattr(instances, "fleet_at_cached", _fleet_at)
    return fleet


def _set_of(*people: str) -> access_list.AccessList:
    return access_list.AccessList(presenters=observed.presenter_set_id(people))


def _copy(
    n: int,
    revision: datetime = EDITED,
    presenters: tuple[str, ...] = (A,),
    read_after: timedelta = timedelta(days=1),
) -> dict[str, str]:
    """A stored copy of page `n`, read `read_after` its revision: by default long after,
    so it holds every edit of that revision."""
    return {
        "file_id": f"{n:032x}",
        "source_uri": domain.mirror_uri(_page(n), SID),
        "source_revision": revision.isoformat(),
        "access_json": access_list.to_json(_set_of(*presenters)),
        "read_at": (revision + read_after).isoformat(),
    }


def test_a_first_listing_runs_at_once_and_each_item_is_stored_once_with_its_set(
    world: World,
) -> None:
    world.rows = {A: _row(A), B: _row(B)}
    world.kind.opens = {
        A: [ListedItem(_page(1), EDITED), ListedItem(_page(2), EDITED)],
        B: [ListedItem(_page(2), EDITED)],
    }
    result = _pass(world)
    a, b = world.rows[A], world.rows[B]
    assert a.complete_pass and b.complete_pass and a.complete_pass != b.complete_pass
    assert (a.first_listing_state, b.first_listing_state) == ("complete", "complete")
    # Page 1 only A opens, and A did not opt in: held back. Page 2 is stored once, with
    # the set of both, interned before the copy names it, and fetched through one of them.
    both = observed.presenter_set_id([A, B])
    assert world.events == [
        ("set", both),
        ("copy", (domain.mirror_uri(_page(2), SID), _set_of(A, B))),
    ]
    assert world.sets[both] == (A, B)
    fetched = [(who, address) for who, what, address in world.kind.calls if what == "fetch"]
    assert fetched == [(fetched[0][0], _page(2))] and fetched[0][0] in (A, B)
    assert (a.readable_count, a.held_back_count) == (1, 1)
    assert (b.readable_count, b.held_back_count) == (1, 0)
    assert result.documents_seen == 2
    assert result.kind_state[listing.KIND_STATE]["listed"] == 2


def test_an_item_one_presenter_opens_is_stored_once_they_opt_in(world: World) -> None:
    world.rows = {A: _row(A, single_presenter_opt_in=True)}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    world.kind.private = {}
    _pass(world)
    assert world.events[-1] == ("copy", (domain.mirror_uri(_page(1), SID), _set_of(A)))
    # One the kind reports private to one person is held back whoever else lists it.
    world.rows = {A: _row(A), B: _row(B)}
    world.kind.opens = {A: [ListedItem(_page(3), EDITED)], B: [ListedItem(_page(3), EDITED)]}
    world.kind.private = {_page(3): True}
    world.events = []
    _pass(world)
    assert world.events == []


def test_an_unchanged_copy_has_its_list_rewritten_only_when_its_set_changed(
    world: World,
) -> None:
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1)),
        B: _complete(B, "old-b", timedelta(hours=1)),
    }
    world.copies = [_copy(1, presenters=(A,)), _copy(2, presenters=(A, B))]
    world.kind.opens = {
        A: [ListedItem(_page(1), EDITED), ListedItem(_page(2), EDITED)],
        B: [ListedItem(_page(1), EDITED), ListedItem(_page(2), EDITED)],
    }
    _pass(world)
    # Neither revision changed: no fetch, and each copy is brought to its set, which the
    # list rewrite compares with the one stored.
    assert [c for c in world.kind.calls if c[1] == "fetch"] == []
    lists = [e for e in world.events if e[0] == "list"]
    assert lists == [
        ("list", (domain.mirror_uri(_page(1), SID), _set_of(A, B))),
        ("list", (domain.mirror_uri(_page(2), SID), _set_of(A, B))),
    ]
    # Both copies are still listed: none is retired.
    assert world.retired_with == [{f"{1:032x}": lists[0][1][0], f"{2:032x}": lists[1][1][0]}]


def test_a_new_revision_is_fetched_through_the_presenter_who_listed_it_first(
    world: World,
) -> None:
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1)),
        B: _complete(B, "old-b", timedelta(hours=1)),
    }
    world.copies = [_copy(1, presenters=(A, B))]
    later = EDITED + timedelta(days=1)
    world.kind.opens = {A: [ListedItem(_page(1), later)], B: [ListedItem(_page(1), later)]}
    _pass(world)
    fetches = [(who, address) for who, what, address in world.kind.calls if what == "fetch"]
    first = min(
        (r for r in world.listing if r.address == _page(1)), key=lambda r: r.listed_at
    ).presenter
    assert fetches == [(first, _page(1))]
    assert world.events[-1] == ("copy", (domain.mirror_uri(_page(1), SID), _set_of(A, B)))


def test_a_changed_revision_whose_fetch_is_given_up_keeps_no_presenter_who_lost_it(
    world: World,
) -> None:
    """C stops listing page 1 while A and B list a new revision of it, too large to
    store: the old copy stays, read by nobody, until a fetch writes the new set. A copy
    whose revision changed but whose set did not keeps its set."""
    world.rows = {
        p: _complete(p, f"old-{p[0]}", timedelta(hours=1), single_presenter_opt_in=True)
        for p in (A, B, C)
    }
    world.copies = [_copy(1, presenters=(A, B, C)), _copy(2, presenters=(A, B))]
    later = EDITED + timedelta(days=1)
    world.kind.opens = {
        A: [ListedItem(_page(1), later), ListedItem(_page(2), later)],
        B: [ListedItem(_page(1), later), ListedItem(_page(2), later)],
        C: [ListedItem(_page(3), EDITED)],
    }
    world.kind.fetch_raises = {
        _page(1): notion_client.TooLarge("too large"),
        _page(2): notion_client.TooLarge("too large"),
    }
    result = _pass(world)
    lists = dict(e[1] for e in world.events if e[0] == "list")
    assert lists[domain.mirror_uri(_page(1), SID)] == access_list.AccessList()
    assert not access_list.allows(
        lists[domain.mirror_uri(_page(1), SID)], subject=A, emails=frozenset({A})
    )
    assert lists[domain.mirror_uri(_page(2), SID)] == _set_of(A, B)
    assert [e for e in world.events if e[0] == "copy"] == [
        ("copy", (domain.mirror_uri(_page(3), SID), _set_of(C)))
    ]
    assert result.reasons == {"too_large": 2}


def _uri(n: int) -> str:
    return domain.mirror_uri(_page(n), SID)


def test_every_list_is_written_before_any_fetch_and_whatever_the_bound_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's document bound holds one fetch of two: the sets are interned a step at
    a time and every stored copy is brought to its list before that fetch, one whose item
    only an opted-out presenter lists, or nobody does, to unread. The counts are written
    all the same, an item the bound left unfetched counted neither stored nor held back,
    and nothing is retired, since not every fetch ran."""
    monkeypatch.setattr(listing, "SETS_PER_STEP", 1)
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1), single_presenter_opt_in=True),
        B: _complete(B, "old-b", timedelta(hours=1)),
        C: _complete(C, "old-c", timedelta(hours=1)),
    }
    later = EDITED + timedelta(days=1)
    world.kind.opens = {
        A: [ListedItem(_page(1), later), ListedItem(_page(2), EDITED)],
        B: [ListedItem(_page(1), later), ListedItem(_page(5), EDITED)],
        C: [ListedItem(_page(3), EDITED), ListedItem(_page(5), EDITED)],
    }
    world.copies = [
        _copy(1, presenters=(A, B)),  # a new revision: fetched first
        _copy(2, presenters=(A, B)),  # now A's alone, who opted in
        _copy(3, presenters=(B, C)),  # now C's alone, who did not: held back
        _copy(4, presenters=(A,)),  # nobody lists it
    ]
    result = _pass(world, left=1)
    assert [e[0] for e in world.events] == ["set"] * 3 + ["list"] * 4 + ["copy"]
    assert dict(e[1] for e in world.events if e[0] == "list") == {
        _uri(1): _set_of(A, B),
        _uri(2): _set_of(A),
        _uri(3): access_list.UNREAD,
        _uri(4): access_list.UNREAD,
    }
    # Page 5, new, waits for a later pass: the bound refused its fetch.
    fetched = [address for _, what, address in world.kind.calls if what == "fetch"]
    assert fetched == [_page(1)] and result.cut
    assert world.retired_with == []
    counted = {p: (world.rows[p].readable_count, world.rows[p].held_back_count) for p in (A, B, C)}
    assert counted == {A: (2, 0), B: (1, 0), C: (0, 1)}


def test_a_copy_at_its_listed_revision_is_fetched_again_when_not_searchable_or_marked(
    world: World,
) -> None:
    """Every listed item goes through the sync's own item step with its searchable copy:
    one whose write was cut between its row and its chunks, or one a narrowed strip rule
    marked, is fetched again at the same revision; a current one is not, and no account
    is opened for it. A copy at its revision takes its set at once."""
    world.rows = {
        A: _complete(A, "old-a", timedelta(minutes=5), single_presenter_opt_in=True),
        B: _complete(B, "old-b", timedelta(minutes=5)),
    }
    world.listing = [
        store.ListingRow(ORG, "support", SID, person, f"old-{person[0]}", _page(n), EDITED, EDITED)
        for person, pages in ((A, (1, 2, 3)), (B, (1,)))
        for n in pages
    ]
    world.copies = [
        _copy(1, presenters=(A,)),
        {**_copy(2), "searchable": ""},
        {**_copy(3), "boilerplate_refetch": "1"},
    ]
    result = _pass(world)
    fetched = [address for _, what, address in world.kind.calls if what == "fetch"]
    assert fetched == [_page(2), _page(3)] and world.opened == [A]
    # A copy's own stamp is the revision it is synced at while the listing gives the same
    # edit; the unsearchable one has no searchable copy, so it is synced as a new item.
    assert world.synced == [
        (_uri(1), f"{1:032x}", EDITED.isoformat()),
        (_uri(2), None, sync.stamp_of(EDITED)),
        (_uri(3), f"{3:032x}", EDITED.isoformat()),
    ]
    assert result.unchanged == 1
    assert dict(e[1] for e in world.events if e[0] == "list")[_uri(1)] == _set_of(A, B)
    assert (world.rows[A].readable_count, world.rows[B].readable_count) == (3, 1)


def test_a_current_copy_is_settled_by_the_sync_s_item_step_with_no_fetch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync's own item step, unfaked, for a copy at its listed revision: its links,
    behind its text, are queued to be derived again, its wait is dropped, and nothing is
    fetched or opened."""
    monkeypatch.setattr(sync, "sync_item", _SYNC_ITEM)
    world.rows = {A: _complete(A, "old-a", timedelta(minutes=5), single_presenter_opt_in=True)}
    world.listing = [store.ListingRow(ORG, "support", SID, A, "old-a", _page(1), EDITED, EDITED)]
    world.copies = [{**_copy(1), "links_behind": "1"}]
    result = sync.TurnResult()
    result.full = True
    result.waits = {f"{1:032x}": [EDITED.isoformat(), 1, "http_500"]}
    started = time.monotonic()
    run = sync.Pass(budget=PassBudget(started, started + 600), left=1000)
    asyncio.run(listing.run_pass(WIKI, run, result))
    assert result.links_behind == [_uri(1)] and result.waits == {}
    assert result.unchanged == 1 and world.kind.calls == [] and world.opened == []
    assert world.retired_with == [{f"{1:032x}": _uri(1)}]


def test_a_copy_read_too_soon_after_its_revision_is_fetched_again(world: World) -> None:
    """Fails when a copy read within the page store's settle margin of its stamp is taken
    as current: the stamp is coarser than the store's edits, so a later edit can share
    it. A copy read 30 s after its stamp is fetched again at that revision; one read
    120 s after is not."""
    world.rows = {A: _complete(A, "old-a", timedelta(minutes=5), single_presenter_opt_in=True)}
    world.listing = [
        store.ListingRow(ORG, "support", SID, A, "old-a", _page(n), EDITED, EDITED) for n in (1, 2)
    ]
    world.copies = [
        _copy(1, read_after=timedelta(seconds=30)),
        _copy(2, read_after=timedelta(seconds=120)),
    ]
    result = _pass(world)
    assert world.kind.requested(A) == [("fetch", _page(1))] and result.unchanged == 1


def test_a_pass_with_no_room_for_a_fetch_opens_no_account(world: World) -> None:
    """Fails when a pass whose document bound is spent opens the first lister's account,
    a refresh of their credential and their standing's reads, for an item it then does
    not fetch: an observed turn starts past the bound."""
    world.rows = {A: _complete(A, "old-a", timedelta(minutes=5), single_presenter_opt_in=True)}
    world.listing = [store.ListingRow(ORG, "support", SID, A, "old-a", _page(1), EDITED, EDITED)]
    result = _pass(world, left=0)
    assert world.opened == [] and world.kind.calls == [] and result.cut


def test_a_given_up_item_is_not_fetched_again_at_its_revision_by_the_next_turn(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every turn is a full listing: each one after a complete full listing
    gives every given-up item one more try (`sync.start_waits`), so a page given up for
    its size is fetched again every pass, each fetch spending one of the pass's document
    bound. Turns through the real `start_waits` and item step, the sync state written
    between them as a turn's end writes it: the first, a full listing, gives the page up,
    and the next, before the full interval, leaves it unfetched. A full sync request
    still tries it again."""
    monkeypatch.setattr(sync, "sync_item", _SYNC_ITEM)

    async def _free(src: Any, uri: str) -> bool:
        return True  # no other writer holds the address, no exclusion names it

    monkeypatch.setattr(sync, "_may_write", _free)
    detail: dict[str, Any] = {}
    _in_mirror(monkeypatch, detail)
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1), single_presenter_opt_in=True)}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED + timedelta(days=1))]}
    world.kind.fetch_raises = {_page(1): notion_client.TooLarge("too large")}
    world.copies = [_copy(1)]
    unhomed = dataclasses.replace(WIKI, mirror="")

    def one_turn(asked: dict[str, Any] | None = None) -> sync.TurnResult:
        started = time.monotonic()
        run = sync.Pass(budget=PassBudget(started, started + 600), left=1000)
        state = {"detail": json.dumps(asked or {})}
        result = asyncio.run(listing.turn(unhomed, state, run))
        now = datetime.now(UTC).isoformat()
        sync._record_turn(detail, result, now, transcribing=False)
        if result.complete and result.full:
            detail["full_listed_at"] = now  # as the mirror row records it
        return result

    first, second = one_turn(), one_turn()
    assert world.kind.requested(A) == [("list", ""), ("fetch", _page(1))]
    assert first.reasons == second.reasons == {"too_large": 1}
    assert first.full and not second.full
    one_turn({"full": True, "requested_at": datetime.now(UTC).isoformat()})
    assert world.kind.requested(A)[2:] == [("fetch", _page(1))]


def test_the_other_standings_are_read_once_the_pointers_are_written_and_while_time_lasts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A presenter whose listing was not due has their standing read only after the
    listings' pointers are written, and none is read once the pass is out of time: those
    are read at a later pass."""
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1)),
        B: _complete(B, "old-b", timedelta(minutes=5)),
        C: _complete(C, "old-c", timedelta(minutes=5)),
    }
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    started = time.monotonic()
    run = sync.Pass(budget=PassBudget(started, started + 600), left=1000)
    read: list[tuple[str, str]] = []

    async def _still(src: Any, row: store.PresenterRow) -> bool | None:
        if row.person == A:
            return True
        read.append((row.person, world.rows[A].complete_pass))
        run.budget.stop_after = started  # out of time once this one is read
        return False

    monkeypatch.setattr(presenters, "still_presents", _still)
    monkeypatch.setattr(listing, "STANDINGS_AT_ONCE", 1)
    # The listing part is the pass's whole budget here, which `_still` runs out.
    monkeypatch.setattr(listing, "_listing_part", lambda run: run.budget)
    _pass(world, run=run)
    assert read == [(B, world.rows[A].complete_pass)] and read[0][1] != "old-a"
    assert (world.rows[B].state, world.rows[C].state) == ("stopped", "presenting")


def test_a_pass_short_of_time_reads_the_next_people_s_standings(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every pass short of time reads the same people first: each starts where
    the last stopped, kept in the turn's counts as a place, never a person, and goes round."""
    world.rows = {p: _complete(p, f"old-{p[0]}", timedelta(minutes=5)) for p in (A, B, C)}
    read: list[str] = []
    runs: list[sync.Pass] = []

    async def _still(src: Any, row: store.PresenterRow) -> bool | None:
        read.append(row.person)
        runs[-1].budget.stop_after = runs[-1].budget.started  # out of time after one
        return True

    monkeypatch.setattr(presenters, "still_presents", _still)
    monkeypatch.setattr(listing, "STANDINGS_AT_ONCE", 1)
    monkeypatch.setattr(listing, "_listing_part", lambda run: run.budget)
    at, places = 0, []
    for _ in range(4):
        started = time.monotonic()
        runs.append(sync.Pass(budget=PassBudget(started, started + 600), left=1000))
        counts = _pass(world, run=runs[-1], standings_from=at).kind_state[listing.KIND_STATE]
        at = listing._standings_from({listing.KIND_STATE: counts})
        places.append(at)
    assert read == [A, B, C, A] and places == [1, 2, 0, 1]
    assert listing._standings_from({listing.KIND_STATE: {listing.STANDINGS_FROM: "b"}}) == 0
    assert listing._standings_from({}) == 0


def test_listings_that_spend_their_part_leave_the_rest_of_the_phase_to_storing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the listings start until the phase's end: at the load the rate admits
    they fill the part they start in, and storing what they listed, whose fetches stop at
    the phase's end, must still fetch and retire in the rest. A's listing spends that
    part: B, due too, is listed at a later pass and their last listing stands, A's new
    revision is fetched, and the copy no current listing holds is retired."""
    world.rows = {
        p: _complete(p, f"old-{p[0]}", timedelta(hours=1), single_presenter_opt_in=True)
        for p in (A, B)
    }
    world.listing = [store.ListingRow(ORG, "support", SID, B, "old-b", _page(2), EDITED, EDITED)]
    later = EDITED + timedelta(days=1)
    world.kind.opens = {A: [ListedItem(_page(1), later)], B: [ListedItem(_page(2), EDITED)]}
    world.copies = [_copy(1), _copy(2, presenters=(B,)), _copy(3)]
    run_list = listing._list

    async def _list(p: Any, *args: Any) -> int:
        items = await run_list(p, *args)
        p.listing.stop_after = p.listing.started  # the listing part is spent
        return items

    monkeypatch.setattr(listing, "_list", _list)
    monkeypatch.setattr(observed, "LISTINGS_AT_ONCE", 1)
    result = _pass(world)
    assert world.kind.requested(B) == [] and world.rows[B].complete_pass == "old-b"
    assert [c for c in world.kind.calls if c[1] == "fetch"] == [(A, "fetch", _page(1))]
    assert world.retired_with == [{f"{n:032x}": _uri(n) for n in (1, 2)}]
    assert not result.cut
    # The part is the first LISTING_PHASE_SHARE of what is left of the phase.
    started = time.monotonic()
    part = listing._listing_part(sync.Pass(budget=PassBudget(started, started + 600), left=1))
    assert part.seconds == pytest.approx(600 * observed.LISTING_PHASE_SHARE, abs=1)


def test_a_value_error_inside_a_fetch_waits_as_a_failed_fetch(world: World) -> None:
    """Fails when a conversion or parsing error inside a fetch is given up as an address
    of no item, which no later pass would try again until the page is edited."""
    world.rows = {A: _row(A, single_presenter_opt_in=True)}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    world.kind.fetch_raises = {_page(1): ValueError("a time that does not parse")}
    result = _pass(world)
    assert "no_address" not in result.reasons
    assert result.waits[f"{1:032x}"][1:] == [1, "fetch_failed:ValueError"]


def test_a_copy_records_what_its_fetch_left_out_and_the_turn_counts_it(world: World) -> None:
    """Fails when an observed copy drops the counts of what its composition left out (a
    synced copy left unread, a mention written without its title), which the kind's sync
    records on its copy and sums in its turn's state: each written copy stores its own,
    and the pass's state sums them."""
    world.rows = {A: _row(A, single_presenter_opt_in=True)}
    world.kind.opens = {A: [ListedItem(_page(n), EDITED) for n in (1, 2, 3)]}
    world.kind.left_out = {
        _page(1): {"synced_block": 1, "mention": 2},
        _page(2): {"mention": 1},
    }
    result = _pass(world)
    assert world.metadata[_uri(1)]["skipped_blocks"] == {"synced_block": 1, "mention": 2}
    assert world.metadata[_uri(2)]["skipped_blocks"] == {"mention": 1}
    assert "skipped_blocks" not in world.metadata[_uri(3)]
    assert result.kind_state["skipped_blocks"] == {"synced_block": 1, "mention": 3}


def test_the_wait_of_an_item_no_current_listing_holds_is_dropped(world: World) -> None:
    """Fails when an item given up or waiting keeps its wait once it leaves every current
    listing: the source's state would grow with every such item, and its `too_large`
    count would name items nobody lists. A listed item's wait stays."""
    world.rows = {A: _complete(A, "old-a", timedelta(minutes=5), single_presenter_opt_in=True)}
    world.listing = [store.ListingRow(ORG, "support", SID, A, "old-a", _page(1), EDITED, EDITED)]
    world.copies = [_copy(1)]
    waiting = [EDITED.isoformat(), 1, "http_500"]
    given_up = [EDITED.isoformat(), failures.GIVE_UP_PASSES, "too_large"]
    result = sync.TurnResult()
    result.waits = {f"{1:032x}": waiting, f"{2:032x}": given_up}
    started = time.monotonic()
    run = sync.Pass(budget=PassBudget(started, started + 600), left=1000)
    asyncio.run(listing.run_pass(WIKI, run, result))
    assert not result.full and result.waits == {f"{1:032x}": waiting}


def test_a_presenter_who_left_is_stopped_and_their_account_sends_nothing(world: World) -> None:
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1)),
        B: _complete(B, "old-b", timedelta(hours=1)),
    }
    world.listing = [
        dataclasses.replace(
            store.ListingRow(ORG, "support", SID, B, "old-b", _page(9), EDITED, EDITED)
        )
    ]
    world.standing = {B: False}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)], B: [ListedItem(_page(9), EDITED)]}
    world.copies = [_copy(9, presenters=(B,))]
    _pass(world)
    assert world.rows[B].state == "stopped" and world.kind.requested(B) == []
    # B's last listing counts toward no set from this pass on: page 9 is retired.
    assert all(f"{9:032x}" not in listed for listed in world.retired_with)


def test_a_presenter_who_left_while_not_due_counts_toward_no_item_at_the_next_pass(
    world: World,
) -> None:
    """B was deactivated, or lost the collection, while their listing was not due: the
    pass reads their standing all the same, sets them stopped, sends nothing through their
    account, and retires the item only they listed. A failed read leaves a row as it is."""
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1)),
        B: _complete(B, "old-b", timedelta(minutes=5), single_presenter_opt_in=True),
        C: _complete(C, "old-c", timedelta(minutes=5)),
    }
    world.listing = [
        store.ListingRow(ORG, "support", SID, B, "old-b", _page(9), EDITED, EDITED),
        store.ListingRow(ORG, "support", SID, C, "old-c", _page(9), EDITED, EDITED),
    ]
    world.copies = [_copy(9, presenters=(B, C))]
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    world.standing = {B: False, C: None}
    result = _pass(world)
    assert world.rows[B].state == "stopped" and world.kind.requested(B) == []
    assert world.rows[C].state == "presenting" and world.kind.requested(C) == []
    # Page 9 is now C's alone, and C did not opt in: held back, so retired.
    assert all(f"{9:032x}" not in listed for listed in world.retired_with)
    assert result.kind_state[listing.KIND_STATE]["stopped"] == 1


def test_a_failed_standing_read_skips_the_presenter_and_leaves_their_row(world: World) -> None:
    held = _complete(B, "old-b", timedelta(hours=1))
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1)), B: held}
    world.standing = {B: None}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    result = _pass(world)
    assert world.rows[B] == held and world.kind.requested(B) == []
    assert result.kind_state[listing.KIND_STATE]["skipped"] == 1


def test_a_failed_listing_keeps_the_last_complete_one(world: World) -> None:
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1)), B: _row(B)}
    world.kind.failing = {A, B}
    _pass(world)
    a, b = world.rows[A], world.rows[B]
    assert (a.complete_pass, a.first_listing_state) == ("old-a", "complete")
    assert a.listing_failed_at is not None
    # A first listing that fails is shown as failed.
    assert (b.complete_pass, b.first_listing_state) == ("", "failed")
    assert b.listing_failed_at is not None


def test_a_listing_of_nothing_where_the_last_one_listed_items_is_a_failure(
    world: World,
) -> None:
    """Judged from the last listing's rows, never from the counts a pass wrote: a present
    on an older build writes the row with them at 0, as here."""
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1), single_presenter_opt_in=True)}
    world.listing = [store.ListingRow(ORG, "support", SID, A, "old-a", _page(1), EDITED, EDITED)]
    world.copies = [_copy(1)]
    world.kind.opens = {A: []}
    _pass(world)
    assert world.rows[A].complete_pass == "old-a" and world.rows[A].listing_failed_at
    # The old listing still holds page 1: it is kept.
    assert world.retired_with == [{f"{1:032x}": domain.mirror_uri(_page(1), SID)}]
    # A listing of nothing after one that held nothing is a complete listing.
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1))}
    world.listing = []
    _pass(world)
    assert world.rows[A].complete_pass not in ("", "old-a")
    assert world.rows[A].listing_failed_at is None


def test_once_nobody_presents_every_copy_is_retired(world: World) -> None:
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1), state="stopped")}
    world.listing = [store.ListingRow(ORG, "support", SID, A, "old-a", _page(1), EDITED, EDITED)]
    world.copies = [_copy(1)]
    _pass(world)
    # A stopped presenter's listing is no current listing: nothing holds page 1.
    assert world.kind.calls == [] and world.retired_with == [{}]
    # A first listing that holds nothing leaves no current listing holding an item either.
    world.rows = {B: _row(B)}
    world.kind.opens = {B: []}
    world.retired_with = []
    _pass(world)
    assert world.rows[B].complete_pass and world.retired_with == [{}]


def test_a_stop_during_a_listing_reaches_the_pass_as_a_stop(world: World) -> None:
    """A stop is a BaseException; the pass sees it bare, as the supervisor catches it,
    never wrapped in an exception group, and writes and retires nothing after it."""
    world.rows = {A: _row(A), B: _row(B)}
    world.copies = [_copy(1)]
    listed = world.kind._items

    async def _items(person: str) -> AsyncIterator[ListedItem]:
        if person == B:
            raise pass_context.PassStopped()
        async for item in listed(person):
            yield item

    world.kind._items = _items  # type: ignore[method-assign]
    with pytest.raises(pass_context.PassStopped):
        _pass(world)
    assert world.rows[A].complete_pass == "" and world.retired_with == []


def test_without_the_offer_an_item_one_presenter_opens_is_held_back_despite_the_opt_in(
    world: World,
) -> None:
    world.rows = {A: _row(A, single_presenter_opt_in=True)}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    off = dataclasses.replace(WIKI, kind_options={SINGLE_PRESENTER_OFFER.key: False})
    result = sync.TurnResult()
    result.full = True
    started = time.monotonic()
    run = sync.Pass(budget=PassBudget(started, started + 600), left=1000)
    asyncio.run(listing.run_pass(off, run, result))
    assert world.events == []
    assert (world.rows[A].readable_count, world.rows[A].held_back_count) == (0, 1)


def test_a_presenter_listed_by_the_store_but_not_read_by_the_pass_took_no_opt_in(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person who presented since the pass read the rows can hold a current listing
    already (presenting again through the same connection keeps it): their item is held
    back, and the pass does not fail on the row it never read."""
    world.rows = {A: _complete(A, "old-a", timedelta(minutes=5), single_presenter_opt_in=True)}
    world.listing = [store.ListingRow(ORG, "support", SID, A, "old-a", _page(1), EDITED, EDITED)]
    read = store.source_rows

    async def _without_a(org: str, source_id: str, **kw: Any) -> list[store.PresenterRow]:
        return [r for r in await read(org, source_id, **kw) if r.person != A]

    monkeypatch.setattr(store, "source_rows", _without_a)
    _pass(world)
    assert world.events == [] and world.retired_with == [{}]


def test_a_dropped_item_stays_while_a_lookup_opens_it(world: World) -> None:
    """A kind whose listing is not a complete enumeration."""
    world.kind.complete_enumeration = False
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1), readable_count=3, single_presenter_opt_in=True)
    }
    world.listing = [
        store.ListingRow(ORG, "support", SID, A, "old-a", _page(n), EDITED, EDITED)
        for n in (1, 2, 3)
    ]
    world.copies = [_copy(n) for n in (1, 2, 3)]
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    world.kind.lookups = {_page(2): True, _page(3): False}
    _pass(world)
    assert [c for c in world.kind.requested(A) if c[0] == "lookup"] == [
        ("lookup", _page(2)),
        ("lookup", _page(3)),
    ]
    current = world.rows[A].complete_pass
    assert sorted(r.address for r in world.listing if r.pass_id == current) == [
        _page(1),
        _page(2),
    ]
    [listed] = world.retired_with
    assert sorted(listed) == [f"{1:032x}", f"{2:032x}"]


def test_a_listing_s_requests_are_the_ones_its_scope_drew(world: World) -> None:
    """Fails when a listing's requests are estimated from the items it kept rather than
    counted as drawn, lookups included, or a failed listing counts one whatever it sent."""
    world.kind.complete_enumeration = False
    world.rows = {
        A: _complete(
            A, "old-a", timedelta(hours=1), readable_count=3, single_presenter_opt_in=True
        ),
        B: _complete(B, "old-b", timedelta(hours=1)),
    }
    world.listing = [
        store.ListingRow(ORG, "support", SID, A, "old-a", _page(n), EDITED, EDITED)
        for n in (1, 2, 3)
    ]
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    world.kind.lookups = {_page(2): True}
    world.kind.failing = {B}
    result = _pass(world)
    # A: one listing request and two lookups; B: the one request its failed listing sent.
    assert world.rows[A].listing_requests == 3
    assert world.rows[B].listing_requests == 0 and world.rows[B].listing_failed_at
    assert result.kind_state[listing.KIND_STATE]["requests"] == 4


def test_listings_no_presenter_row_names_are_deleted_once_the_pointers_move(
    world: World,
) -> None:
    """Fails when a replaced, failed or stopped person's listing outlives the pass that
    moved past it, or a current listing, or one this pass wrote, is deleted."""
    long_ago = EDITED - timedelta(days=1)
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1)),
        B: _complete(B, "old-b", timedelta(minutes=5)),
        C: _complete(C, "old-c", timedelta(hours=1), state="stopped"),
    }
    world.listing = [
        store.ListingRow(ORG, "support", SID, A, "older-a", _page(1), EDITED, long_ago),
        store.ListingRow(ORG, "support", SID, A, "old-a", _page(1), EDITED, EDITED),
        store.ListingRow(ORG, "support", SID, B, "failed-b", _page(2), EDITED, long_ago),
        store.ListingRow(ORG, "support", SID, B, "old-b", _page(2), EDITED, EDITED),
        store.ListingRow(ORG, "support", SID, C, "old-c", _page(3), EDITED, EDITED),
    ]
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    _pass(world)
    [(before, kept)] = world.deletes
    # Deleted once A's pointer moved to the listing this pass wrote, which it keeps.
    assert kept == {A: world.rows[A].complete_pass, B: "old-b"}
    assert sorted({(r.presenter, r.pass_id) for r in world.listing}) == [
        (A, world.rows[A].complete_pass),
        (B, "old-b"),
    ]
    assert all(r.listed_at >= before for r in world.listing if r.presenter == A)


def test_an_observed_source_s_turn_is_its_listing_pass_in_the_mirror(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync pass dispatches an observed source to its listing pass, which runs in its
    namespace's mirror: its copies, sets and state are the mirror's. With auth off no
    pass syncs it."""
    unhomed = dataclasses.replace(WIKI, mirror="")
    seen: list[str] = []

    async def _run_pass(
        src: Any, run: Any, result: Any, *, standings_from: int, cover: Any
    ) -> None:
        seen.append((src.mirror, standings_from))

    fleet = _in_mirror(monkeypatch, {listing.KIND_STATE: {"listed": 1, listing.STANDINGS_FROM: 2}})
    monkeypatch.setattr(listing, "run_pass", _run_pass)
    turn = sync._turn_of(unhomed)
    assert turn is listing.turn
    started = time.monotonic()
    run = sync.Pass(budget=PassBudget(started, started + 600), left=1000)
    result = asyncio.run(turn(unhomed, {}, run))
    assert seen == [(MIRROR, 2)] and result.mirror == MIRROR and result.full
    assert result.complete
    # While a process whose erasure knows neither listing table runs, nothing is listed.
    fleet["at"] = False
    result = asyncio.run(turn(unhomed, {}, run))
    assert seen == [(MIRROR, 2)] and not result.complete
    assert result.note == listing.ROLLOUT_NOTE
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    assert sync._syncable(unhomed)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert not sync._syncable(unhomed)


def test_a_lookup_that_fails_fails_the_listing(world: World) -> None:
    world.kind.complete_enumeration = False
    world.kind.lookup_fails = True
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1), readable_count=2)}
    world.listing = [
        store.ListingRow(ORG, "support", SID, A, "old-a", _page(n), EDITED, EDITED) for n in (1, 2)
    ]
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    _pass(world)
    assert world.rows[A].complete_pass == "old-a" and world.rows[A].listing_failed_at


def test_a_presenter_listed_within_the_cadence_is_not_listed_again(world: World) -> None:
    world.rows = {
        A: _complete(A, "old-a", timedelta(minutes=10)),
        B: _complete(B, "old-b", timedelta(minutes=40)),
    }
    _pass(world)
    assert world.kind.requested(A) == [] and world.kind.requested(B) == [("list", "")]
    assert world.rows[A].complete_pass == "old-a" and world.rows[B].complete_pass != "old-b"


def test_a_present_made_while_the_pass_ran_keeps_its_row(world: World) -> None:
    world.rows = {A: _row(A)}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    # The person presents again through another account while their listing runs.
    again = _row(A, connection_id="conn-new", version=time.time_ns())
    world.meanwhile = {A: again}
    _pass(world)
    assert world.rows[A] == again


def test_waiting_presenters_are_admitted_in_order_while_the_rate_lists_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _row(B, state="waiting", consented_at=datetime(2026, 12, 2, tzinfo=UTC))
    second = _row(C, state="waiting", consented_at=datetime(2026, 12, 3, tzinfo=UTC))
    world.rows = {A: _row(A), B: first, C: second}
    seen: list[dict[str, Any]] = []

    def _admitted(**kw: Any) -> int:
        seen.append(kw)
        return 1

    monkeypatch.setattr(observed, "admitted", _admitted)
    _pass(world)
    assert (world.rows[B].state, world.rows[C].state) == ("presenting", "waiting")
    assert seen[0]["presenting"] == 1 and seen[0]["waiting"] == 2
    # Admitted, B's first listing runs in the same pass.
    assert world.kind.requested(B) == [("list", "")] and world.kind.requested(C) == []


def test_a_presenter_s_requests_draw_on_their_own_connection(world: World) -> None:
    world.rows = {A: _row(A), B: _row(B)}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)], B: [ListedItem(_page(1), EDITED)]}
    _pass(world)
    refs = {
        upstream_draw.credential_ref(connection_id=r.connection_id, source_id=SID)
        for r in world.rows.values()
    }
    assert set(world.draws) == refs and len(refs) == 2


# -- the pass over the real tables ----------------------------------------------------


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_two_passes_run_their_statements_together_over_the_real_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two passes over the presenter, listing and set tables on clickhouse-local, the
    copies and their lists faked. The first lists both presenters at once, interns each
    item's set and fetches each item once. At the second, a presenter who left while not
    due is stopped and sends nothing, their listing counts toward no item and is deleted,
    and the item only they listed admits nobody and leaves what retirement keeps."""
    w = World()
    _edges(w, monkeypatch)
    tables = ("knowledge_source_presenters", "knowledge_presenter_listing")
    ch = KeptCH(tmp_path, *(ddl(t) for t in (*tables, "knowledge_presenter_sets")))
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    opted = {"single_presenter_opt_in": True}
    asyncio.run(store.write([_row(A, **opted), _row(B, **opted)]))
    w.kind.opens = {
        A: [ListedItem(_page(1), EDITED)],
        B: [ListedItem(_page(1), EDITED), ListedItem(_page(2), EDITED)],
    }

    _pass(w)
    first = {r.person: r for r in asyncio.run(store.source_rows(ORG, SID))}
    assert {p: r.first_listing_state for p, r in first.items()} == {A: "complete", B: "complete"}
    assert sorted(e[1] for e in w.events if e[0] == "copy") == [
        (_uri(1), _set_of(A, B)),
        (_uri(2), _set_of(B)),
    ]
    ids = [observed.presenter_set_id(m) for m in ([A, B], [B], [A])]
    assert asyncio.run(store.known_sets(ORG, MIRROR, ids)) == set(ids[:2])

    w.copies = [_copy(1, presenters=(A, B)), _copy(2, presenters=(B,))]
    w.standing = {B: False}
    w.events, w.kind.calls = [], []
    _pass(w)
    rows = {r.person: r for r in asyncio.run(store.source_rows(ORG, SID))}
    assert (rows[A].state, rows[B].state) == ("presenting", "stopped")
    assert w.kind.calls == []  # neither was due, and nothing changed upstream
    assert dict(e[1] for e in w.events if e[0] == "list") == {
        _uri(1): _set_of(A),
        _uri(2): access_list.UNREAD,
    }
    assert asyncio.run(store.known_sets(ORG, MIRROR, ids)) == set(ids)
    assert w.retired_with[-1] == {f"{1:032x}": _uri(1)}
    left = asyncio.run(
        ch.query_all(f"SELECT DISTINCT presenter, pass_id FROM {store.LISTING_TABLE}")
    )
    assert [(r["presenter"], r["pass_id"]) for r in left] == [(A, rows[A].complete_pass)]
    assert (rows[A].readable_count, rows[B].readable_count) == (1, 2)


# -- the cadence ----------------------------------------------------------------------


def test_the_listing_bound_is_the_setting_up_to_half_the_listing_rows_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    assert cadence.listing_bound_s() == 3600
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 30 * 86_400)
    assert cadence.listing_bound_s() == observed.LISTING_BOUND_MAX_S


def test_listings_start_in_their_share_of_a_pass_s_mirrored_phase_of_each_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first half of the first third of the three quarters of a pass in which it
    starts work, out of each interval: 75 s of 900 s with the defaults, half at most. At
    the load the rate admits, the listings due in a pass take that half of its mirrored
    phase and leave the other to storing what they list."""
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", 600)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    assert cadence.listing_share() == pytest.approx(1 / 12)
    # Listings of 100 requests, four at once at 3 a second: 18 presenters at a 1,800 s
    # cadence, nine due each 900 s pass, whose listings take 75 s of its 150 s phase.
    kw = {"requests": 100, "rate_rps": 3, "floor_s": 900, "share": cadence.listing_share()}
    assert observed.admitted(presenting=0, waiting=40, cadence_s=1800, **kw) == 18
    listing_s = 9 * 100 / (3 * observed.LISTINGS_AT_ONCE)
    assert listing_s == pytest.approx(sync.mirrored_phase_s() * observed.LISTING_PHASE_SHARE)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 60)
    assert cadence.listing_share() == observed.LISTING_PHASE_SHARE


def test_the_cadence_is_the_stated_one_within_a_pass_s_interval_and_half_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    assert cadence.cadence_of(WIKI) == 1800
    stated = dataclasses.replace(WIKI, kind_options={"listing_cadence_s": 86_400})
    assert cadence.cadence_of(stated) == 1800
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 2400)
    assert cadence.cadence_of(stated) == 2400


@pytest.mark.parametrize(
    ("stale_s", "ceiling", "raises"),
    [
        (3600, 1800, True),
        (172_799, 86_399, True),
        (172_800, 86_400, False),
        (604_800, 86_400, False),
    ],
)
def test_the_largest_cadence_is_half_the_bound_and_a_day_at_most(
    monkeypatch: pytest.MonkeyPatch, stale_s: int, ceiling: int, raises: bool
) -> None:
    """Fails when the ceiling passes what the option takes, or raising the bound is
    advised where it no longer raises the ceiling."""
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", stale_s)
    assert cadence.cadence_ceiling_s() == ceiling
    assert cadence.bound_raises_ceiling() is raises


def test_a_cadence_the_source_cannot_meet_is_refused_naming_the_smallest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", 600)
    assert cadence.cadence_check(1800, presenters=10, requests=10, rate_rps=3) is None
    with pytest.raises(ValidationError) as above:
        cadence.cadence_check(2400, presenters=0, requests=0, rate_rps=3)
    assert above.value.to_detail()["reason"] == "kind_options"
    # 18 listings of 100 requests, four at once at 3 a second, fill the twelfth of
    # 1,800 s they start in; a 19th does not fit.
    cadence.cadence_check(1800, presenters=18, requests=100, rate_rps=3)
    with pytest.raises(ValidationError) as rate:
        cadence.cadence_check(1800, presenters=19, requests=100, rate_rps=3)
    detail = rate.value.to_detail()
    assert (detail["reason"], detail["binds"], detail["smallest_s"]) == (
        "cadence_unmeetable",
        "rate",
        1920,
    )
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 1800)
    with pytest.raises(ValidationError) as turns:
        cadence.cadence_check(1200, presenters=0, requests=0, rate_rps=3)
    assert (turns.value.to_detail()["binds"], turns.value.to_detail()["smallest_s"]) == (
        "turns",
        1800,
    )


def test_a_new_present_waits_behind_those_waiting_or_past_what_the_rate_lists(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _items(src: Any) -> int:
        return 10_000

    monkeypatch.setattr(cadence, "_stored_items", _items)
    world.rows = {A: _row(A)}
    assert asyncio.run(cadence.join_state(WIKI, C)) == observed.PresenterState.PRESENTING
    world.rows[B] = _row(B, state="waiting")
    assert asyncio.run(cadence.join_state(WIKI, C)) == observed.PresenterState.WAITING
    # Listings of 10,000 items take 35 s each at the store's one request per 0.35 s, four
    # at once, in the twelfth of a 1,800 s cadence they start in, 150 s: the 17th
    # presenter fits, an 18th waits.
    world.rows = {f"p{n}@example.com": _row(f"p{n}@example.com") for n in range(16)}
    assert asyncio.run(cadence.join_state(WIKI, C)) == observed.PresenterState.PRESENTING
    world.rows = {f"p{n}@example.com": _row(f"p{n}@example.com") for n in range(17)}
    assert asyncio.run(cadence.join_state(WIKI, C)) == observed.PresenterState.WAITING


def test_the_summary_counts_presenters_by_state_and_never_names_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _items(src: Any) -> int:
        return 250

    monkeypatch.setattr(cadence, "_stored_items", _items)
    world.rows = {
        A: _complete(A, "p", timedelta(minutes=5)),
        B: _complete(B, "p", timedelta(hours=2)),
        C: _row(C),
        "d@example.com": _row("d@example.com", state="waiting"),
        "e@example.com": _row("e@example.com", state="stopped", listing_requests=90),
    }
    found = asyncio.run(cadence.summary(WIKI))
    assert dataclasses.asdict(found) == {
        "presenters": 3,
        "stale": 2,  # B past the bound, C with no complete listing yet
        "waiting": 1,
        "in_progress": 1,
        "cadence_s": 1800,
        "smallest_cadence_s": 900,
        # 250 stored items take 3 requests a listing; a stopped row's count is no listing.
        "listing_requests_per_day": 3 * 3 * 48,
    }
    # The requests a presenter's last listing sent, past what the stored items take.
    world.rows[A] = dataclasses.replace(world.rows[A], listing_requests=20)
    assert asyncio.run(cadence.summary(WIKI)).listing_requests_per_day == 3 * 20 * 48


# -- the page store's scope -----------------------------------------------------------


def _scoped(items: list[dict[str, Any]], page: dict[str, Any]) -> bool:
    adapter = cadence.adapter_for(dataclasses.replace(WIKI, items=items))
    assert isinstance(adapter, notion_paths.PageStoreListing)
    return adapter.keep(page)


def test_the_page_store_listing_keeps_the_pages_the_source_reads() -> None:
    named = "11111111-1111-4111-8111-111111111111"
    under = {"id": "22222222-2222-4222-8222-222222222222", "parent": {"page_id": named}}
    elsewhere = {"id": "33333333-3333-4333-8333-333333333333", "parent": {"workspace": True}}
    assert _scoped([{"type": "workspace"}], elsewhere)
    assert _scoped([{"type": "page", "id": named}], {"id": named})
    assert _scoped([{"type": "page", "id": named}], under)
    assert not _scoped([{"type": "page", "id": named}], elsewhere)
    assert not cadence.adapter_for(WIKI).complete_enumeration
    with pytest.raises(ValueError, match="no listing adapter"):
        cadence.adapter_for(dataclasses.replace(WIKI, kind="gdrive"))


# -- the gauges -----------------------------------------------------------------------


@dataclasses.dataclass
class Published:
    """What `listing.publish` sent: each publication of the presenter gauges, and each
    count of listing requests by kind."""

    gauges: list[tuple[dict[Any, int], dict[str, float]]] = dataclasses.field(default_factory=list)
    counted: list[tuple[str, int]] = dataclasses.field(default_factory=list)


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> Published:
    """`Published`, kept from a process with no listing record yet."""
    sent = Published()
    monkeypatch.setattr(listing, "_recorded", {})
    monkeypatch.setattr(
        metrics_gauges,
        "set_observed_presenters",
        lambda states, stale: sent.gauges.append((dict(states), dict(stale))),
    )
    monkeypatch.setattr(
        metrics, "record_observed_listing_requests", lambda kind, n: sent.counted.append((kind, n))
    )
    return sent


def test_the_pass_publishes_presenters_by_state_and_the_requests_once(
    world: World, published: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass's requests are counted twice, a removed source stays in the
    gauges, or a gauge names a source or a person."""
    world.rows = {A: _row(A), B: _row(B, state="waiting")}
    monkeypatch.setattr(observed, "admitted", lambda **_: 0)
    world.kind.opens = {A: [ListedItem(_page(1), EDITED)]}
    _pass(world)
    listing.publish([WIKI])
    listing.publish([WIKI])
    assert published.counted == [("notion", 1)]
    assert published.gauges[0] == (
        {("notion", "presenting"): 1, ("notion", "waiting"): 1},
        {"notion": 0.0},
    )
    listing.publish([])
    assert published.gauges[-1] == ({}, {})


def test_a_record_ages_out_after_a_few_whole_passes_and_its_requests_count_first(
    published: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record's window counts sync intervals alone, so a pass longer than two
    intervals drops its own source from the gauges, or when a record that drops out takes
    its uncounted requests with it."""
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 120)
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", 600)
    aged = dataclasses.replace(WIKI, name="old-wiki", source_id=f"{SID[:-1]}f")
    removed = dataclasses.replace(WIKI, name="gone-wiki", source_id=f"{SID[:-1]}0")
    # Three gaps of a whole pass and the interval after it.
    window = 3 * (600 + 120)
    now = time.time()
    recorded = {
        WIKI.source_id: listing._Recorded("notion", {"presenting": 2}, 0.5, 3, now - window + 60),
        aged.source_id: listing._Recorded("notion", {"presenting": 1}, 1.0, 4, now - window - 60),
        removed.source_id: listing._Recorded("notion", {"waiting": 1}, 0.0, 5, now),
    }
    monkeypatch.setattr(listing, "_recorded", recorded)
    listing.publish([WIKI, aged])
    assert published.counted == [("notion", 3), ("notion", 4), ("notion", 5)]
    assert published.gauges == [({("notion", "presenting"): 2}, {"notion": 0.5})]
    assert list(recorded) == [WIKI.source_id]


def _sync_pass(
    monkeypatch: pytest.MonkeyPatch, src: domain.KnowledgeSource, *, lease: bool
) -> None:
    """One sync pass over every source, `src` alone, that turns none of them, on a process
    that holds the deployment lease or not."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(leader, "runs_deployment_part", lambda: lease)
    monkeypatch.setattr(source_store, "all_active_sources", AsyncMock(return_value=[src]))
    monkeypatch.setattr(source_store, "pending_delete_sources", AsyncMock(return_value=[]))
    monkeypatch.setattr(source_store, "inactive_namespaces", AsyncMock(return_value=set()))
    monkeypatch.setattr(source_store, "read_states_across", AsyncMock(return_value={}))
    monkeypatch.setattr(repo_registry, "refresh_db_repos", AsyncMock())
    monkeypatch.setattr(sync, "_sync_mirrored", AsyncMock())
    asyncio.run(sync.run_sync())


@pytest.mark.parametrize(
    ("src", "lease"),
    [(dataclasses.replace(WIKI, paused=True), True), (WIKI, False)],
    ids=["paused", "without_the_deployment_lease"],
)
def test_a_record_drops_at_the_next_pass_once_this_process_stops_turning_its_source(
    published: Published,
    monkeypatch: pytest.MonkeyPatch,
    src: domain.KnowledgeSource,
    lease: bool,
) -> None:
    """Fails when a paused source's record, or one on a process that lost the deployment
    lease, stays in the gauges for its window, or drops out with its uncounted requests."""
    recorded = {SID: listing._Recorded("notion", {"presenting": 2}, 0.5, 3, time.time())}
    monkeypatch.setattr(listing, "_recorded", recorded)
    _sync_pass(monkeypatch, src, lease=lease)
    assert published.counted == [("notion", 3)]
    assert published.gauges == [({}, {})] and recorded == {}


def test_a_running_source_s_record_stays_through_a_pass_that_did_not_turn_it(
    published: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source this process still turns leaves the gauges after a pass that
    did not turn it, or its requests are counted again at the next publication."""
    recorded = {SID: listing._Recorded("notion", {"presenting": 2}, 0.5, 3, time.time())}
    monkeypatch.setattr(listing, "_recorded", recorded)
    _sync_pass(monkeypatch, WIKI, lease=True)
    _sync_pass(monkeypatch, WIKI, lease=True)
    assert published.counted == [("notion", 3)]
    assert published.gauges == [({("notion", "presenting"): 2}, {"notion": 0.5})] * 2


@dataclasses.dataclass
class _Cover:
    """A cover that covers the addresses it holds, decided a page at a time, and counts
    each item left to it."""

    held: set[str]
    covered: int = 0
    pages: list[list[str]] = dataclasses.field(default_factory=list)

    async def prefetch(self, uris: Any, **_: Any) -> None:
        self.pages.append(list(uris))

    async def covers(self, uri: str) -> bool:
        return uri in self.held

    def leave(self, stored: str) -> None:
        self.covered += 1


def test_an_item_a_collection_wide_copy_covers_is_not_stored_and_its_copy_is_retired(
    world: World,
) -> None:
    world.rows = {
        A: _complete(A, "old-a", timedelta(hours=1)),
        B: _complete(B, "old-b", timedelta(hours=1)),
    }
    world.copies = [_copy(1, presenters=(A, B))]
    world.kind.opens = {
        A: [ListedItem(_page(1), EDITED), ListedItem(_page(2), EDITED)],
        B: [ListedItem(_page(1), EDITED), ListedItem(_page(2), EDITED)],
    }
    covered = domain.mirror_uri(_page(1), SID)
    cover = _Cover({covered})
    _pass(world, cover=cover)
    # The addresses are decided at once; page 1 is neither fetched nor written, its stored
    # copy's list is brought to unread, which admits nobody, and, left out of what the
    # listings hold, the copy is retired.
    assert cover.pages == [[covered, domain.mirror_uri(_page(2), SID)]]
    assert cover.covered == 1
    assert [address for _, what, address in world.kind.calls if what == "fetch"] == [_page(2)]
    assert [e for e in world.events if e[1][0] == covered] == [
        ("list", (covered, access_list.UNREAD))
    ]
    assert world.retired_with == [{}]


def test_a_turn_counts_the_items_it_left_to_a_collection_wide_copy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import source_covering

    _in_mirror(monkeypatch, {})
    world.rows = {A: _complete(A, "old-a", timedelta(hours=1), single_presenter_opt_in=True)}
    world.kind.opens = {A: [ListedItem(_page(1), EDITED), ListedItem(_page(2), EDITED)]}
    cover = _Cover({domain.mirror_uri(_page(2), SID)})
    bound: list[Any] = []

    async def _cover_for(src: Any, detail: Any) -> _Cover:
        bound.append(src.source_id)
        return cover

    monkeypatch.setattr(source_covering, "cover_for", _cover_for)
    started = time.monotonic()
    run = sync.Pass(budget=PassBudget(started, started + 600), left=1000)
    result = asyncio.run(listing.turn(dataclasses.replace(WIKI, mirror=""), {}, run))
    assert bound == [SID]
    assert result.kind_state[source_covering.COVERED_KEY] == 1
    assert [address for _, what, address in world.kind.calls if what == "fetch"] == [_page(1)]
