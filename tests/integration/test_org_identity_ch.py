"""The org identity source's statements and passes in this process, on a real ClickHouse:
the mail guard's lookup answers every state and raises on an unread table; the
retirement pass retires a removed designated source's memberships, people, groups and
directory aliases and rewrites its row without the option, and retires nothing for an
org that designated another since; a directory group a complete turn dropped matches no
address; a group entry of a source declaring the org's evidence is judged by the org's
rows; and a user erasure's `erased` rows outrank a turn's and its rewrite leaves no
membership naming the user."""

from __future__ import annotations

import dataclasses
import os
import time
import uuid
from datetime import timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

HOME = "fleet-scout"
ANN, BOB = "ann@example.com", "bob@example.com"


def _source(org: str, name: str = "people") -> Any:
    """An assigned source of `org` streaming its users and groups, designated the org's
    identity source."""
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )
    from server.knowledge.domain.sources import NAMESPACE_ACCESS

    return encode_assigned_source(
        org=org,
        namespace=HOME,
        name=name,
        source_id=str(uuid.uuid4()),
        worker_subject="sa:fleet:scout",
        registrant="host-control",
        access=NAMESPACE_ACCESS,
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
        org_identity=True,
    )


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
    """Fails when the mail guard's lookup leaves out a person the directory listed, an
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
        naming = await store.members_naming(org, [ANN])
    assert naming == []
    people = await store.people_of(org, [address_hash(org, ANN)])
    assert people[address_hash(org, ANN)]["state"] == ERASED


async def test_a_page_writes_nothing_for_an_erased_person(ch: Any) -> None:
    """Fails when a turn's page, which reads the keep-out lists under the sources lease
    right before it inserts, writes an erased person into a group's members or a people
    row, or misses them in its count."""
    from types import SimpleNamespace

    from server.core.datetimes import to_millis, utc_now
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
    at = to_millis(utc_now())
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
