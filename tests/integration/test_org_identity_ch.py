"""The org identity source's statements and passes in this process, on a real ClickHouse:
the address lookup answers every state and raises on an unread table; the retirement
pass retires a removed designated source's memberships, people, groups and directory
aliases and rewrites its row without the option, a removal of its namespace (a delete, a
repository removal or an erasure) leaving that to the pass, and retires nothing for an org
that designated another since; a directory group a complete turn dropped matches no address; a
group entry of a source declaring the org's evidence is judged by the org's rows; a user
erasure's `erased` rows outrank a turn's and its rewrite leaves no membership naming the
user; its step waits for a racing turn and leaves no version naming the user; a page of
thousands of addresses loads whole; a page and a turn's end after a clear are refused by
their proof; a replace keeps the old directory until the new source's first complete turn;
a page claims its directory aliases under the org's alias lease and then the sources lease,
in one check of two statements; an address another record lists now leaves the person
whose record no longer lists it; a retirement leaves an alias rewritten since its pick; and
the group evidence dry run's statements count the copies and members the directory adds.
The Postgres authority's cases run the designated source's turn and its namespace's
removal on that authority's source and alias rows, and a retirement's locked re-read of
its picks on its alias rows."""

from __future__ import annotations

import dataclasses
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.integration._resources import register_rows, unique_org

pytestmark = pytest.mark.asyncio

HOME = "fleet-scout"
ANN, BOB, BOB2 = "ann@example.com", "bob@example.com", "bob.k@example.com"


def _source(
    org: str,
    name: str = "people",
    *,
    designated: bool = True,
    access: str = "namespace",
    evidence: Any = None,
) -> Any:
    """An assigned source of `org` streaming its users and groups, designated the org's
    identity source unless `designated` is False, of `access` and declaring `evidence`."""
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )

    return encode_assigned_source(
        org=org,
        namespace=HOME,
        name=name,
        source_id=str(uuid.uuid4()),
        worker_subject="sa:fleet:scout",
        registrant="host-control",
        access=access,
        config=AssignedSourceConfig(
            version=1,
            reader="directory",
            ref="people-1",
            generation=1,
            profile_digest="ab" * 32,
            selection="selected",
            changed_since=False,
            max_documents=40,
            paused=False,
        ),
        items=(AssignedItem(id="all"),),
        identity_stream=True,
        org_identity=designated,
        group_evidence=evidence,
    )


async def _accounts(ch: Any, org: str, *handles: str) -> None:
    """An active SSO account of `org` for each of `handles`, its verified email
    `<handle>@example.com`: the person a directory record with that primary is."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await register_rows(
        ch,
        [
            {
                "org": org,
                "namespace": f"home-{handle}",
                "owner_email": handle,
                "contact_email": f"{handle}@example.com",
                "password_hash": "",
                "description": "",
                "tags": [],
                "active": True,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
            for handle in handles
        ],
    )


def _user(primary: str, *others: str) -> Any:
    """A directory user record: its verified primary address and its other addresses."""
    return SimpleNamespace(
        id=primary, email=primary, email_verified=True, emails=list(others), active=True
    )


def _group(gid: str, *members: str, held: tuple[str, ...] = ()) -> Any:
    """A directory group read whole: its own members and the groups it holds."""
    return SimpleNamespace(
        id=gid,
        members=list(members),
        complete=True,
        display_name="",
        emails=[],
        member_groups=list(held),
    )


def _prover(org: str, name: str = "people") -> Callable[[], Any]:
    """A turn's proof as `put_identities` runs it: the source's row as it stands."""
    from server.knowledge.store import sources as source_store

    async def prove() -> Any:
        found = await source_store.latest_source(org, HOME, name)
        assert found is not None
        return found

    return prove


async def _whole_turn(src: Any, at: datetime, users: list[Any], groups: list[Any]) -> None:
    """One page of the designated source's turn claimed at `at`, and its end, whole."""
    from server.knowledge.app import identity_stream, org_identity

    prove = _prover(src.org, src.name)
    written = identity_stream.Written()
    page = await org_identity.write_page(src, users, groups, at, written, room=100, prove=prove)
    ended = await org_identity.end_turn(src, at, whole=True, prove=prove)
    assert not page.unread and ended.whole


async def _alias_states(org: str) -> dict[tuple[str, str], tuple[str, str]]:
    """Every alias row of the org as it stands: (person, address) to (origin, state)."""
    from server.core.ch import get_client, sequential_reads

    with sequential_reads():
        rows = await get_client().query_all(
            "SELECT person, address, origin, state FROM loom.person_aliases FINAL "
            "WHERE org = {org:String}",
            params={"org": org},
        )
    return {(r["person"], r["address"]): (r["origin"], r["state"]) for r in rows}


async def _evidence(org: str, at: Any) -> None:
    """The org's evidence as a designated source's complete turn claimed at `at` leaves it:
    a flattened and an own membership, Ann's and Bob's people rows, a directory group with
    an address, and Bob's address beyond his primary as a directory alias."""
    from server.auth import alias_rows
    from server.knowledge.app import org_identity
    from server.knowledge.domain.org_identity import ACTIVE, address_hash
    from server.knowledge.store import group_members as group_store
    from server.knowledge.store import org_identity as store

    for key in (org_identity.org_key(org), org_identity.direct_key(org)):
        version = await group_store.version_for(key.org, key.mirror, key.source_id)
        await group_store.insert(
            [group_store.membership_row(key, "g-eng", [ANN, BOB], at, version)]
        )
    await store.insert_people(
        [
            {
                "org": org,
                "address_sha256": address_hash(org, a),
                "state": ACTIVE,
                "has_account": 1,
                "synced_at": at,
            }
            for a in (ANN, BOB, "bob.k@example.com")
        ]
    )
    await store.insert_groups(
        [
            {
                "org": org,
                "group_id": "g-eng",
                "display_name": "Engineering",
                "emails": ["eng@example.com"],
                "member_groups": [],
                "complete": 1,
                "synced_at": at,
            }
        ]
    )
    await alias_rows.write(
        [
            alias_rows.AliasRow(
                org,
                "bob",
                "bob.k@example.com",
                alias_rows.DIRECTORY,
                alias_rows.VERIFIED,
                "",
                None,
                1,
            )
        ]
    )


async def _live(org: str) -> dict[str, Any]:
    """What of the org's evidence still serves."""
    from server.auth import alias_rows
    from server.core.ch import get_client, sequential_reads
    from server.knowledge.domain.org_identity import ORG_NAMESPACE

    with sequential_reads():
        rows = await get_client().query_all(
            "SELECT source_id, `group` FROM loom.knowledge_group_members FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND NOT deleted "
            "AND `group` != '' ORDER BY source_id, `group`",
            params={"org": org, "ns": ORG_NAMESPACE},
        )
        people = await get_client().query_all(
            "SELECT state FROM loom.org_identity_people FINAL WHERE org = {org:String}",
            params={"org": org},
        )
        groups = await get_client().query_all(
            "SELECT emails FROM loom.org_identity_groups FINAL WHERE org = {org:String}",
            params={"org": org},
        )
    return {
        "memberships": [(r["source_id"], r["group"]) for r in rows],
        "people": sorted({str(r["state"]) for r in people}),
        "addresses": [e for r in groups for e in r["emails"]],
        "aliases": [
            a.address for a in await alias_rows.directory_aliases(org, after=("", ""), limit=10)
        ],
    }


@pytest.fixture
async def ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client

    if pg.enabled():
        pytest.skip("the directory alias rows are read from Postgres under its authority")
    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


async def test_known_address_answers_every_state_and_raises_on_an_unread_table(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the address lookup leaves out a person the directory listed, an
    address held only as a directory alias, a removed or an erased person, answers an
    unknown hash, or answers none for a table it could not read."""
    from server.core.datetimes import utc_now
    from server.knowledge.app import org_identity
    from server.knowledge.domain.org_identity import (
        ACTIVE,
        ERASED,
        REMOVED,
        address_hash,
    )
    from server.knowledge.store import org_identity as store

    org = unique_org("org-identity-known")
    at = utc_now()
    states = {
        "noaccount@example.com": ACTIVE,
        "alias@example.com": ACTIVE,
        "gone@example.com": REMOVED,
        "erased@example.com": ERASED,
    }
    await store.insert_people(
        [
            {
                "org": org,
                "address_sha256": address_hash(org, a),
                "state": state,
                "has_account": 0,
                "synced_at": at,
            }
            for a, state in states.items()
        ]
    )
    wanted = {address_hash(org, a) for a in [*states, "stranger@example.com"]}
    known = await org_identity.known_address(org, wanted)
    assert known == {address_hash(org, a) for a in states}

    async def unread(*_: Any, **__: Any) -> Any:
        raise OSError("the store did not answer")

    monkeypatch.setattr(type(ch), "query_all", unread)
    with pytest.raises(OSError):
        await org_identity.known_address(org, wanted)


async def test_a_removed_designated_sources_evidence_is_retired_by_the_next_pass(
    ch: Any, worker_source_org: Any
) -> None:
    """Fails when the retirement pass leaves a removed designated source's membership,
    person, group address or directory alias serving, or leaves its row holding the
    option, which every later pass would read again."""
    from server.code.app.index.pass_budget import PassBudget
    from server.core.datetimes import utc_now
    from server.knowledge.app import org_identity
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("org-identity-removed"))
    src = _source(org)
    await source_store.insert_assigned_source(src)
    await _evidence(org, utc_now() - timedelta(minutes=5))
    await source_store.insert_source(dataclasses.replace(src, active=False))
    assert (await _live(org))["memberships"]

    started = time.monotonic()
    done = await org_identity.retire_orphaned(
        PassBudget(started, started + 60), worker="knowledge_source_retire", actor="sync"
    )
    assert (done.cut, done.failed) == (False, 0)
    assert await _live(org) == {
        "memberships": [],
        "people": ["removed"],
        "addresses": [],
        "aliases": [],
    }
    latest = await source_store.latest_source(org, HOME, "people")
    assert latest is not None and not latest.active and not latest.org_identity
    assert org not in {s.org for s in await source_store.retired_org_identity_sources(limit=100)}


async def _remove(org: str, removal: str) -> None:
    """Remove the designated source's namespace `removal`'s way, then run the namespace
    erasure's retirement of its sources, as its saga does next; an `erasure` alone
    retires them."""
    from contextlib import AsyncExitStack, nullcontext

    from server.code.app import repo_admin
    from server.erasure.app import saga_steps
    from server.identity.app.namespace import delete_namespace

    if removal == "namespace.delete":
        assert (await delete_namespace(org, HOME)).sources_retired == ["people"]
    elif removal == "code.repo.remove":
        repo = SimpleNamespace(org=org, namespace=HOME, source="registry", label=HOME)
        async with AsyncExitStack() as recorded:
            _off, retired = await repo_admin._deactivate_branch(
                repo, requester="test", removal=nullcontext([]), recorded=recorded
            )
        assert retired == ["people"]
    await saga_steps._step_retire_knowledge_sources_by_ns(org, HOME)


@pytest.mark.parametrize("removal", ["namespace.delete", "code.repo.remove", "erasure"])
async def test_a_removal_of_the_designated_sources_namespace_leaves_the_pass_to_retire(
    ch: Any, worker_source_org: Any, removal: str
) -> None:
    """Fails when a namespace delete, a repository removal or a namespace erasure of the
    designated source's namespace retires the org's evidence itself, or leaves its
    inactive row without the option, so no pass retires the evidence and the directory
    aliases stay verified; when the next pass leaves a membership, a person, a group
    address or a directory alias serving, or the option on the row; or when a later pass
    reads the row again."""
    from server.auth import alias_rows
    from server.code.app.index.pass_budget import PassBudget
    from server.core.datetimes import utc_now
    from server.knowledge.app import org_identity
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("org-identity-namespace"))
    await source_store.insert_assigned_source(_source(org))
    await _evidence(org, utc_now() - timedelta(minutes=5))
    before = await _live(org)
    # Held so no retirement pass of a server on this store runs between the removal and
    # the reads that show it retired nothing.
    async with org_identity.designation_lease(org):
        await _remove(org, removal)
        assert await _live(org) == before
        latest = await source_store.latest_source(org, HOME, "people")
        assert latest is not None and not latest.active and latest.org_identity

    started = time.monotonic()
    done = await org_identity.retire_orphaned(
        PassBudget(started, started + 60), worker="knowledge_source_retire", actor="sync"
    )
    assert (done.cut, done.failed) == (False, 0)
    assert await _live(org) == {
        "memberships": [],
        "people": ["removed"],
        "addresses": [],
        "aliases": [],
    }
    assert await _alias_states(org) == {("bob", BOB2): (alias_rows.DIRECTORY, alias_rows.REMOVED)}
    latest = await source_store.latest_source(org, HOME, "people")
    assert latest is not None and not latest.active and not latest.org_identity
    assert org not in {s.org for s in await source_store.retired_org_identity_sources(limit=100)}


async def test_an_org_that_designated_another_since_retires_nothing(
    ch: Any, worker_source_org: Any
) -> None:
    """Fails when a removed source's retirement retires the evidence another designated
    source serves now; its first complete turn retires what its directory lacks."""
    from server.code.app.index.pass_budget import PassBudget
    from server.core.datetimes import utc_now
    from server.knowledge.app import org_identity
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("org-identity-replaced"))
    old = _source(org)
    await source_store.insert_assigned_source(old)
    await source_store.insert_source(dataclasses.replace(old, active=False))
    await source_store.insert_assigned_source(_source(org, "directory"))
    await _evidence(org, utc_now() - timedelta(minutes=5))
    before = await _live(org)

    started = time.monotonic()
    await org_identity.retire_orphaned(
        PassBudget(started, started + 60), worker="knowledge_source_retire", actor="sync"
    )
    assert await _live(org) == before
    latest = await source_store.latest_source(org, HOME, "people")
    assert latest is not None and not latest.org_identity


async def test_a_group_entry_reads_the_orgs_rows_by_id_and_by_address_only_if_trusted(
    ch: Any,
) -> None:
    """Fails when a declaring source's group entry is not admitted by the org's flattened
    row of the directory group its id names, is admitted by an address the source did not
    declare authoritative, or still matches an address once a complete turn dropped the
    group."""
    from server.core.datetimes import utc_now
    from server.knowledge.app import org_identity, source_access
    from server.knowledge.domain import group_cap
    from server.knowledge.domain.sources import GroupEvidence

    org = unique_org("org-identity-read")
    at = utc_now() - timedelta(minutes=5)
    await _evidence(org, at)
    key = ("acl-" + "1" * 24, str(uuid.uuid4()))

    async def admitted(entry: str, evidence: GroupEvidence) -> bool:
        rows, asked = await source_access.org_groups(
            org, [(*key, entry)], {key: evidence}, frozenset({ANN})
        )
        judged = group_cap.admission(rows, requested=asked, bound_s=lambda _k: 3600, now=utc_now())
        return entry in judged.groups.get(key, {})

    assert await admitted("g-eng", GroupEvidence("org"))
    assert not await admitted("eng@example.com", GroupEvidence("org"))
    assert await admitted("eng@example.com", GroupEvidence("org", True))
    assert not await admitted("Engineering", GroupEvidence("org", True))
    # A complete turn that no longer lists the group leaves its address matching nothing.
    await org_identity.retire(org, utc_now())
    assert not await admitted("eng@example.com", GroupEvidence("org", True))


async def test_a_user_erasures_rows_outrank_a_turns_and_its_rewrite_leaves_no_membership(
    ch: Any,
) -> None:
    """Fails when a turn's `active` row written after the erasure's `erased` one replaces
    it, or when a membership row still names the erased user after the rewrite."""
    from server.core.ch import sequential_reads
    from server.core.datetimes import utc_now
    from server.knowledge.app import org_identity
    from server.knowledge.domain.org_identity import ACTIVE, ERASED, address_hash
    from server.knowledge.store import org_identity as store

    org = unique_org("org-identity-erased")
    await _evidence(org, utc_now() - timedelta(minutes=5))
    assert await org_identity.write_erased(org, [ANN, "  "]) == 1
    # A turn that read the lists before the erasure lands its row after it.
    await store.insert_people(
        [
            {
                "org": org,
                "address_sha256": address_hash(org, ANN),
                "state": ACTIVE,
                "has_account": 1,
                "synced_at": utc_now(),
            }
        ]
    )
    assert await store.erased(org, [address_hash(org, ANN)]) == {address_hash(org, ANN)}
    assert await org_identity.rewrite_members(org, [ANN, "Ann@Example.com"]) == 2
    with sequential_reads():
        naming = await store.naming_keys(org, [ANN], after=("", ""), limit=10)
    assert naming == {}
    people = await store.people_of(org, [address_hash(org, ANN)])
    assert people[address_hash(org, ANN)]["state"] == ERASED


async def test_a_user_erasure_leaves_no_version_naming_the_user_after_a_racing_turn(
    ch: Any, worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the user erasure's step leaves an older version of an org identity
    membership row naming the user, which its census counts as residue; when it rewrites
    before the designated source's running turn has ended, so the row that turn lands once
    the step has read the running turns names the user; when it drops another member with
    the user; or when the user's people row is not `erased` at the top version."""
    import asyncio

    from server.core import leases
    from server.core.ch import get_client, sequential_reads
    from server.core.datetimes import utc_now
    from server.erasure.app import saga_steps, speaker_saga
    from server.erasure.store import census
    from server.knowledge.app import identity_stream, org_identity, speaker_documents
    from server.knowledge.domain.org_identity import (
        ERASED,
        ORG_NAMESPACE,
        TOP_VERSION,
        address_hash,
    )
    from server.knowledge.domain.sources import turn_lease_name
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("org-identity-user-erasure"))
    await source_store.insert_assigned_source(_source(org))
    at = utc_now() - timedelta(minutes=5)
    # Three turns' versions of each key's row naming Ann.
    for turn in range(3):
        for key in (org_identity.org_key(org), org_identity.direct_key(org)):
            await identity_stream.write_keyed(
                key, {"g-eng": [ANN, BOB]}, at + timedelta(seconds=turn), capped=False
            )
    read = asyncio.Event()
    running_turns = speaker_documents.running_turns

    async def read_running(org_: str, namespaces: Any) -> Any:
        found = await running_turns(org_, namespaces)
        read.set()
        return found

    monkeypatch.setattr(speaker_documents, "running_turns", read_running)
    monkeypatch.setattr(speaker_saga, "TURN_WAIT_POLL_S", 0.05)
    # A turn holding its lease, which read the keep-out lists before the erasure's
    # `erased` rows, lands a row naming Ann once the step has read the running turns.
    async with leases.cluster_lease(turn_lease_name(org, HOME, "people"), ttl_s=60.0):
        step = asyncio.create_task(saga_steps._step_rewrite_org_identity_members_by_user(org, ANN))
        await read.wait()
        await identity_stream.write_keyed(
            org_identity.org_key(org), {"g-ops": [ANN]}, utc_now(), capped=False
        )
        assert not step.done()
    assert await step > 0

    spellings = await saga_steps.census_spellings(org, "user_id", ANN)
    residue = await census.table_residue(org, "user_id", ANN, spellings=spellings, contact_keys=[])
    assert residue["loom.knowledge_group_members"] == 0
    with sequential_reads():
        rows = await get_client().query_all(
            "SELECT source_id, `group`, members FROM loom.knowledge_group_members FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND `group` != '' "
            "ORDER BY source_id, `group`",
            params={"org": org, "ns": ORG_NAMESPACE},
        )
        people = await get_client().query_all(
            "SELECT state, version FROM loom.org_identity_people FINAL "
            "WHERE org = {org:String} AND address_sha256 = {sha:String}",
            params={"org": org, "sha": address_hash(org, ANN)},
        )
    assert {(r["source_id"], r["group"]): list(r["members"]) for r in rows} == {
        ("org-identity", "g-eng"): [BOB],
        ("org-identity", "g-ops"): [],
        ("org-identity-direct", "g-eng"): [BOB],
    }
    assert [(r["state"], int(r["version"])) for r in people] == [(ERASED, TOP_VERSION)]


async def test_a_page_writes_nothing_for_an_erased_person(ch: Any) -> None:
    """Fails when a turn's page, which reads the keep-out lists under the sources lease
    right before it inserts, writes an erased person into a group's members or a people
    row, or misses them in its count."""
    from types import SimpleNamespace

    from server.core.datetimes import to_whole_ms, utc_now
    from server.knowledge.app import identity_stream, org_identity
    from server.knowledge.domain.org_identity import address_hash
    from server.knowledge.store import org_identity as store

    org = unique_org("org-identity-page")
    src = dataclasses.replace(_source(org), version=1)
    await org_identity.write_erased(org, [ANN])

    async def prove() -> Any:
        return src

    def user(address: str) -> Any:
        return SimpleNamespace(
            id=address, email=address, email_verified=True, emails=[], active=True
        )

    group = SimpleNamespace(
        id="g-eng", members=[ANN, BOB], complete=True, display_name="", emails=[], member_groups=[]
    )
    written = identity_stream.Written()
    at = to_whole_ms(utc_now())
    page = await org_identity.write_page(
        src, [user(ANN), user(BOB)], [group], at, written, room=10, prove=prove
    )
    assert (page.kept_out, page.unread) == (1, False)
    own = await store.direct_members(org, ["g-eng"], at)
    assert own == {"g-eng": [BOB]}
    people = await store.people_of(org, [address_hash(org, a) for a in (ANN, BOB)])
    assert {h: r["state"] for h, r in people.items()} == {
        address_hash(org, ANN): "erased",
        address_hash(org, BOB): "active",
    }


async def test_a_page_of_thousands_of_addresses_loads_whole(ch: Any) -> None:
    """Fails when a write's keep-out read binds a page's address hashes in one parameter,
    which ClickHouse refuses past its field limit: the write would insert nothing, and no
    turn of a large directory would end complete."""
    from server.core.ch import get_client, sequential_reads
    from server.core.datetimes import to_whole_ms, utc_now
    from server.knowledge.app import identity_stream, org_identity
    from server.knowledge.domain.org_identity import ORG_NAMESPACE, ORG_SOURCE_ID
    from server.knowledge.store import org_identity as store

    org = unique_org("org-identity-large")
    src = dataclasses.replace(_source(org), version=1)
    members = [f"person-{i:04d}@example.com" for i in range(3000)]
    await org_identity.write_erased(org, [members[0]])

    async def prove() -> Any:
        return src

    at = to_whole_ms(utc_now())
    written = identity_stream.Written()
    page = await org_identity.write_page(
        src, [], [_group("g-all", *members)], at, written, room=10, prove=prove
    )
    ended = await org_identity.end_turn(src, at, whole=False, prove=prove)
    assert not page.unread and not ended.unread
    assert await store.direct_members(org, ["g-all"], at) == {"g-all": members[1:]}
    with sequential_reads():
        flat = await get_client().query_all(
            "SELECT members FROM loom.knowledge_group_members FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND source_id = {sid:String} AND `group` = 'g-all'",
            params={"org": org, "ns": ORG_NAMESPACE, "sid": ORG_SOURCE_ID},
        )
    assert [r["members"] for r in flat] == [members[1:]]


async def test_a_page_and_a_turns_end_after_a_clear_are_refused_by_their_proof(
    ch: Any, worker_source_org: Any
) -> None:
    """Fails when a write of the designated source's turn that proves itself after a clear
    inserts a membership, a person or a directory alias: the clear writes the option off
    under the sources lease each write proves the turn under."""
    from server.core.datetimes import to_whole_ms, utc_now
    from server.core.errors import ClaimLostError
    from server.knowledge.app import identity_stream, org_identity
    from server.knowledge.store import org_identity as store
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("org-identity-clear"))
    src = _source(org)
    await source_store.insert_assigned_source(src)
    await _accounts(ch, org, "bob")
    prove = _prover(org)
    at = to_whole_ms(utc_now())
    written = identity_stream.Written()
    await org_identity.write_page(
        src, [_user(BOB, BOB2)], [_group("g-eng", BOB)], at, written, room=10, prove=prove
    )
    assert await store.direct_members(org, ["g-eng"], at) == {"g-eng": [BOB]}
    assert (await _live(org))["aliases"] == [BOB2]

    await org_identity.clear(org)
    cleared = {"memberships": [], "people": ["removed"], "addresses": [], "aliases": []}
    assert await _live(org) == cleared
    with pytest.raises(ClaimLostError):
        await org_identity.write_page(
            src, [_user(BOB, BOB2)], [_group("g-eng", BOB)], at, written, room=10, prove=prove
        )
    with pytest.raises(ClaimLostError):
        await org_identity.end_turn(src, at, whole=True, prove=prove)
    assert await _live(org) == cleared


async def test_a_replace_keeps_the_old_directory_until_the_new_sources_first_complete_turn(
    ch: Any, worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a replace leaves the old source designated, retires the old directory
    before the new source's first complete turn, lets a page of the old source's turn
    write after it, or when that complete turn leaves a group, a person or a directory
    alias the new directory lacks."""
    from server.core.datetimes import to_whole_ms, utc_now
    from server.core.errors import ClaimLostError
    from server.knowledge.app import identity_stream, org_identity
    from server.knowledge.domain.org_identity import DIRECT_SOURCE_ID, ORG_SOURCE_ID
    from server.knowledge.store import sources as source_store

    # Every process of this test's store reads the option.
    monkeypatch.setattr(org_identity.machines, "require_fleet", AsyncMock())
    org = worker_source_org(unique_org("org-identity-replace"))
    old, new = _source(org), _source(org, "directory", designated=False)
    for src in (old, new):
        await source_store.insert_assigned_source(src)
    await _accounts(ch, org, "ann", "bob")
    first = to_whole_ms(utc_now() - timedelta(minutes=5))
    await _whole_turn(
        old, first, [_user(ANN), _user(BOB, BOB2)], [_group("g-eng", ANN), _group("g-old", BOB)]
    )
    before = await _live(org)
    assert before["aliases"] == [BOB2]
    assert {g for _, g in before["memberships"]} == {"g-eng", "g-old"}

    await org_identity.designate(org, HOME, "directory")
    designated = await org_identity.source_of(org)
    assert designated is not None and designated.name == "directory"
    assert await _live(org) == before
    with pytest.raises(ClaimLostError):
        await org_identity.write_page(
            old,
            [_user(BOB, BOB2)],
            [_group("g-old", ANN, BOB)],
            to_whole_ms(utc_now()),
            identity_stream.Written(),
            room=10,
            prove=_prover(org, "people"),
        )
    assert await _live(org) == before

    await _whole_turn(designated, to_whole_ms(utc_now()), [_user(ANN)], [_group("g-eng", ANN)])
    assert await _live(org) == {
        "memberships": sorted([(DIRECT_SOURCE_ID, "g-eng"), (ORG_SOURCE_ID, "g-eng")]),
        "people": ["active", "removed"],
        "addresses": [],
        "aliases": [],
    }


async def test_a_page_claims_its_aliases_under_two_leases_in_one_check(
    ch: Any, worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page holds more than the org's alias lease and then the sources lease,
    checks its aliases in more than two statements, gives an address two records list to
    either person, gives a person more directory aliases than the limit, or keeps a person
    at the limit from swapping one address for another in one page."""
    from server.auth import alias_rows
    from server.core.datetimes import to_whole_ms, utc_now
    from server.knowledge.app import identity_stream, org_identity
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("org-identity-aliases"))
    src = _source(org)
    await source_store.insert_assigned_source(src)
    await _accounts(ch, org, "ann", "bob", "cal")
    leases: dict[str, Any] = {"now": 0, "most": 0, "order": []}

    def counted(name: str, real: Any) -> Any:
        @asynccontextmanager
        async def held(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
            async with real(*args, **kwargs):
                leases["order"].append(name)
                leases["now"] += 1
                leases["most"] = max(leases["most"], leases["now"])
                try:
                    yield
                finally:
                    leases["now"] -= 1

        return held

    monkeypatch.setattr(alias_rows, "claim_lease", counted("alias", alias_rows.claim_lease))
    monkeypatch.setattr(
        org_identity.source_ops,
        "sources_lease",
        counted("sources", org_identity.source_ops.sources_lease),
    )
    statements: list[str] = []
    real_query = type(ch).query_all

    async def query_all(self: Any, query: str, *args: Any, **kwargs: Any) -> Any:
        statements.append(query)
        return await real_query(self, query, *args, **kwargs)

    checks: list[int] = []
    real_rows = alias_rows.directory_rows

    async def directory_rows(*args: Any) -> Any:
        start = len(statements)
        try:
            return await real_rows(*args)
        finally:
            checks.append(len(statements) - start)

    monkeypatch.setattr(type(ch), "query_all", query_all)
    monkeypatch.setattr(alias_rows, "directory_rows", directory_rows)

    shared = "shared@example.com"
    cal = [f"cal.{n:02}@example.com" for n in range(1, 12)]
    written = identity_stream.Written()
    users = [_user(ANN, shared), _user(BOB, shared), _user("cal@example.com", *cal)]
    first = to_whole_ms(utc_now())
    await org_identity.write_page(src, users, [], first, written, room=10, prove=_prover(org))
    assert (leases["order"], leases["most"], checks) == (["alias", "sources"], 2, [2])
    # Both records lose the address they share, and Cal's eleventh is past the limit.
    assert written.users_refused == 3
    held = await alias_rows.directory_aliases(org, after=("", ""), limit=100)
    assert [(a.person, a.address) for a in held] == [("cal", a) for a in cal[:10]]

    # Cal, at the limit, swaps the tenth address for another in one page.
    swapped = [*cal[:9], "cal.new@example.com"]
    written = identity_stream.Written()
    again = to_whole_ms(utc_now())
    await org_identity.write_page(
        src, [_user("cal@example.com", *swapped)], [], again, written, room=10, prove=_prover(org)
    )
    assert written.users_refused == 0
    held = await alias_rows.directory_aliases(org, after=("", ""), limit=100)
    assert [a.address for a in held] == sorted(swapped)
    states = await _alias_states(org)
    assert states[("cal", cal[9])] == (alias_rows.DIRECTORY, alias_rows.REMOVED)
    assert ("ann", shared) not in states and ("bob", shared) not in states


async def test_an_address_another_record_lists_now_leaves_its_old_holder(
    ch: Any, worker_source_org: Any
) -> None:
    """Fails when a person whose record left the directory keeps a directory alias because
    another record lists its address now: the address's people row is keyed by address
    alone, so only a page's proof of the (person, address) pair keeps the alias. The
    other record's claim, refused while the alias stood, passes at the next turn."""
    from server.auth import alias_rows
    from server.core.datetimes import to_whole_ms, utc_now
    from server.knowledge.store import sources as source_store

    org = worker_source_org(unique_org("org-identity-moved"))
    src = _source(org)
    await source_store.insert_assigned_source(src)
    await _accounts(ch, org, "ann", "bob")
    moved = "team@example.com"
    now = utc_now()
    await _whole_turn(src, to_whole_ms(now - timedelta(minutes=10)), [_user(ANN, moved)], [])
    assert (await _alias_states(org))[("ann", moved)] == (alias_rows.DIRECTORY, alias_rows.VERIFIED)

    # Ann leaves the directory, her account still active, and Bob's record lists the address.
    await _whole_turn(src, to_whole_ms(now - timedelta(minutes=5)), [_user(BOB, moved)], [])
    states = await _alias_states(org)
    assert states[("ann", moved)] == (alias_rows.DIRECTORY, alias_rows.REMOVED)
    assert ("bob", moved) not in states

    await _whole_turn(src, to_whole_ms(now), [_user(BOB, moved)], [])
    assert (await _alias_states(org))[("bob", moved)] == (alias_rows.DIRECTORY, alias_rows.VERIFIED)


async def test_a_retirement_leaves_an_alias_rewritten_since_its_pick(ch: Any) -> None:
    """Fails when a retirement page writes `removed` over a directory alias an admin's
    re-entry rewrote between the page's pick and its write, or leaves one unchanged since
    its pick."""
    from server.auth import alias_rows

    org = unique_org("org-identity-unchanged")
    await alias_rows.write(
        [
            alias_rows.AliasRow(
                org, "bob", address, alias_rows.DIRECTORY, alias_rows.VERIFIED, "", None, 1
            )
            for address in (BOB2, "bob.m@example.com")
        ]
    )
    picked = await alias_rows.directory_aliases(org, after=("", ""), limit=10)
    assert [a.address for a in picked] == [BOB2, "bob.m@example.com"]
    # An admin enters one of them again after the pick: the row is the admin's now.
    await alias_rows.write(
        [
            dataclasses.replace(
                picked[0],
                origin=alias_rows.ADMIN,
                state=alias_rows.PENDING,
                entered_by="ops",
                version=picked[0].version + 1,
            )
        ]
    )
    assert await alias_rows.remove_unchanged(org, picked) == 1
    assert await _alias_states(org) == {
        ("bob", BOB2): (alias_rows.ADMIN, alias_rows.PENDING),
        ("bob", "bob.m@example.com"): (alias_rows.DIRECTORY, alias_rows.REMOVED),
    }


async def test_under_postgres_a_retirement_leaves_an_alias_rewritten_since_its_pick() -> None:
    """Fails when, under the Postgres authority, a retirement page's locked re-read writes
    `removed` over a directory alias an admin's re-entry rewrote between the page's pick
    and its write, or leaves one unchanged since its pick; or when its write does not move
    the org's grants generation by one, or a page whose picks all changed moves it."""
    from server.core import pg

    pg.enabled() or pytest.skip("the Postgres authority's alias rows")
    from server.auth import alias_rows, pg_alias_rows
    from server.core import grant_cache, pg_generations
    from tests.integration import _in_process

    async with _in_process.stores():
        org = unique_org("org-identity-unchanged-pg")
        await alias_rows.write(
            [
                alias_rows.AliasRow(
                    org, "bob", address, alias_rows.DIRECTORY, alias_rows.VERIFIED, "", None, 1
                )
                for address in (BOB2, "bob.m@example.com")
            ]
        )
        picked = await alias_rows.directory_aliases(org, after=("", ""), limit=10)
        assert [a.address for a in picked] == [BOB2, "bob.m@example.com"]
        entered = dataclasses.replace(
            picked[0],
            origin=alias_rows.ADMIN,
            state=alias_rows.PENDING,
            entered_by="ops",
            version=picked[0].version + 1,
        )
        await alias_rows.write([entered])
        generation = await pg_generations.current(grant_cache.GRANTS, org)
        assert await alias_rows.remove_unchanged(org, picked) == 1
        assert await pg_generations.current(grant_cache.GRANTS, org) == generation + 1
        # Every pick has changed since: the page writes nothing and moves nothing.
        assert await alias_rows.remove_unchanged(org, picked) == 0
        assert await pg_generations.current(grant_cache.GRANTS, org) == generation + 1
        rows = await pg_alias_rows.held(None, org, [BOB2, "bob.m@example.com"], ["bob"])
        by_address = {r.address: r for r in map(alias_rows.AliasRow.of, rows)}
        removed = by_address["bob.m@example.com"]
        assert removed.version > picked[1].version
        assert by_address == {
            BOB2: entered,
            "bob.m@example.com": dataclasses.replace(
                picked[1], state=alias_rows.REMOVED, version=removed.version
            ),
        }


async def test_the_dry_run_counts_the_copies_and_members_the_directory_adds(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the group evidence dry run's statements miss a group the source's copies
    name that the directory matches by id or, only from an authoritative directory, by
    address, count another source's copies, count a member the source's own evidence
    already holds as one the directory adds, or cut the named entries before matching them,
    which drops a match named less often than entries the directory does not hold."""
    from server.core import request_work
    from server.core.datetimes import utc_now
    from server.core.naming import new_mirror_name
    from server.knowledge.app import identity_stream, org_identity
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.domain.sources import MIRRORED_ACCESS, GroupEvidence, source_id_tag
    from server.knowledge.store import group_members as group_store
    from tests.integration._mirrored_copy import document

    org = unique_org("org-identity-preview")
    at = utc_now() - timedelta(minutes=5)
    await _evidence(org, at)
    mirror = new_mirror_name()
    src = _source(org, "decks", designated=False, access=MIRRORED_ACCESS)
    # g-ops, which the directory does not hold, is named more often than either match.
    copies = {
        "deck:1": ("g-eng", "eng@example.com", "g-ops"),
        "deck:2": ("g-eng", "g-ops"),
        "deck:3": ("g-ops",),
    }
    for uri, groups in copies.items():
        await document(
            org,
            mirror,
            f"{uri}#{src.source_id}",
            f"text of {uri}",
            title=uri,
            access_json=to_json(AccessList(groups=groups)),
            tags=(source_id_tag(src.source_id),),
        )
    # Another source's copy in the same mirror is not counted.
    await document(
        org,
        mirror,
        "deck:9#other",
        "text of another source's copy",
        title="deck:9",
        access_json=to_json(AccessList(groups=("g-eng",))),
        tags=(source_id_tag(str(uuid.uuid4())),),
    )
    # The source's own evidence of g-eng already holds Bob.
    own = identity_stream.GroupKey(org, mirror, src.source_id, src.name)
    version = await group_store.version_for(org, mirror, src.source_id)
    await group_store.insert([group_store.membership_row(own, "g-eng", [BOB], at, version)])

    async def live_mirror(org_: str, namespace: str) -> str:
        return mirror

    monkeypatch.setattr(org_identity.mirrors, "live_mirror", live_mirror)
    by_id = org_identity.EvidenceGroup("g-eng", "g-eng", "id", 2, 2, 1)
    by_address = org_identity.EvidenceGroup("eng@example.com", "g-eng", "email", 1, 2, 2)
    # The dry run reads the mirror on a request marked as reading one, as an op call is.
    with request_work.bind(request_work.RequestWork()):
        shown = await org_identity.evidence_preview(src, GroupEvidence("org"), limit=1)
        assert shown.designated is None
        assert (shown.groups, shown.matched) == ([by_id], 1)
        trusted = GroupEvidence("org", True)
        shown = await org_identity.evidence_preview(src, trusted, limit=10)
        assert (shown.groups, shown.matched) == ([by_id, by_address], 2)
        shown = await org_identity.evidence_preview(src, trusted, limit=1)
        assert (shown.groups, shown.matched) == ([by_id], 2)


async def test_under_the_postgres_authority_a_turn_and_a_removal_run_on_its_rows(
    worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, under the Postgres authority, a designation, a page's persons and
    directory aliases, a whole turn's retirement of an alias its directory dropped, the
    stale count, the read of a declaring source's group evidence, or a namespace delete,
    its erasure's source steps and the retirement pass misses that authority's source,
    account or alias rows, or the delete or those steps retire the evidence or drop the
    option from the inactive row."""
    from server.core import pg

    pg.enabled() or pytest.skip("the Postgres authority's source, account and alias rows")
    from server.code.app.index.pass_budget import PassBudget
    from server.core.datetimes import to_whole_ms, utc_now
    from server.erasure.app import saga_steps
    from server.identity.app.namespace import delete_namespace
    from server.knowledge.app import org_identity
    from server.knowledge.domain.sources import (
        MIRRORED_ACCESS,
        GroupEvidence,
        group_evidence_value,
    )
    from server.knowledge.store import source_access as access_store
    from server.knowledge.store import sources as source_store
    from tests.integration import _in_process

    # Every process of this test's store reads the option.
    monkeypatch.setattr(org_identity.machines, "require_fleet", AsyncMock())
    async with _in_process.stores() as ch:
        org = worker_source_org(unique_org("org-identity-pg"))
        trusting = GroupEvidence("org", True)
        for src in (
            _source(org),
            _source(org, "directory", designated=False),
            _source(org, "decks", designated=False, access=MIRRORED_ACCESS, evidence=trusting),
        ):
            await source_store.insert_assigned_source(src)
        await _accounts(ch, org, "ann", "bob")
        await org_identity.designate(org, HOME, "directory")
        designated = await org_identity.source_of(org)
        assert designated is not None and designated.name == "directory"

        first = to_whole_ms(utc_now() - timedelta(minutes=5))
        await _whole_turn(
            designated,
            first,
            [_user(ANN), _user(BOB, BOB2)],
            [_group("g-eng", ANN), _group("g-old", BOB)],
        )
        assert (await _live(org))["aliases"] == [BOB2]
        # Bob leaves the directory: the next whole turn retires his directory alias through
        # the authority's page of them and its locked re-read.
        await _whole_turn(designated, to_whole_ms(utc_now()), [_user(ANN)], [_group("g-eng", ANN)])
        assert (await _live(org))["aliases"] == []
        # Every org's designated sources share the count: here only its statement is read.
        assert await org_identity.stale_sources() >= 0
        (decks,) = [
            r for r in await access_store.active_sources(org, [HOME]) if r["name"] == "decks"
        ]
        assert group_evidence_value(str(decks["group_evidence"])) == trusting

        # The namespace delete and its erasure's steps over the authority's source rows
        # retire nothing of the evidence and leave the option on the inactive row.
        served = await _live(org)
        async with org_identity.designation_lease(org):
            removed = await delete_namespace(org, HOME)
            assert removed.sources_retired == ["decks", "directory", "people"]
            await saga_steps._step_retire_pg_knowledge_sources_by_ns(org, HOME)
            await saga_steps._step_retire_knowledge_sources_by_ns(org, HOME)
            assert await _live(org) == served
            held = await source_store.latest_source(org, HOME, "directory")
            assert held is not None and not held.active and held.org_identity
        started = time.monotonic()
        done = await org_identity.retire_orphaned(
            PassBudget(started, started + 60), worker="knowledge_source_retire", actor="sync"
        )
        assert (done.cut, done.failed) == (False, 0)
        assert await _live(org) == {
            "memberships": [],
            "people": ["removed"],
            "addresses": [],
            "aliases": [],
        }
        latest = await source_store.latest_source(org, HOME, "directory")
        assert latest is not None and not latest.active and not latest.org_identity
