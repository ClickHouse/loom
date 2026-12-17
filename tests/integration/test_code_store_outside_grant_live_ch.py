"""A member shares its store only while every grant on it names one of the org's own
principals, read on ClickHouse (server/identity/app/org_rule_readers.py, through
server/code/store/index/content_store.py).

A grant to a live principal of another org, or to a subject no row names, admits a
reader the org rule does not. The member then reads none of the store's rows: its chunk
reads answer INDEXING until it holds content of its own. A grant to a principal that can
no longer authenticate (an account deactivated or deleted, a service account revoked or
expired, of this org or another) reads nothing: it is neither inside nor outside.
Each case builds the members first and reads through the store, then grants, then reads
again, so a grant that came after the build is what the read answers to.

A pinned member never read through the store: it reads rows of its own, and an outside
grant on it leaves its reads and its siblings' as they were.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app.index import (
    repo_registry,
    store_publish,
    store_sweep,
)
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import move as store_move
from server.code.app.index.store_control.keeper import pin as store_pin
from server.code.app.index.store_control.keeper import registry
from server.code.domain.index import repos
from server.code.store.index import content_store
from server.core import grant_cache
from server.core.errors import IndexingError
from server.core.repo_base import _default_client
from server.identity.app import org_rule_readers
from server.identity.store import grants as grants_repo
from server.settings import settings
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration import _store_world as sw
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

OUTSIDERS = ["bob@other.test", "sa:other-bot", "nobody@acme.test"]


@pytest.fixture
async def world(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[sw.World]:
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    name = unique_org("store-grant")
    other = f"{name}-other"
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)

    def account(org: str, namespace: str, owner: str) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": namespace,
            "owner_email": owner,
            "contact_email": owner,
            "active": True,
            "created_at": now,
            "updated_at": now,
            "released_aliases": [],
            "password_hash": "",
        }

    await client.insert(
        "loom.namespaces",
        [account(name, "alice", "alice@acme.test"), account(other, "bob", "bob@other.test")],
    )
    sa = {"name": "bot", "created_by": "alice@acme.test", "created_at": now, "version": 1}
    await client.insert(
        "loom.service_accounts",
        [
            {**sa, "org": name, "sa_subject": "sa:acme-bot"},
            {**sa, "org": other, "sa_subject": "sa:other-bot"},
        ],
    )

    async def org_readable(org: str, ns: str) -> bool:
        return True

    async def unrestricted(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", org_readable)
    monkeypatch.setattr("server.identity.app.namespace_classification.is_restricted", unrestricted)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    # Every live process has read each registry write (a toggle holds its member's entry
    # lease until then).
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    # A pin, an unpin and a move wait for a fleet that reads stores: this one does.
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    try:
        yield await sw.build(name, 2)
    finally:
        sw.reset()
        for table in ("loom.namespaces", "loom.service_accounts", "loom.namespace_grants"):
            for partition in (name, other):
                await client.execute(
                    f"ALTER TABLE {table} DROP PARTITION {{p:String}}", params={"p": partition}
                )


async def _grant(w: sw.World, ns: str, subject: str, status: str = "active") -> None:
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    # Through the grant path, which announces the change: the share rule keeps its grant
    # read between chunk reads and drops it on every announced write.
    await grants_repo.insert_row(
        {
            "org": w.org,
            "namespace": ns,
            "subject": subject,
            "role": "viewer",
            "status": status,
            "granted_at": now,
            "granted_by": "alice@acme.test",
            "revoked_at": now if status != "active" else None,
            "version": time.time_ns(),
        }
    )


async def _answers_indexing(w: sw.World, ns: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(IndexingError):
        await sw.reads(w, ns, monkeypatch)
    with pytest.raises(IndexingError):
        await content_store.chunk_source(w.org, ns)


async def test_the_orgs_own_principals_read_through_the_store(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w, member = world, world.members[0]
    await _grant(w, member, "alice@acme.test")
    await _grant(w, member, "sa:acme-bot")
    assert await grants_repo.org_principals(
        w.org, ["Alice@Acme.test", "sa:acme-bot", "bob@other.test", "sa:other-bot"]
    ) == {"alice@acme.test", "sa:acme-bot"}
    assert not await org_rule_readers.outside_grant(w.org, member)
    assert (await content_store.chunk_source(w.org, member)).shared
    sw.assert_serves(await sw.reads(w, member, monkeypatch), member)


@pytest.mark.parametrize("subject", OUTSIDERS)
async def test_a_grant_after_the_build_to_a_principal_of_another_org_stops_the_store_reads(
    world: sw.World, monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    w = world
    member, sibling = w.members
    await _grant(w, member, "alice@acme.test")
    # Built and read: the member is served through the store, as is its sibling.
    assert (await content_store.chunk_source(w.org, member)).shared
    served = await sw.reads(w, member, monkeypatch)
    sw.assert_serves(served, member)
    sibling_served = await sw.reads(w, sibling, monkeypatch)
    sw.assert_serves(sibling_served, sibling)

    await _grant(w, member, subject)
    assert await org_rule_readers.outside_grant(w.org, member)
    # The next read answers INDEXING: search, grep, and every chunk read, for every reader.
    await _answers_indexing(w, member, monkeypatch)
    # The sibling holds no such grant and is served as before.
    assert await sw.reads(w, sibling, monkeypatch) == sibling_served

    # The grant revoked, the member shares the store again, with no state to clear.
    await _grant(w, member, subject, status="revoked")
    assert not await org_rule_readers.outside_grant(w.org, member)
    assert await sw.reads(w, member, monkeypatch) == served


async def test_a_member_the_rule_has_turned_away_still_reads_its_rows_to_build_them(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heal of a branch seeded into a store reads the rows it is writing
    (`live_chunks_for_path`); a read of the branch from outside the build is the reader's
    and answers INDEXING, the build's own never does, and the release reaches that one
    namespace in that block only."""
    w = world
    member, sibling = w.members
    await _grant(w, member, "alice@acme.test")
    await _grant(w, member, "bob@other.test")
    await _grant(w, sibling, "bob@other.test")
    path, _ = sw.own_file(member)
    model = w.embedder.model_name

    async def rows(ns: str) -> list[dict[str, Any]]:
        return await w.repo.live_chunks_for_path(w.org, ns, path, model)

    await _answers_indexing(w, member, monkeypatch)
    with content_store.own_build(w.org, member):
        assert content_store.is_building(w.org, member)
        assert {r["path"] for r in await rows(member)} == {path}
        # Another namespace is a reader's, and the plain read of the store view answers.
        with pytest.raises(IndexingError):
            await rows(sibling)
    assert not content_store.is_building(w.org, member)
    with pytest.raises(IndexingError, match="outside the org rule"):
        await rows(member)
    # Reads through the ops stay the reader's, build or not.
    with content_store.own_build(w.org, sibling):
        await _answers_indexing(w, member, monkeypatch)


async def _account(org: str, owner: str, *, active: bool = True) -> None:
    """A person's directory row; `active` false is a deactivated or deleted account."""
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    await _default_client().insert(
        "loom.namespaces",
        [
            {
                "org": org,
                "namespace": owner.split("@", 1)[0],
                "owner_email": owner,
                "contact_email": owner,
                "active": active,
                "created_at": now,
                "updated_at": now,
                "released_aliases": [],
                "password_hash": "",
            }
        ],
    )


async def _service_account(w: sw.World, org: str, subject: str, **fields: Any) -> None:
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    await _default_client().insert(
        "loom.service_accounts",
        [
            {
                "org": org,
                "name": subject.split(":", 1)[1],
                "sa_subject": subject,
                "created_by": "alice@acme.test",
                "created_at": now,
                "version": time.time_ns(),
                **fields,
            }
        ],
    )


async def test_a_grant_to_a_revoked_or_expired_service_account_of_the_org_is_not_outside(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A migration token's principal is revoked once the work is done; its grants stay on
    the entries it adopted. Nobody can act as it, so the member keeps its store."""
    w, member = world, world.members[0]
    past = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    await _grant(w, member, "alice@acme.test")
    await _service_account(w, w.org, "sa:acme-migrate", revoked_at=past)
    await _service_account(w, w.org, "sa:acme-lapsed", expires_at=past)
    for subject in ("sa:acme-migrate", "sa:acme-lapsed"):
        await _grant(w, member, subject)
        assert not await org_rule_readers.outside_grant(w.org, member), subject
    assert (await content_store.chunk_source(w.org, member)).shared
    sw.assert_serves(await sw.reads(w, member, monkeypatch), member)


async def test_a_live_platform_administrator_account_is_not_outside_but_other_live_accounts_are(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The org rule admits a platform administrator of any org (`authz._standard_code_read`),
    so its grant brings no reader the rule does not show the content to. A plain live
    service account of another org, and a subject no row names, do."""
    w, member = world, world.members[0]
    await _grant(w, member, "alice@acme.test")
    await _service_account(w, f"{w.org}-other", "sa:ops-root", roles=["platform_admin"])
    await _grant(w, member, "sa:ops-root")
    assert not await org_rule_readers.outside_grant(w.org, member)
    await _service_account(w, f"{w.org}-other", "sa:other-plain", roles=["admin"])
    await _grant(w, member, "sa:other-plain")
    assert await org_rule_readers.outside_grant(w.org, member)
    await _grant(w, member, "sa:other-plain", status="revoked")
    assert not await org_rule_readers.outside_grant(w.org, member)
    # A subject no row names may be created, or sign in, later: it stays outside.
    await _grant(w, member, "sa:never-existed")
    assert await org_rule_readers.outside_grant(w.org, member)
    await _answers_indexing(w, member, monkeypatch)


async def test_a_grant_to_a_deactivated_or_deleted_account_of_the_org_is_not_outside(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w, member = world, world.members[0]
    await _grant(w, member, "alice@acme.test")
    await _account(w.org, "gone@acme.test", active=False)
    await _grant(w, member, "gone@acme.test")
    assert not await org_rule_readers.outside_grant(w.org, member)
    assert (await content_store.chunk_source(w.org, member)).shared
    sw.assert_serves(await sw.reads(w, member, monkeypatch), member)


async def test_a_grant_to_a_disabled_principal_of_another_org_does_not_isolate_the_branch(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disabled means no live row names it anywhere: a person whose account is deactivated,
    a service account revoked or expired, in an org other than this one."""
    w, member = world, world.members[0]
    other = f"{w.org}-other"
    past = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    await _grant(w, member, "alice@acme.test")
    await _account(other, "carol@other.test", active=False)
    await _service_account(w, other, "sa:other-revoked", revoked_at=past)
    await _service_account(w, other, "sa:other-lapsed", expires_at=past)
    await _service_account(w, other, "sa:other-old-root", roles=["platform_admin"], revoked_at=past)
    for subject in ("carol@other.test", "sa:other-revoked", "sa:other-lapsed", "sa:other-old-root"):
        await _grant(w, member, subject)
        assert not await org_rule_readers.outside_grant(w.org, member), subject
    assert (await content_store.chunk_source(w.org, member)).shared
    sw.assert_serves(await sw.reads(w, member, monkeypatch), member)


async def test_a_principal_with_a_live_row_anywhere_is_outside_whatever_its_other_rows_say(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One person deactivated in this org and live in another can still sign in there: the
    grant isolates."""
    w, member = world, world.members[0]
    await _grant(w, member, "alice@acme.test")
    await _account(w.org, "bob@other.test", active=False)  # bob@other.test is live in the other org
    await _grant(w, member, "bob@other.test")
    assert await org_rule_readers.outside_grant(w.org, member)
    await _answers_indexing(w, member, monkeypatch)


async def test_a_live_outside_account_isolates_the_branch_and_its_revoked_twin_does_not(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live account of another org on a branch closes the store reads to the
    branch (INDEXING for every reader) and leaves its sibling served; once the account
    is disabled the grant is a grant to nobody and the branch reads through the store."""
    w = world
    member, sibling = w.members
    other = f"{w.org}-other"
    await _grant(w, member, "alice@acme.test")
    sibling_served = await sw.reads(w, sibling, monkeypatch)
    await _service_account(w, other, "sa:partner")
    await _grant(w, member, "sa:partner")
    assert await org_rule_readers.outside_grant(w.org, member)
    await _answers_indexing(w, member, monkeypatch)
    assert await sw.reads(w, sibling, monkeypatch) == sibling_served
    # The account is disabled: a newer row of the same account, revoked.
    past = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(minutes=1)
    await _service_account(w, other, "sa:partner", revoked_at=past)
    # What a revoke does after it writes the row (`service_accounts.revoke_created_by`).
    grant_cache.invalidate(w.org, ["sa:partner"])
    assert not await org_rule_readers.outside_grant(w.org, member)
    assert (await content_store.chunk_source(w.org, member)).shared
    sw.assert_serves(await sw.reads(w, member, monkeypatch), member)


async def test_the_sweep_keeps_a_member_whose_extra_grants_name_retired_principals(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The maintainers' mirror writes the base's admin grant
    to a revoked migration service account onto every new branch; the sweep took the
    branch out of its store an hour after the add. It stays."""
    w = world
    member, sibling = w.members
    past = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    await _service_account(w, w.org, "sa:loom-admin-migrate", revoked_at=past)
    await _account(w.org, "gone@acme.test", active=False)
    await _grant(w, member, "alice@acme.test")
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    for subject in ("sa:loom-admin-migrate", "gone@acme.test"):
        await grants_repo.insert_row(
            {
                "org": w.org,
                "namespace": member,
                "subject": subject,
                "role": "admin",
                "status": "active",
                "granted_at": now,
                "granted_by": f"repo-maintainers:{member}",
                "revoked_at": None,
                "version": time.time_ns(),
            }
        )
    assert not await org_rule_readers.outside_grant(w.org, member)
    served = await sw.reads(w, member, monkeypatch)
    sw.assert_serves(served, member)
    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    with monkeypatch.context() as live_entries:
        live_entries.setattr(
            repos, "repo_for_namespace", lambda org, ns: object() if ns in w.members else None
        )
        sweep = await store_sweep.sweep_all(repo=w.repo)
    assert [s.ineligible for s in sweep if s.store == w.store] == [[]]
    assert (await content_store.chunk_source(w.org, member)).shared
    assert await sw.reads(w, member, monkeypatch) == served


async def test_an_add_under_a_name_that_holds_a_revoked_migration_grant_shares_the_store(
    world: sw.World,
) -> None:
    """`code.repo.add_branch` of a name an earlier incarnation left grants on (the migration
    token's mirrored admin grant, its account since revoked) read that grant as an outside
    reader: the add answered "keeps content of its own" and the branch never shared. A
    grant to a reader that is outside still refuses it."""
    from server.code.app import repo_admin

    w = world
    past = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    await _service_account(w, w.org, "sa:acme-migrate", revoked_at=past)
    name = "code-recycled-branch"
    await _grant(w, name, "sa:acme-migrate")
    assert await repo_admin._shares_store(w.org, name, "standard", "open")
    await _grant(w, name, "bob@other.test")
    assert not await repo_admin._shares_store(w.org, name, "standard", "open")


async def test_an_outside_grant_on_a_pinned_member_leaves_every_read_as_it_was(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pinned member read its own rows, so the grant changes nothing it reads or
    anyone else does; the store's other member is served through the store, as before,
    and the sweep has nothing to move."""
    w = world
    pinned, sibling = w.members
    await _grant(w, pinned, "alice@acme.test")
    await store_pin.pin(w.org, pinned, repo=w.repo)
    asked: list[str] = []
    eligible = content_store.member_eligible

    async def spy(org: str, ns: str) -> bool:
        asked.append(ns)
        return await eligible(org, ns)

    monkeypatch.setattr(content_store, "member_eligible", spy)
    served = await sw.reads(w, pinned, monkeypatch)
    sw.assert_serves(served, pinned)
    assert not (await content_store.chunk_source(w.org, pinned)).shared
    sibling_served = await sw.reads(w, sibling, monkeypatch)
    sw.assert_serves(sibling_served, sibling)
    assert asked == [sibling] * len(asked) and asked

    await _grant(w, pinned, "bob@other.test")
    assert await org_rule_readers.outside_grant(w.org, pinned)
    assert await sw.reads(w, pinned, monkeypatch) == served
    assert await sw.reads(w, sibling, monkeypatch) == sibling_served
    assert pinned not in asked

    # The sweep looks at readers of the store only: the pinned member is not moved.
    rows = await registry.registry_rows(w.repo)
    head = next(r for r in rows if r["namespace"] == w.store and r["org"] == w.org)
    out = await store_sweep.sweep_store(w.org, head, rows, repo=w.repo)
    assert out.ineligible == [] and pinned not in out.ineligible
    assert await store_move.pending(w.repo) == []


async def test_the_sweep_moves_an_unpinned_member_with_an_outside_grant_to_rows_of_its_own(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who reads what once the member is moved: its reader, outside the org rule, reads
    the rows the member named, copied into its own namespace, and none of its sibling's;
    the sibling keeps reading the store."""
    w = world
    member, sibling = w.members
    await _grant(w, member, "alice@acme.test")
    sibling_served = await sw.reads(w, sibling, monkeypatch)
    await _grant(w, member, "bob@other.test")
    await _answers_indexing(w, member, monkeypatch)

    monkeypatch.setattr(store_fleet, "reached", fleet_fakes.reached(True))
    with monkeypatch.context() as live_entries:
        # A member some entry names is ineligible; one no entry names is retired.
        live_entries.setattr(
            repos, "repo_for_namespace", lambda org, ns: object() if ns in w.members else None
        )
        sweep = await store_sweep.sweep_all(repo=w.repo)
    assert [s.ineligible for s in sweep if s.store == w.store] == [[member]]
    await repo_registry.read_stores()

    moved = await sw.reads(w, member, monkeypatch)
    sw.assert_serves(moved, member)
    assert not (await content_store.chunk_source(w.org, member)).shared
    assert await sw.own_ids(w, member)
    assert await sw.named_ids(w, member) == set()
    assert await sw.reads(w, sibling, monkeypatch) == sibling_served


async def test_a_grant_after_a_read_closes_the_next_read_in_this_process(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The share rule's grant read is kept between chunk reads, so a grant written through
    the grant path drops it here at once: the read after it answers INDEXING, not a copy of
    what the cache last saw."""
    w = world
    member = w.members[0]
    reads: list[str] = []
    people_page = grants_repo.people_page

    async def counting(*args: Any, **kwargs: Any) -> Any:
        reads.append("people_page")
        return await people_page(*args, **kwargs)

    monkeypatch.setattr(grants_repo, "people_page", counting)
    await _grant(w, member, "alice@acme.test")
    assert (await content_store.chunk_source(w.org, member)).shared
    assert (await content_store.chunk_source(w.org, member)).shared
    assert len(reads) == 1, "the second read took the kept answer"

    await _grant(w, member, "bob@other.test")  # announced: drops it

    with pytest.raises(IndexingError):
        await content_store.chunk_source(w.org, member)
    assert len(reads) == 2


async def test_a_pinned_member_that_gains_an_outside_grant_leaves_the_store_and_returns(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep's eligibility pass covers a published pinned member: once an outside grant
    reaches it, its member rows are released (its unique store rows reclaimed), it keeps
    reading its own rows and publishes nothing; once the grant is revoked the next pass
    publishes it whole."""
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    w = world
    pinned, sibling = w.members
    await store_pin.pin(w.org, pinned, repo=w.repo)
    pinned_served = await sw.reads(w, pinned, monkeypatch)
    sibling_served = await sw.reads(w, sibling, monkeypatch)
    own = await sw.own_ids(w, pinned)
    assert await sw.named_ids(w, pinned) == own
    unique = own - await sw.named_ids(w, sibling)
    assert unique and unique <= await sw.store_ids(w)

    def entries(_org: str, ns: str) -> object | None:
        return object() if ns in w.members else None

    monkeypatch.setattr(repos, "repo_for_namespace", entries)
    await _grant(w, pinned, "bob@other.test")
    assert await org_rule_readers.outside_grant(w.org, pinned)
    out = await store_sweep.sweep_all(repo=w.repo)
    assert [s.withdraw for s in out if s.store == w.store] == [[pinned]]
    assert await sw.named_ids(w, pinned) == set()
    assert await sw.store_ids(w) == await sw.named_ids(w, sibling)
    assert not unique & await sw.store_ids(w)
    assert await sw.own_ids(w, pinned) == own
    assert await sw.reads(w, pinned, monkeypatch) == pinned_served
    assert await sw.reads(w, sibling, monkeypatch) == sibling_served

    # Nothing is published while it is not eligible, and a second pass has nothing to do.
    assert await store_publish.publish(w.org, pinned, repo=w.repo) == store_publish.Published()
    assert await sw.named_ids(w, pinned) == set()
    again = await store_sweep.sweep_all(repo=w.repo)
    assert [(s.withdraw, s.publish) for s in again if s.store == w.store] == [([], [])]

    await _grant(w, pinned, "bob@other.test", status="revoked")
    assert not await org_rule_readers.outside_grant(w.org, pinned)
    back = await store_sweep.sweep_all(repo=w.repo)
    assert [s.publish for s in back if s.store == w.store] == [[pinned]]
    assert await sw.named_ids(w, pinned) == own
    assert unique <= await sw.store_ids(w)
    assert await sw.reads(w, pinned, monkeypatch) == pinned_served
    assert await sw.reads(w, sibling, monkeypatch) == sibling_served


async def test_an_ingest_pass_publishes_a_pinned_member_whole_once_it_is_eligible_again(
    world: sw.World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ingest hook's publish takes the paths since the member's mark; the release
    resets the mark, so the first publish after the grant is revoked is the whole member."""
    monkeypatch.setattr(settings, "code_store_intent_grace_seconds", 0)
    w = world
    pinned = w.members[0]
    await store_pin.pin(w.org, pinned, repo=w.repo)
    await store_publish.publish(w.org, pinned, repo=w.repo)  # a mark, as the hook leaves it
    own = await sw.own_ids(w, pinned)
    monkeypatch.setattr(repos, "repo_for_namespace", lambda _o, ns: object())
    await _grant(w, pinned, "bob@other.test")
    await store_sweep.sweep_all(repo=w.repo)
    assert await sw.named_ids(w, pinned) == set()

    await _grant(w, pinned, "bob@other.test", status="revoked")
    await store_publish.publish(w.org, pinned, repo=w.repo)
    assert await sw.named_ids(w, pinned) == own
