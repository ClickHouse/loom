"""Disconnect fences credentials and source work before any remote cleanup."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from server.core.errors import PreconditionFailedError, ValidationError
from server.erasure.store import census
from server.knowledge.app import connected_accounts as connections
from server.knowledge.app import source_push, sources
from server.knowledge.domain.connected_accounts import ConnectedAccount
from server.knowledge.domain.sources import KnowledgeSource, WorkerSourceHistory


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, kinds: tuple[str, ...] = ("gdrive",)):
        self.accounts: dict[tuple[str, str, str], ConnectedAccount] = {}
        self.sources: dict[str, KnowledgeSource] = {}
        self.fences: dict[str, str] = {}
        self.events: list[tuple[str, str]] = []
        self.depth = 0
        self.fail_next_account_write = False
        self.stale_sources: list[KnowledgeSource] | None = None
        for i, kind in enumerate(kinds):
            account = ConnectedAccount(
                "team",
                "person",
                kind,
                str(i + 1) * 32 + "/1" + "a" * 31,
                credential_enc="sealed-refresh",
                active=True,
                connected_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
            self.accounts["team", "person", kind] = account
            self.fences[connections._fence_key(account.connection_id)] = account.connection_id
            self.sources[kind] = KnowledgeSource(
                "team",
                "shared-space",
                kind,
                kind,
                "source-" + kind,
                credential_mode="connected",
                owner_subject="person",
                connection_id=account.connection_id,
                access="mirrored",
            )
        monkeypatch.setattr(connections, "account_lease", self.lease)
        monkeypatch.setattr(sources, "sources_lease", self.lease)
        monkeypatch.setattr(connections, "get_client", object)
        monkeypatch.setattr(connections.claims, "swap", self.swap)
        monkeypatch.setattr(connections.claims, "get", self.fence)
        monkeypatch.setattr(connections.store, "get", self.get)
        monkeypatch.setattr(connections.store, "put", self.put)
        monkeypatch.setattr(connections.store, "owned", self.owned)
        monkeypatch.setattr(connections.store, "erase", self.erase)
        monkeypatch.setattr(census, "_default_client", lambda: self)
        monkeypatch.setattr(connections.source_store, "connected_sources", self.connected_sources)
        monkeypatch.setattr(connections.source_store, "latest_source", self.latest_source)
        monkeypatch.setattr(connections.source_store, "insert_source", self.insert_source)
        monkeypatch.setattr(sources, "_queue_retirement", self.queue)
        monkeypatch.setattr(source_push, "retire", self.retire_push)
        monkeypatch.setattr(connections, "_revoke", self.revoke)
        monkeypatch.setattr(connections.audit, "emit", self.audit)

    @asynccontextmanager
    async def lease(self, *_args: Any, **_kw: Any):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    async def swap(self, _ch: Any, key: str, previous: str | None, value: str, _ttl: int):
        current = self.fences.get(key)
        if current == previous:
            self.fences[key] = value
            self.events.append(("fence", value))
            return value
        return current

    async def fence(self, _ch: Any, key: str):
        return self.fences.get(key)

    async def get(self, org: str, subject: str, kind: str, **_kw: Any):
        return self.accounts.get((org, subject, kind))

    async def put(self, account: ConnectedAccount, **_kw: Any):
        if self.fail_next_account_write:
            self.fail_next_account_write = False
            raise RuntimeError("account write lost")
        self.accounts[account.org, account.subject, account.kind] = account
        self.events.append(("account", account.kind))

    async def owned(self, subjects: list[str], *, org: str | None = None, **_kw: Any):
        return [
            account
            for account in self.accounts.values()
            if account.subject in subjects and (org is None or account.org == org)
        ]

    async def erase(self, org: str, subjects: list[str], *, kind: str, **_kw: Any):
        for key in list(self.accounts):
            if key[0] == org and key[1] in subjects and key[2] == kind:
                del self.accounts[key]
        self.events.append(("erase", kind))

    async def query_one(self, query: str, params: dict[str, Any]):
        assert "SELECT count() AS n FROM loom.connected_accounts WHERE" in query
        assert "FINAL" not in query
        rows = [
            account
            for key, account in self.accounts.items()
            if key == (params["org"], params["subject"], params["kind"])
        ]
        keep = params.get("keep")
        return {
            "n": sum(
                not (
                    account.connection_id == keep
                    and not account.active
                    and not account.account_id
                    and not account.workspace_id
                    and not account.account_email_enc
                    and not account.credential_enc
                    and not account.scopes
                    and not account.refresh_id
                    and account.connected_at is None
                )
                for account in rows
            )
        }

    async def connected_sources(self, _org: str, _subject: str):
        return self.stale_sources if self.stale_sources is not None else list(self.sources.values())

    async def latest_source(self, _org: str, _namespace: str, name: str):
        return self.sources[name]

    async def insert_source(self, source: KnowledgeSource):
        self.sources[source.name] = source
        self.events.append(("source", source.source_id))

    async def queue(self, source: KnowledgeSource):
        self.events.append(("retire", source.source_id))
        return True

    async def retire_push(self, source: KnowledgeSource):
        self.events.append(("push", source.source_id))

    async def revoke(self, account: ConnectedAccount, **_kw: Any):
        assert self.depth == 0, "provider cleanup ran under an account/source lease"
        assert all(not a.active and not a.credential_enc for a in self.accounts.values())
        assert all(not s.active and s.pending_delete for s in self.sources.values())
        self.events.append(("provider", account.kind))

    async def audit(self, *_args: Any, **_kw: Any):
        return None


@pytest.mark.asyncio
async def test_disconnect_queues_source_retirement_before_inactivation_and_remote_revoke(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch)
    previous = world.accounts["team", "person", "gdrive"].connection_id
    await connections.disconnect("team", "person", "gdrive")
    account = world.accounts["team", "person", "gdrive"]
    assert account.connection_id != previous
    assert world.fences[connections._fence_key(account.connection_id)] == account.connection_id
    assert world.events.index(("retire", "source-gdrive")) < world.events.index(
        ("source", "source-gdrive")
    )
    assert world.events[-1] == ("provider", "gdrive")
    assert world.sources["gdrive"].credential_enc == world.sources["gdrive"].secret_enc == ""


@pytest.mark.asyncio
async def test_native_stop_rechecks_worker_marker_under_source_lease(monkeypatch):
    world = _World(monkeypatch)
    account = world.accounts["team", "person", "gdrive"]
    native = world.sources["gdrive"]
    listed = replace(native, name="other", source_id="other-source")
    worker = replace(
        listed,
        connection_id=str(UUID(int=2)),
        worker_history=WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    world.sources[worker.name] = worker
    world.stale_sources = [listed, native]

    await connections._stop_locked(account)

    assert world.sources[worker.name] == worker
    assert not world.sources[native.name].active
    assert ("retire", native.source_id) in world.events
    assert not any(event[1] == worker.source_id for event in world.events)


def _held(monkeypatch, owners: set[tuple[str, str]], *, late: bool = False) -> list[str | None]:
    asked: list[str | None] = []

    async def worker_history_owners(*, org=None, ch=None):
        asked.append(org)
        return sorted(owners)

    async def no_namespaces(*_args, **_kw):
        return []

    async def late_history(*, owner=None, ch=None):
        return late

    async def own_spelling(_org, subject):
        return [subject]

    monkeypatch.setattr(connections.source_store, "worker_history_owners", worker_history_owners)
    monkeypatch.setattr(connections.source_store, "connected_owner_namespaces", no_namespaces)
    monkeypatch.setattr(connections.source_store, "worker_history_exists", late_history)
    monkeypatch.setattr(connections.aliases, "verified_spellings", own_spelling)
    return asked


@pytest.mark.asyncio
async def test_owner_erasure_stops_and_revokes_but_holds_worker_history(monkeypatch):
    world = _World(monkeypatch)
    asked = _held(monkeypatch, {("team", "person")})
    with pytest.raises(PreconditionFailedError, match="worker source history"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert asked == ["team"]
    # Stopped and revoked, with only its credential-free marker kept: not erased.
    account = world.accounts["team", "person", "gdrive"]
    assert not account.active and not account.credential_enc
    assert ("provider", "gdrive") in world.events


@pytest.mark.asyncio
async def test_owner_erasure_of_a_native_only_owner_completes(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, set())
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert ("team", "person", "gdrive") not in world.accounts
    # Erased only after the provider revocation: the last erase follows it.
    last_erase = max(i for i, event in enumerate(world.events) if event == ("erase", "gdrive"))
    assert world.events.index(("provider", "gdrive")) < last_erase


@pytest.mark.asyncio
async def test_an_account_a_retry_already_erased_is_skipped(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, set())

    async def erased_meanwhile(account, **_kw):
        world.events.append(("provider", account.kind))
        world.accounts.pop((account.org, account.subject, account.kind), None)

    monkeypatch.setattr(connections, "_revoke", erased_meanwhile)
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert ("team", "person", "gdrive") not in world.accounts


@pytest.mark.asyncio
async def test_erasure_follows_a_retry_that_stopped_the_account_again(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, set())
    key = ("team", "person", "gdrive")

    async def restopped_meanwhile(account, **_kw):
        # A retried delete stops the stopped marker again: the same fence key, a new
        # stopped generation, so the first call's copy no longer matches its fence.
        world.events.append(("provider", account.kind))
        current = world.accounts[key]
        prefix = current.connection_id.partition("/")[0]
        moved = replace(current, connection_id=prefix + "/0" + "b" * 31)
        world.accounts[key] = moved
        world.fences[connections._fence_key(moved.connection_id)] = moved.connection_id

    monkeypatch.setattr(connections, "_revoke", restopped_meanwhile)
    await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert key not in world.accounts


@pytest.mark.asyncio
async def test_an_account_active_again_before_erasure_is_refused(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, set())
    key = ("team", "person", "gdrive")

    async def reconnected_meanwhile(account, **_kw):
        world.accounts[key] = replace(world.accounts[key], active=True)

    monkeypatch.setattr(connections, "_revoke", reconnected_meanwhile)
    with pytest.raises(ValidationError, match="connected account is unavailable"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert world.accounts[key].active


@pytest.mark.asyncio
async def test_an_account_active_again_still_lets_the_other_accounts_be_erased(monkeypatch):
    world = _World(monkeypatch, kinds=("gdrive", "notion"))
    _held(monkeypatch, set())
    revoke = connections._revoke

    async def gdrive_reconnected_after_the_last_revocation(account, **kw):
        await revoke(account, **kw)
        if account.kind == "notion":
            key = ("team", "person", "gdrive")
            world.accounts[key] = replace(world.accounts[key], active=True)

    monkeypatch.setattr(connections, "_revoke", gdrive_reconnected_after_the_last_revocation)
    with pytest.raises(ValidationError, match="connected account is unavailable"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert world.accounts["team", "person", "gdrive"].active
    assert ("team", "person", "notion") not in world.accounts


@pytest.mark.asyncio
async def test_owner_erasure_refuses_an_owner_with_only_worker_history(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, {("team", "worker-only")})
    with pytest.raises(PreconditionFailedError, match="worker source history"):
        await connections.stop_subjects(["worker-only"], org="team", erase_owner=True)
    assert world.accounts["team", "person", "gdrive"].active


@pytest.mark.asyncio
async def test_owner_erasure_finds_a_worker_owner_through_a_verified_alias(monkeypatch):
    _World(monkeypatch)
    _held(monkeypatch, {("team", "alice")})

    async def spellings(_org, subject):
        return [subject, "alice@example.test"] if subject == "alice" else [subject]

    monkeypatch.setattr(connections.aliases, "verified_spellings", spellings)
    with pytest.raises(PreconditionFailedError, match="worker source history"):
        await connections.stop_subjects(["alice@example.test"], erase_owner=True)


@pytest.mark.asyncio
async def test_deployment_wide_erasure_refuses_worker_history_in_another_org(monkeypatch):
    world = _World(monkeypatch)
    asked = _held(monkeypatch, {("elsewhere", "person")})
    with pytest.raises(PreconditionFailedError, match="worker source history"):
        await connections.stop_subjects(["person"], erase_owner=True)
    assert asked == [None]
    # The native account in this org is still erased; only the other org's owner is held.
    assert ("team", "person", "gdrive") not in world.accounts


@pytest.mark.asyncio
async def test_a_worker_row_written_after_the_listing_still_holds_erasure(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, set(), late=True)
    with pytest.raises(PreconditionFailedError, match="worker source history"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    assert ("provider", "gdrive") in world.events
    assert ("team", "person", "gdrive") in world.accounts


@pytest.mark.asyncio
async def test_an_unread_worker_listing_still_stops_and_revokes(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, set())

    async def unreadable(*, org=None, ch=None):
        raise RuntimeError("worker_source_owner_bound")

    monkeypatch.setattr(connections.source_store, "worker_history_owners", unreadable)
    with pytest.raises(RuntimeError, match="worker_source_owner_bound"):
        await connections.stop_subjects(["person"], org="team", erase_owner=True)
    account = world.accounts["team", "person", "gdrive"]
    assert not account.active and not account.credential_enc
    assert ("provider", "gdrive") in world.events


@pytest.mark.asyncio
async def test_an_owner_the_cutoff_leaves_untouched_does_not_refuse(monkeypatch):
    world = _World(monkeypatch)
    _held(monkeypatch, {("team", "person")})

    async def no_owners(*, org=None):
        return []

    async def no_cutoffs(_spellings):
        return {}

    monkeypatch.setattr(connections.store, "owner_identities", no_owners)
    monkeypatch.setattr(connections.revocation, "cutoffs", no_cutoffs)
    await connections.stop_subjects(["person"], org="team", erase_owner=True, respect_cutoff=True)
    assert world.accounts["team", "person", "gdrive"].active


@pytest.mark.asyncio
async def test_erase_refuses_worker_history_in_any_namespace(monkeypatch):
    world = _World(monkeypatch)
    account = replace(world.accounts["team", "person", "gdrive"], active=False, credential_enc="")

    async def fence(_client, _key):
        return account.connection_id

    async def worker_history(*, owner=None, ch=None):
        return owner == ("team", "person")

    monkeypatch.setattr(connections.claims, "get", fence)
    monkeypatch.setattr(connections.source_store, "worker_history_exists", worker_history)
    with pytest.raises(PreconditionFailedError, match="worker source history"):
        await connections._erase_locked(account, keep_marker=False)


@pytest.mark.asyncio
async def test_subject_revocation_stops_every_local_account_and_source_before_first_provider(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch, ("gdrive", "notion"))
    await connections.stop_subjects(["person"], org="team")
    assert [item for item in world.events if item[0] == "provider"] == [
        ("provider", "gdrive"),
        ("provider", "notion"),
    ]
    first_provider = next(i for i, event in enumerate(world.events) if event[0] == "provider")
    assert all(event[0] == "provider" for event in world.events[first_provider:])


@pytest.mark.asyncio
async def test_disconnect_retry_repairs_cleanup_after_generation_fence_outlives_failed_row_write(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch)
    account = world.accounts["team", "person", "gdrive"]
    world.fail_next_account_write = True
    with pytest.raises(RuntimeError, match="account write lost"):
        await connections.disconnect("team", "person", "gdrive")
    assert world.fences[connections._fence_key(account.connection_id)] != account.connection_id
    assert not any(event[0] == "provider" for event in world.events)
    await connections.disconnect("team", "person", "gdrive")
    assert not world.accounts["team", "person", "gdrive"].active
    assert not world.sources["gdrive"].active and world.sources["gdrive"].pending_delete
    assert world.events[-1] == ("provider", "gdrive")


@pytest.mark.asyncio
async def test_stale_account_row_cannot_stop_a_newer_live_connection(
    monkeypatch: pytest.MonkeyPatch,
):
    world = _World(monkeypatch)
    account = world.accounts["team", "person", "gdrive"]
    key = connections._fence_key(account.connection_id)
    replacement = account.connection_id.partition("/")[0] + "/1" + "b" * 31
    world.fences[key] = replacement
    with pytest.raises(connections.ValidationError):
        await connections.disconnect("team", "person", "gdrive")
    assert world.fences[key] == replacement
    assert world.accounts["team", "person", "gdrive"] is account
    assert world.sources["gdrive"].active
    assert world.events == []
