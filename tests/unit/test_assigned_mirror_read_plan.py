"""The read plan of a source assigned to a worker subject with mirrored access: its
mirror copies are admitted while the registration the request first read is still the
latest, and each copy is judged by its own list's age against the source's bound, with
no listing read; a copy refused for its list's age alone is counted `acl_stale` once, and
only for a reader its list names. The registry, the mirrors, the copies' rows, the
memberships and the clock are fakes."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.reader_identity import BotReader, ReaderIdentity
from server.knowledge.app import coverage_tally
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import sources as source_store
from server.settings import settings
from tests.unit._group_read import answered
from tests.unit.principals import acting_as, principal

ORG = "acme"
NS = "docs"
MIRROR = "acl-0123456789abcdef01234567"
SOURCE_ID = "11111111-2222-4333-8444-555555555555"
NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
READER = ReaderIdentity("user:ann", frozenset({"ann@example.com"}), frozenset({"example.com"}))
OTHER = ReaderIdentity("user:bob", frozenset({"bob@example.com"}), frozenset())
URI = "source-doc:" + SOURCE_ID + ":" + "c" * 64 + "#" + SOURCE_ID


def _source(
    access: str = MIRRORED_ACCESS, bound: int | None = 7200, *, identity_stream: bool = False
) -> KnowledgeSource:
    return encode_assigned_source(
        org=ORG,
        namespace=NS,
        name="notes",
        source_id=SOURCE_ID,
        worker_subject="sa:fleet:scout",
        registrant="sa:host-control",
        access=access,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=1,
            profile_digest="ab" * 32,
            selection="selected",
            changed_since=False,
            max_documents=2000,
            paused=False,
            permission_lag_bound_s=bound if access == MIRRORED_ACCESS else None,
        ),
        items=(AssignedItem(id="page-1"),),
        identity_stream=identity_stream,
    )


ROW = {
    "namespace": NS,
    "name": "notes",
    "credential_mode": "worker",
    "source_id": SOURCE_ID,
    "owner_subject": "",
    "worker_subject": "sa:fleet:scout",
}


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.latest: KnowledgeSource | None = _source()
        self.lookup_error: Exception | None = None
        self.listing_reads: list[list[tuple[str, str]]] = []
        self.membership_reads: list[list[tuple[str, str, str]]] = []
        self.membership_age = timedelta(minutes=1)
        self.viewer = True
        # The copy's access list, as its row in the mirror holds it.
        self.access = _listed(timedelta(minutes=1))
        monkeypatch.setattr(app, "now", lambda: NOW)
        monkeypatch.setattr(source_store, "latest_source", self.latest_source)
        monkeypatch.setattr(app, "check_authorized", self.check_authorized)
        monkeypatch.setattr(app.mirrors_repo, "mirrors_of", self.mirrors)
        monkeypatch.setattr(app.store, "listings", self.listings)
        monkeypatch.setattr(app.store, "active_sources", self.active_sources)
        monkeypatch.setattr(app.store, "metadata", self.metadata)
        monkeypatch.setattr(app.store, "group_members", self.group_members)
        monkeypatch.setattr(app.pg, "enabled", lambda: False)
        monkeypatch.setattr(app, "resolve_reader", self.resolve_reader)
        monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 86_400)
        monkeypatch.setattr(settings, "knowledge_source_permission_lag_max_seconds", 604_800)

    async def latest_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.latest

    async def active_sources(
        self, org: str, namespaces: list[str], **_: Any
    ) -> list[dict[str, Any]]:
        return [dict(ROW)]

    async def metadata(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return [
            {
                "org": ORG,
                "namespace": MIRROR,
                "source_uri": URI,
                "tags": [f"source-id:{SOURCE_ID}"],
                "version": 3,
                "revision": 1,
                "superseded_at": None,
                "access_json": to_json(self.access),
            }
            for pair in pairs
            if pair == (MIRROR, URI)
        ]

    async def group_members(
        self, org: str, wanted: list[tuple[str, str, str]], emails: frozenset[str] = frozenset()
    ) -> list[dict[str, Any]]:
        """Every group asked for holds ann, read `membership_age` ago; the source has no
        over-cap row."""
        self.membership_reads.append(list(wanted))
        rows = [
            {
                "namespace": ns,
                "source_id": sid,
                "group": group,
                "members": ["ann@example.com"],
                "deleted": False,
                "read_at": NOW - self.membership_age,
            }
            for ns, sid, group in wanted
            if group
        ]
        return answered(rows, emails)

    async def check_authorized(self, auth: Any, role: Any, org: str, namespace: str) -> None:
        if not self.viewer:
            raise PermissionError("no viewer role")

    async def mirrors(self, org: str, namespaces: list[str], **_: Any) -> dict[str, str]:
        return {MIRROR: NS} if NS in namespaces else {}

    async def listings(self, org: str, pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        self.listing_reads.append(pairs)
        return []

    async def resolve_reader(self, org: str, subject: str, **_: Any) -> ReaderIdentity:
        return {READER.subject: READER, OTHER.subject: OTHER}[subject]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


def _plan() -> app.ReadPlan:
    plan = app.ReadPlan(ORG, keeps_stale=True)
    plan._auth = app.current_auth()
    return plan


def _prepared() -> app.ReadPlan:
    async def run() -> app.ReadPlan:
        plan = _plan()
        await app._prepare(plan, [dict(ROW)], "user:ann")
        return plan

    return asyncio.run(run())


def _checked(subject: str, *candidates: dict[str, Any]) -> tuple[list[Any], dict[str, int]]:
    """What `check` admits of `candidates` for the reader `subject`, from a plan bound as
    `prepare` binds one that keeps stale lists, and what it counted withheld."""

    async def run() -> list[Any]:
        plan = _plan()
        plan._reader_subject = subject
        await app._prepare(plan, [dict(ROW)], subject)
        plan._bindings = tuple(sorted((m, s, o) for (m, s), o in plan.sources.items()))
        return await plan.check(list(candidates), chunks=True)

    with coverage_tally.collect() as tally:
        admitted = asyncio.run(run())
    return admitted, tally.counts()


def _chunk(idx: int = 0) -> dict[str, Any]:
    return {"namespace": MIRROR, "source_uri": URI, "doc_version": 3, "revision": 1, "chunk": idx}


def _evidence(access: AccessList) -> app.AccessEvidence:
    return app.AccessEvidence(MIRROR, SOURCE_ID, access, "", (), READER.emails)


def _listed(age: timedelta, **fields: Any) -> AccessList:
    checked = (NOW - age).isoformat()
    return AccessList(emails=("ann@example.com",), checked_at=checked, **fields)


def test_an_assigned_source_reads_no_listing_and_binds_its_mirror_with_its_bound(
    world: _World,
) -> None:
    """Fails when the plan reads a listing for an assigned source, leaves its mirror
    unbound, or binds it without the assignment's own bound."""
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        plan = _prepared()
    assert plan.sources == {(MIRROR, SOURCE_ID): NS}
    assert plan.document_bounds == {(MIRROR, SOURCE_ID): 7200}
    assert world.listing_reads == [[]]
    assert plan.listing_current(MIRROR, SOURCE_ID)


def test_a_copy_is_current_only_while_its_own_list_is_within_the_bound(world: _World) -> None:
    """Fails when a copy whose list is past the source's bound, or carries no time, is
    served, or when a copy refused for its age alone is not counted as one the reader
    could read."""
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        plan = _prepared()
    assert plan.current_evidence(_evidence(_listed(timedelta(seconds=7100))))
    stale = _evidence(_listed(timedelta(seconds=7300)))
    assert not plan.current_evidence(stale)
    assert plan._admits(stale, at=None)  # the reader is named: `acl_stale` counts it
    assert not plan.current_evidence(_evidence(AccessList(emails=("ann@example.com",))))
    # A list from a future clock is no evidence either.
    assert not plan.current_evidence(_evidence(_listed(-timedelta(minutes=10))))
    # And a fresh list that names someone else admits nobody here.
    other = AccessList(
        emails=("bob@example.com",), checked_at=(NOW - timedelta(minutes=1)).isoformat()
    )
    assert not plan.current_evidence(_evidence(other))


def test_the_bound_is_clamped_to_the_deployments_ceiling(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bound stored before the ceiling was lowered is still trusted whole."""
    monkeypatch.setattr(settings, "knowledge_source_permission_lag_max_seconds", 3600)
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        plan = _prepared()
    assert plan.document_bounds == {(MIRROR, SOURCE_ID): 3600}
    world.latest = _source(bound=None)
    monkeypatch.setattr(settings, "knowledge_source_permission_lag_max_seconds", 604_800)
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        plan = _prepared()
    assert plan.document_bounds == {(MIRROR, SOURCE_ID): 86_400}


@pytest.mark.parametrize(
    "change",
    ["namespace", "replaced", "gone", "no_viewer", "undecodable", "lookup_fails"],
)
def test_an_assignment_that_cannot_be_verified_binds_nothing(world: _World, change: str) -> None:
    """Fails when the plan binds the mirror of a source that is now read by the whole
    namespace, replaced, removed, unreadable, in a namespace the caller does not read, or
    whose registration could not be read."""
    src = _source()
    if change == "lookup_fails":
        world.lookup_error = RuntimeError("registry unreadable")
    elif change == "namespace":
        world.latest = _source(access=NAMESPACE_ACCESS)
    elif change == "replaced":
        world.latest = dataclasses.replace(src, source_id="99999999-2222-4333-8444-555555555555")
    elif change == "gone":
        world.latest = None
    elif change == "no_viewer":
        world.viewer = False
    else:
        world.latest = dataclasses.replace(src, registrant_subject="")
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        plan = _prepared()
    assert plan.sources == {} and plan.document_bounds == {}


def test_a_registration_rewritten_after_the_first_read_leaves_the_scope(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check after the assignment was rewritten (a pause, a new bound)
    keeps serving under the registration the request first read."""

    async def active(org: str, namespaces: list[str], **_: Any) -> list[dict[str, Any]]:
        return [dict(ROW)]

    monkeypatch.setattr(app.store, "active_sources", active)

    async def run() -> app.ReadPlan:
        plan = _plan()
        await app._prepare(plan, [dict(ROW)], "user:ann")
        plan._bindings = tuple((m, s, o) for (m, s), o in plan.sources.items())
        await plan._refresh_scope()
        assert plan.sources == {(MIRROR, SOURCE_ID): NS}  # unchanged: still served
        assert world.latest is not None
        world.latest = dataclasses.replace(world.latest, version=world.latest.version + 1)
        await plan._refresh_scope()
        return plan

    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        plan = asyncio.run(run())
    assert plan.sources == {} and plan.document_bounds == {}


def test_a_fresh_list_admits_the_reader_it_names_and_no_other(world: _World) -> None:
    """Fails when a copy whose list is within the source's bound is refused to the reader
    it names, served to one it does not name, or counted withheld for either."""
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        admitted, counted = _checked(READER.subject, _chunk())
        assert [a.candidate["source_uri"] for a in admitted] == [URI] and counted == {}
        assert _checked(OTHER.subject, _chunk()) == ([], {})


def test_a_stale_list_admits_nobody_and_is_counted_once_for_the_reader_it_names(
    world: _World,
) -> None:
    """Fails when a copy whose list is past the source's bound is served, when the count
    tells a reader the list does not name that the copy exists, or when two chunks of one
    document count it twice."""
    world.access = _listed(timedelta(seconds=7300))
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        assert _checked(READER.subject, _chunk()) == ([], {"acl_stale": 1})
        assert _checked(READER.subject, _chunk(0), _chunk(1)) == ([], {"acl_stale": 1})
        assert _checked(OTHER.subject, _chunk(0), _chunk(1)) == ([], {})


@pytest.mark.parametrize(("age", "admitted"), [(timedelta(minutes=1), 1), (timedelta(hours=3), 0)])
def test_a_group_admits_its_members_within_the_sources_own_bound(
    world: _World, age: timedelta, admitted: int
) -> None:
    """Fails when a group admits a reader of an assigned source by a membership read
    past the source's bound (two hours here, shorter than the deployment's day), admits
    a reader the group does not hold, or is read without the source's over-cap row."""
    world.latest = _source(identity_stream=True)
    checked = (NOW - timedelta(minutes=1)).isoformat()
    world.access = AccessList(groups=("team-x@example.com",), checked_at=checked)
    world.membership_age = age
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        assert len(_checked(READER.subject, _chunk())[0]) == admitted
        assert _checked(OTHER.subject, _chunk()) == ([], {})
    assert world.membership_reads
    for read in world.membership_reads:
        assert read == [(MIRROR, SOURCE_ID, ""), (MIRROR, SOURCE_ID, "team-x@example.com")]


def test_a_stale_groups_only_list_admits_nobody_and_is_counted_for_its_members(
    world: _World,
) -> None:
    """Fails when a groups-only list past the bound admits a reader, or is counted stale
    for a reader its group does not hold: it tells only the group's members of the copy."""
    world.latest = _source(identity_stream=True)
    world.access = AccessList(
        groups=("team-x@example.com",), checked_at=(NOW - timedelta(seconds=7300)).isoformat()
    )
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        assert _checked(READER.subject, _chunk()) == ([], {"acl_stale": 1})
        assert _checked(OTHER.subject, _chunk()) == ([], {})


@pytest.mark.parametrize("age", [timedelta(minutes=1), timedelta(seconds=7300)])
def test_a_source_without_its_identity_stream_reads_no_membership(
    world: _World, age: timedelta
) -> None:
    """Fails when a stored membership of an assigned source whose identity stream is off,
    however recent, admits a reader or counts a stale groups-only list for one, or when the
    plan reads a membership of that source at all: only the stream writes them, so turning
    it off ends group admission at once."""
    world.access = AccessList(groups=("team-x@example.com",), checked_at=(NOW - age).isoformat())
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        assert _prepared().identity_streams == frozenset()
        assert _checked(READER.subject, _chunk()) == ([], {})
    assert world.membership_reads == []
    world.latest = _source(identity_stream=True)
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        assert _prepared().identity_streams == {(MIRROR, SOURCE_ID)}


@pytest.mark.parametrize(
    ("stream", "age", "admitted"),
    [
        (True, timedelta(minutes=1), True),
        (True, timedelta(hours=3), False),
        (False, timedelta(minutes=1), False),
    ],
)
def test_a_bot_reads_as_a_mapped_group_only_while_the_identity_stream_is_on(
    world: _World, stream: bool, age: timedelta, admitted: bool
) -> None:
    """Fails when a bot reading as a group its mapping names is admitted by a membership
    of an assigned source whose identity stream is off, or by one read past the source's
    own bound, or when the plan reads a membership of a source whose stream is off."""
    world.latest = _source(identity_stream=stream)
    world.membership_age = age
    group = (MIRROR, SOURCE_ID, "team-x@example.com")
    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        plan = _prepared()
    plan.reader, plan.keeps_stale = None, False
    plan.bot = BotReader("sa:triage", ("support",))
    plan.mappings = {(MIRROR, SOURCE_ID): app.Mapped(groups=frozenset({group[2]}))}
    found = asyncio.run(plan._fresh_groups([group]))
    assert (group[2] in found.get((MIRROR, SOURCE_ID), {})) is admitted
    assert world.membership_reads == ([[group]] if stream else [])


def test_a_live_read_trusts_a_membership_only_while_the_identity_stream_is_on(
    world: _World,
) -> None:
    """Fails when a live read of an assigned source whose identity stream is off trusts a
    stored membership, or reads one, or when one of a source with the stream on is not
    trusted for the source's own bound."""
    access = AccessList(groups=("team-x@example.com",))

    def admits(bound_s: int) -> bool:
        return asyncio.run(
            app.current_access_admits(
                ORG, MIRROR, SOURCE_ID, access, reader=READER.subject, bound_s=bound_s
            )
        )

    assert app.membership_bound_s(_source()) == 0
    assert not admits(app.membership_bound_s(_source()))
    assert world.membership_reads == []
    assert app.membership_bound_s(_source(identity_stream=True)) == 7200
    assert admits(7200)


def test_a_registration_rewritten_before_the_check_admits_nothing(world: _World) -> None:
    """Fails when `check` serves a copy under a registration rewritten since the request
    first read it (a new bound, a pause): the scope it was read in is gone."""

    async def run() -> list[Any]:
        plan = _plan()
        plan._reader_subject = READER.subject
        await app._prepare(plan, [dict(ROW)], READER.subject)
        plan._bindings = tuple(sorted((m, s, o) for (m, s), o in plan.sources.items()))
        assert world.latest is not None
        world.latest = dataclasses.replace(world.latest, version=world.latest.version + 1)
        return await plan.check([_chunk()], chunks=True)

    with acting_as(principal("viewer", org=ORG, namespaces=(NS,))):
        assert asyncio.run(run()) == []
