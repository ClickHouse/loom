"""An observed source's copies are read by their presenters on every read the plan checks:
a reader whom the copy's presenter set names, while their own presenter row on the source
is presenting with a complete listing within the bound, judged when the copy is read. A
reader who presents nothing, a stale, waiting or stopped presenter, a set that does not
load, a bot on its own token and a replica that serves no per-item path read none; a
person's delegation reads as that person. A person who could present to a source in the
read's scope and does not is told to connect, with the source's name, its collection and
the page to connect from, never an item. The registry, the mirrors, the copies, the
presenter rows and sets, the directory and the clock are fakes."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.knowledge.app import knowledge_search, mirror_readiness
from server.knowledge.app import source_access as app
from server.knowledge.domain import observed
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.store import presenters as presenter_store
from server.operations.base import Role

SID = "11111111-1111-4111-8111-111111111111"
MIRRORED_SID = "22222222-2222-4222-8222-222222222222"
MIRROR = "acl-" + "1" * 24
NOW = datetime(2026, 1, 1, tzinfo=UTC)
BOUND_S = 3600
# The presenter sets of the source's copies, by id: P is listed by X alone, Q by X and Z.
SET_P = observed.presenter_set_id(["x@example.com"])
SET_Q = observed.presenter_set_id(["x@example.com", "z@example.com"])
SETS = {SET_P: {"x@example.com"}, SET_Q: {"x@example.com", "z@example.com"}}


def _session(subject: str, **changes: Any) -> AuthInfo:
    fields: dict[str, Any] = {
        "subject": subject,
        "org": "acme",
        "namespaces": ("docs",),
        "roles": (Role.VIEWER,),
        "is_service_account": False,
        "session_id": "session-1",
        "first_party": True,
        "issued_at": 1,
    }
    return AuthInfo(**{**fields, **changes})


def _row(person: str, **changes: Any) -> presenter_store.PresenterRow:
    row = presenter_store.presenter_row(
        "acme",
        "docs",
        SID,
        person,
        connection_id="conn-1",
        consented_at=NOW - timedelta(days=1),
        notice_version=observed.NOTICE_VERSION,
        version=1,
    )
    listed = {
        "first_listing_state": observed.FirstListingState.COMPLETE,
        "complete_pass": "pass-1",
        "last_complete_listing_at": NOW - timedelta(minutes=5),
    }
    return replace(row, **{**listed, **changes})


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.auth = _session("x@example.com")
        self.rows: dict[str, presenter_store.PresenterRow] = {
            "x@example.com": _row("x@example.com"),
            "z@example.com": _row("z@example.com"),
        }
        self.sets = dict(SETS)
        self.serving = True
        self.rows_asked: list[tuple[set[str], list[str]]] = []
        self.sets_asked: list[tuple[set[str], set[str], set[str]]] = []
        self.listings_asked: list[list[tuple[str, str]]] = []
        monkeypatch.setattr(app, "current_auth", lambda: self.auth)
        monkeypatch.setattr(app.settings, "auth_required", True)
        monkeypatch.setattr(app.settings, "knowledge_source_acl_stale_seconds", BOUND_S)
        monkeypatch.setattr(app, "now", lambda: NOW)
        monkeypatch.setattr(app, "check_authorized", AsyncMock())
        monkeypatch.setattr(app, "resolve_reader", self.resolve_reader)
        monkeypatch.setattr(app, "bot_reader", AsyncMock(return_value=None))
        monkeypatch.setattr(app.pg, "enabled", lambda: False)
        monkeypatch.setattr(app.store, "active_sources", self.active_sources)
        monkeypatch.setattr(
            app.mirrors_repo, "mirrors_of", AsyncMock(return_value={MIRROR: "docs"})
        )
        monkeypatch.setattr(app.store, "listings", self.listings)
        monkeypatch.setattr(app.store, "metadata", self.metadata)
        monkeypatch.setattr(app.store, "group_members", AsyncMock(return_value=[]))
        monkeypatch.setattr(app.presenter_store, "own_rows", self.own_rows)
        monkeypatch.setattr(app.presenter_store, "sets_naming", self.sets_naming)
        monkeypatch.setattr(mirror_readiness, "serving", self.mirrors_serving)

    async def mirrors_serving(self) -> bool:
        return self.serving

    async def resolve_reader(self, org: str, subject: str) -> ReaderIdentity:
        return ReaderIdentity(subject.lower(), frozenset({subject.lower()}), frozenset())

    async def active_sources(self, org: str, namespaces: list[str], **kw: Any) -> list[Any]:
        observed_row = {
            "namespace": "docs",
            "source_id": SID,
            "name": "team-wiki",
            "kind": "notion",
            "source_kind": "notion",
            "credential_mode": "shared",
            "access": "observed",
            "recheck_after_s": 60,
        }
        mirrored = {
            "namespace": "docs",
            "source_id": MIRRORED_SID,
            "name": "drive",
            "kind": "gdrive",
            "credential_mode": "shared",
            "access": "mirrored",
        }
        return [observed_row, mirrored] if kw.get("observed") else [mirrored]

    async def listings(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        self.listings_asked.append(sorted(pairs))
        return [{"namespace": MIRROR, "source_id": sid, "started_at": NOW} for _, sid in pairs]

    async def metadata(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        def access(uri: str) -> str:
            address, _, sid = uri.rpartition("#")
            if sid != SID:
                return to_json(AccessList(anyone=True))
            return to_json(AccessList(presenters=SET_P if address.endswith("/p") else SET_Q))

        return [
            {
                "org": "acme",
                "namespace": MIRROR,
                "source_uri": uri,
                "tags": ["source-id:" + uri.rpartition("#")[2]],
                "version": 10,
                "revision": 0,
                "superseded_at": None,
                "access_json": access(uri),
            }
            for _, uri in pairs
        ]

    async def own_rows(
        self, org: str, source_ids: Any, persons: Any
    ) -> dict[str, presenter_store.PresenterRow]:
        self.rows_asked.append((set(source_ids), sorted(persons)))
        return {
            row.source_id: row
            for person, row in self.rows.items()
            if person in persons and row.source_id in source_ids
        }

    async def sets_naming(
        self, org: str, mirrors: Any, set_ids: Any, spellings: Any
    ) -> set[tuple[str, str]]:
        self.sets_asked.append((set(mirrors), set(set_ids), set(spellings)))
        return {
            (MIRROR, set_id)
            for set_id in set_ids
            if MIRROR in mirrors and self.sets.get(set_id, set()) & set(spellings)
        }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    token = request_work._current.set(None)
    request_work.begin()
    yield _World(monkeypatch)
    request_work._current.reset(token)


def candidate(address: str, sid: str = SID) -> dict[str, Any]:
    return {
        "namespace": MIRROR,
        "source_uri": f"https://wiki.example.com/{address}#{sid}",
        "doc_version": 10,
        "revision": 0,
    }


P, Q = candidate("p"), candidate("q")


async def _read(world: _World, *, keeps_stale: bool = False) -> tuple[app.ReadPlan, list[str]]:
    plan = await app.prepare("acme", ["docs"], keeps_stale=keeps_stale)
    admitted = await plan.check([P, Q], chunks=True)
    return plan, sorted(a.candidate["source_uri"].split("/")[-1] for a in admitted)


async def test_each_presenter_reads_what_their_own_listing_holds_and_no_one_else_does(world):
    world.auth = _session("x@example.com")
    assert (await _read(world))[1] == [f"p#{SID}", f"q#{SID}"]
    world.auth = _session("z@example.com")
    assert (await _read(world))[1] == [f"q#{SID}"]
    # Y presents nothing: the source is not in the scope, and no set is asked for them.
    world.auth = _session("y@example.com")
    asked = len(world.sets_asked)
    plan, admitted = await _read(world)
    assert admitted == []
    assert (MIRROR, SID) not in plan.sources and (MIRROR, SID) in plan.observed
    assert len(world.sets_asked) == asked


async def test_the_reader_s_row_is_read_once_a_request_and_only_their_hit_sets_asked(world):
    plan = await app.prepare("acme", ["docs"])
    await plan.check([P], chunks=True)
    await plan.check([Q], chunks=True)
    assert world.rows_asked == [({SID}, ["x@example.com"])]
    assert world.sets_asked == [
        ({MIRROR}, {SET_P}, {"x@example.com"}),
        ({MIRROR}, {SET_Q}, {"x@example.com"}),
    ]
    # An observed source reads no listing of its own.
    assert all((MIRROR, SID) not in pairs for pairs in world.listings_asked)


@pytest.mark.parametrize(
    "changes",
    [
        {"last_complete_listing_at": NOW - timedelta(seconds=BOUND_S + 1)},
        {"state": observed.PresenterState.WAITING},
        {"state": observed.PresenterState.STOPPED},
        {"complete_pass": "", "first_listing_state": observed.FirstListingState.IN_PROGRESS},
        {"last_complete_listing_at": NOW + timedelta(minutes=5)},
    ],
)
async def test_a_presenter_whose_own_listing_does_not_admit_them_reads_nothing(world, changes):
    world.rows["x@example.com"] = _row("x@example.com", **changes)
    assert (await _read(world))[1] == []


async def test_a_stale_presenter_s_copies_are_counted_held_back_and_never_served(world):
    world.rows["x@example.com"] = _row(
        "x@example.com", last_complete_listing_at=NOW - timedelta(seconds=BOUND_S + 1)
    )
    plan, admitted = await _read(world, keeps_stale=True)
    assert admitted == []
    assert plan.stale_sources == {(MIRROR, SID): "docs"}
    [item] = await plan._items([P], plan.stale_sources, chunks=True)
    assert plan.stale_counted(item) and not plan.current(item)
    assert plan.discovery_tags() == [f"source-id:{SID}"]


async def test_a_set_that_does_not_load_admits_nobody_and_a_failed_read_fails_the_plan(
    world, monkeypatch
):
    world.sets = {}
    assert (await _read(world))[1] == []
    world.sets = dict(SETS)
    down = AsyncMock(side_effect=ConnectionError("down"))
    monkeypatch.setattr(app.presenter_store, "sets_naming", down)
    plan = await app.prepare("acme", ["docs"])
    assert await plan.check([P], chunks=True) == []
    assert plan.failed


async def test_a_bot_on_its_own_token_reads_no_observed_copy(world):
    world.auth = AuthInfo(
        subject="sa:triage",
        org="acme",
        namespaces=("docs",),
        roles=(Role.VIEWER,),
        is_service_account=True,
    )
    plan, admitted = await _read(world)
    assert admitted == [] and plan.reader is None
    assert world.rows_asked == [] and world.sets_asked == []


async def test_a_person_s_delegation_reads_what_their_listing_admits(world):
    world.auth = AuthInfo(
        subject="sa:triage",
        org="acme",
        namespaces=("docs",),
        roles=(Role.VIEWER,),
        is_service_account=True,
        reads_as_creator=True,
        creator="z@example.com",
        act="sa:triage",
        delegation_id="d" * 32,
    )
    plan, admitted = await _read(world)
    assert admitted == [f"q#{SID}"]
    # Delegated: never told to connect, whatever the person presents.
    world.rows.pop("z@example.com")
    plan, _ = await _read(world)
    assert plan.unpresented() == []


async def test_a_replica_that_serves_no_per_item_path_reads_no_observed_copy(world):
    world.serving = False
    plan, admitted = await _read(world)
    assert admitted == [] and plan.observed == {}


async def test_an_observed_source_is_rechecked_by_no_credential_of_its_own(world):
    plan = await app.prepare("acme", ["docs"])
    assert (MIRROR, SID) not in plan.recheck_ages
    assert plan.listing_current(MIRROR, SID)
    world.rows["x@example.com"] = _row(
        "x@example.com", last_complete_listing_at=NOW - timedelta(seconds=BOUND_S - 1)
    )
    plan = await app.prepare("acme", ["docs"])
    assert not plan.listing_current(MIRROR, SID, at=NOW + timedelta(seconds=2))


async def test_the_coarse_filter_keeps_an_observed_source_s_copies_only_for_its_presenter(world):
    plan = await app.prepare("acme", ["docs"])
    assert plan.discovery_tags() == [f"source-id:{SID}"]
    world.auth = _session("y@example.com")
    plan = await app.prepare("acme", ["docs"])
    assert plan.discovery_tags() == []


async def test_access_sets_of_an_observed_source_admit_only_a_named_fresh_presenter(world):
    world.auth = _session("z@example.com")
    plan = await app.prepare("acme", ["docs"])
    p_set = (MIRROR, SID, to_json(AccessList(presenters=SET_P)))
    q_set = (MIRROR, SID, to_json(AccessList(presenters=SET_Q)))
    assert await plan.admits([p_set, q_set]) == frozenset({q_set})


@pytest.mark.parametrize(
    ("auth", "told"),
    [
        (_session("y@example.com"), True),
        # A personal token that reads as the person who made it.
        (
            _session(
                "sa:agent",
                is_service_account=True,
                session_id=None,
                first_party=False,
                reads_as_creator=True,
                creator="y@example.com",
            ),
            True,
        ),
        (_session("y@example.com", impersonated_by="admin@example.com"), False),
        (_session("sa:bot", is_service_account=True, session_id=None), False),
        (
            _session(
                "sa:triage",
                is_service_account=True,
                session_id=None,
                reads_as_creator=True,
                creator="y@example.com",
                act="sa:triage",
                delegation_id="d" * 32,
            ),
            False,
        ),
    ],
)
async def test_only_a_person_who_could_present_is_told_to_connect(world, auth, told):
    world.auth = auth
    plan = await app.prepare("acme", ["docs"])
    expected = [app.ObservedSource("docs", "team-wiki", "notion")] if told else []
    assert plan.unpresented() == expected


@pytest.mark.parametrize(
    ("state", "told"),
    [
        (observed.PresenterState.PRESENTING, False),
        (observed.PresenterState.WAITING, False),
        (observed.PresenterState.STOPPED, True),
    ],
)
async def test_a_person_presenting_or_waiting_is_not_told_to_connect(world, state, told):
    world.rows["x@example.com"] = _row(
        "x@example.com", state=state, last_complete_listing_at=NOW - timedelta(days=2)
    )
    plan = await app.prepare("acme", ["docs"])
    assert bool(plan.unpresented()) is told


async def test_the_connect_note_names_the_source_and_where_to_connect_and_no_item(
    world, monkeypatch
):
    monkeypatch.setattr(
        knowledge_search.connections.settings, "public_base_url", "https://loom.example.com/"
    )
    world.auth = _session("y@example.com")
    plan = await app.prepare("acme", ["docs"])
    notes = knowledge_search.connect_notes(plan)
    assert [(reason, note.model_dump()) for reason, note in notes.sources] == [
        (
            "connect_to_read",
            {
                "name": "team-wiki",
                "namespace": "docs",
                "link": "https://loom.example.com/settings/connected-accounts?kind=notion",
            },
        )
    ]
    assert notes.recheck_unavailable == [] and notes.rechecked is None
    # A plan that could not read its sources names none.
    plan.unread = True
    assert knowledge_search.connect_notes(plan).sources == []
