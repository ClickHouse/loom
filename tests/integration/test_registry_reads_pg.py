"""The sign-in, account and identity reads of the namespace registry under the Postgres
authority, on a database of the test's own (LOOM_PG_DSN) and no ClickHouse: each answers
from the registry's Postgres head as its ClickHouse statement answers from the mirror,
and, under a verified listener, a change another process announces reaches the cached
kinds and visibilities by name, and a move that names no row drops the org's."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from server import boot
from server.auth import (
    agents,
    default_namespace,
    identity_index,
    jit,
    login,
    machines,
    org_claims,
    personal_namespace,
    self_signup,
    sso_links,
)
from server.core import grant_cache, pg, pg_generations, pg_listen, pg_mirrors, pg_registry
from server.core.errors import ValidationError
from server.core.grant_cache import NAMESPACES
from server.identity.api.models import NamespaceListInput
from server.identity.app import (
    account_admin,
    grants,
    namespace,
    namespace_kinds,
    namespace_membership,
    namespace_visibility,
)
from server.identity.store import namespaces
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

ORG = "registry-reads"
OTHER = "registry-reads-other"

ROWS: list[dict[str, Any]] = [
    {
        "org": ORG,
        "namespace": "alice",
        "owner_email": "Alice",
        "contact_email": "alice@example.com",
        "password_hash": "stored-hash",
        "tags": ["team", agents.tag("trust")],
        "visibility": "public",
        "classification": "restricted",
        "title": "Alice's",
        "user_corrections": True,
    },
    {
        "org": ORG,
        "namespace": "bob",
        "owner_email": "bob",
        "contact_email": "bob@example.com",
        "kind": "code",
    },
    {
        "org": ORG,
        "namespace": "gone",
        "owner_email": "Alice",
        "contact_email": "alice@example.com",
        "password_hash": "stored-hash",
        "active": False,
    },
    {"org": ORG, "namespace": "col-stray", "owner_email": "carol"},
    {"org": ORG, "namespace": "personal-dan", "owner_email": "dan"},
    {"org": OTHER, "namespace": "erin", "contact_email": "erin@example.com"},
]


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
        grant_cache.clear()
        namespace_kinds.reset_cache()
        namespace_visibility.reset()
        try:
            await pg_registry.write(ROWS, wait=False)
            yield target
        finally:
            grant_cache.clear()
            namespace_kinds.reset_cache()
            namespace_visibility.reset()
            await pg.close_pool()


async def test_each_read_answers_from_the_head(dsn: str) -> None:
    assert (await namespaces.fetch_row(ORG, "alice") or {})["title"] == "Alice's"
    assert await namespaces.fetch_row(ORG, "nobody") is None
    assert await namespaces.classifications(ORG, ["alice", "bob", "nobody"]) == {
        "alice": "restricted",
        "bob": "standard",
    }
    assert await namespaces.is_active(ORG, "alice")
    assert not await namespaces.is_active(ORG, "gone")
    assert await namespaces.active_kind(ORG, "bob") == "code"
    assert await namespaces.active_kind(ORG, "gone") is None
    assert await namespaces.account_handle(ORG, "ALICE") == "Alice"
    assert await namespaces.holds_login_email(ORG, "Alice@Example.com")
    assert not await namespaces.holds_login_email(ORG, "bob@example.com")  # no password
    assert await namespaces.labels(ORG, ["alice", "bob"]) == {
        "alice": {"title": "Alice's", "description": ""}
    }
    assert await namespaces.user_corrections_switch(ORG, "alice") is True
    assert await namespaces.user_corrections_switch(ORG, "bob") is None

    assert await identity_index.named(ORG, " Alice@Example.com ")
    assert not await identity_index.named(ORG, "erin@example.com")
    assert await identity_index.holds_registry_rows(ORG)
    assert not await identity_index.holds_registry_rows("registry-reads-empty")

    assert await jit.registry_row(ORG, "bob") == {
        "active": True,
        "contact_email": "bob@example.com",
        "sso": True,
    }
    accounts = await jit.accounts_naming(ORG, "alice@example.com")
    assert sorted((a["namespace"], a["active"], a["sso"]) for a in accounts) == [
        ("alice", True, False),
        ("gone", False, False),
    ]
    assert await machines.active_namespaces(ORG, ["alice", "gone", "nobody"]) == {"alice"}
    assert await org_claims._account_exists(ORG, "gone")
    assert await personal_namespace.namespace_owner(None, ORG, "alice") == "Alice"
    assert await self_signup.email_in_use(None, ORG, "alice@example.com")
    assert not await self_signup.email_in_use(None, ORG, "bob@example.com")
    assert await agents._made(ORG, "trust") == 1
    assert await default_namespace._stranded_in_head(ORG, "alice") == (2, ["bob", "col-stray"])
    assert await boot.warn_collection_named_namespaces() == ["col-stray"]
    erin = await account_admin._account_naming("erin@example.com") or {}
    assert (erin["org"], erin["namespace"]) == (OTHER, "erin")
    assert await account_admin._account_naming("nobody@example.com") is None
    await grants._enforce_code_ceiling(ORG, "alice", "writer")
    with pytest.raises(ValidationError):
        await grants._enforce_code_ceiling(ORG, "bob", "writer")
    assert await namespace_visibility.visibility_map(ORG, ["alice", "bob"]) == {
        "alice": "public",
        "bob": "private",
    }
    assert await namespace_kinds.kind_map(ORG) == {
        "alice": "memory",
        "bob": "code",
        "gone": "memory",
        "col-stray": "memory",
        "personal-dan": "memory",
    }
    assert await namespace_kinds.deleted(ORG) == frozenset({"gone"})
    meta = await namespace_membership._namespace_meta(None, ORG, ["bob", "nobody"])
    assert meta["bob"]["kind"] == "code" and list(meta) == ["bob"]


async def test_sign_in_reads_a_password_account_by_email_then_by_name(dsn: str) -> None:
    by_email = await login._head_credentials("alice@example.com", ORG)
    assert [r["namespace"] for r in by_email] == ["alice"]
    by_name = await login._head_credentials("alice", ORG)
    assert [r["namespace"] for r in by_name] == ["alice"]
    assert await login._head_credentials("bob@example.com", ORG) == []  # no password
    assert await login._head_credentials("gone", ORG) == []


async def test_the_namespace_list_pages_filters_and_hides_unread_collections(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A caller who reads no collection.
    async def none_readable(auth: Any, org: str) -> list[str]:
        return []

    caller = SimpleNamespace(has_role=lambda role: False)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: caller)
    monkeypatch.setattr("server.auth.sharing.readable", none_readable)
    first = await namespace.handle_namespace_list(NamespaceListInput(org=ORG, limit=2))
    assert [r.namespace for r in first.rows] == ["alice", "bob"]
    rest = await namespace.handle_namespace_list(
        NamespaceListInput(org=ORG, limit=2, cursor=first.next_cursor)
    )
    assert [r.namespace for r in rest.rows] == ["personal-dan"] and rest.next_cursor is None
    tagged = await namespace.handle_namespace_list(
        NamespaceListInput(org=ORG, active_only=False, tags=["team", "a\x00b"])
    )
    assert [r.namespace for r in tagged.rows] == ["alice"]
    assert tagged.rows[0].visibility == "public" and tagged.rows[0].user_corrections is True


async def test_sso_links_name_only_the_accounts_the_head_holds(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.asynccontextmanager
    async def held(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        yield

    written: list[Any] = []

    async def link(email: str, accounts: list[tuple[str, str]], *args: Any, **kw: Any) -> None:
        written.append(accounts)

    async def write(email: str, accounts: list[tuple[str, str]], *args: Any, **kw: Any) -> None:
        written.append(accounts)

    monkeypatch.setattr("server.auth.grant_claims.account_change", held)
    monkeypatch.setattr(sso_links, "link", link)
    monkeypatch.setattr(sso_links, "_write", write)
    live = await sso_links.link_live(
        "Bob@Example.com", [(ORG, "bob"), (ORG, "alice"), (OTHER, "bob")], "admin"
    )
    assert live == [(ORG, "bob")]
    await sso_links.attest_domain("bob@example.com", ORG, "bob", {})
    await sso_links.attest_domain("alice@example.com", ORG, "Alice", {})  # has a password
    assert written == [[(ORG, "bob")], [(ORG, "bob")]]


@pytest.fixture
async def listener(
    dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[None]:
    """The process's listener, verified, polling only every 30 s: a change seen sooner was
    heard from its notice."""
    monkeypatch.setattr(settings, "acl_watermark_poll_seconds", 30.0)
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 60.0)
    caplog.set_level(logging.INFO, logger=pg_listen.__name__)
    await pg_listen.poll()
    task = pg_listen.start()
    try:
        await _until(
            lambda: any(r.getMessage() == "cache generations: listening" for r in caplog.records)
        )
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def _change_elsewhere(
    dsn: str, name: str, kind: str, visibility: str, *, named: bool
) -> None:
    """What another process's write does: change the row and bump the org's generation in
    one transaction, then announce it, naming the row or not."""
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute(
                "UPDATE loom.namespaces SET kind = $3, visibility = $4 "
                "WHERE org = $1 AND namespace = $2",
                ORG,
                name,
                kind,
                visibility,
            )
            (notice,) = await pg_generations.bump(conn, ORG, [NAMESPACES], name if named else "")
        await conn.execute("SELECT pg_notify($1, $2)", pg_generations.CHANNEL, notice)
    finally:
        await conn.close()


async def _served(name: str) -> tuple[str, str]:
    kinds = await namespace_kinds.kind_map(ORG)
    visibilities = await namespace_visibility.visibility_map(ORG, [name])
    return kinds[name], visibilities[name]


async def test_a_change_another_process_announces_reaches_the_cached_reads(
    dsn: str, listener: None
) -> None:
    assert await _served("alice") == ("memory", "public")
    await _change_elsewhere(dsn, "alice", "code", "private", named=True)
    await _wait_served("alice", ("code", "private"))
    # A move that names no row drops the org's snapshot and every visibility kept for it.
    await _change_elsewhere(dsn, "alice", "memory", "public", named=False)
    await _wait_served("alice", ("memory", "public"))


async def _wait_served(name: str, expected: tuple[str, str]) -> None:
    deadline = time.monotonic() + 5
    while await _served(name) != expected:
        assert time.monotonic() < deadline, await _served(name)
        await asyncio.sleep(0.05)
