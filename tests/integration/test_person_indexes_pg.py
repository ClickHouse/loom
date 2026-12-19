"""The per-person reads of the namespace registry's and the grants' Postgres heads, on a real
Postgres (LOOM_PG_DSN), each test in a database of its own: with 10,000 and 100,000
accounts in one org, every statement that password and identity provider sign-in, a
refresh, the alias and grant-map reads, the restricted-grant widening, JIT's account lookup
and SCIM's owner checks send for one person reads that person's rows on the index named
for it (schemas/pg_migrations/118_namespaces_person_indexes.sql) and touches at most 20
shared buffers, under the custom plan and the generic one a cached statement may move to;
the reads that keep an exact match beside the folded one read one org's account of a
person who holds accounts in 2,000 other orgs too; and those exact matches still miss an
address written in another case. ClickHouse-only reads its own tables and sends none of
these statements."""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from server.auth import aliases, jit, login, pg_sso_links, scim_people, sso_links
from server.core import grant_cache, mode_steps, pg
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._pg_plans import Statement, plan_nodes, record_statements

pytestmark = pytest.mark.asyncio

ORG = "people"
# The most shared buffers one person's statement may touch, whatever the org's size: an
# index probe and its few rows, where reading the org costs one buffer per ~20 accounts.
BUFFERS = 20
# The deployment IdP's view, which a sign-in with no org reads (`sso_links.reach`).
DEPLOYMENT_IDP = pg_sso_links.Reach(env=True, tag=sso_links.ORG_SSO_TAG, issuers=("",))

# N accounts of ORG and 1,000 of another org, one owner grant each and a viewer share for
# one account in ten. Every tenth account is a password account and every other one an
# SSO account; one password account in two is linked; one row in a hundred keeps a
# released spelling and one in fifty is restricted.
_SEED = (
    """INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash,
           classification, released_aliases)
       SELECT $1, 'user' || i, 'user' || i || '@example.com', 'user' || i || '@example.com',
              CASE WHEN i % 10 = 5 THEN 'hash' ELSE '' END,
              CASE WHEN i % 50 = 3 THEN 'restricted' ELSE 'standard' END,
              CASE WHEN i % 100 = 7 THEN ARRAY['old' || i || '@example.com'] ELSE '{}' END
       FROM generate_series(0, $2::int - 1) AS i""",
    """INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)
       SELECT 'acme', 'staff' || i, 'staff' || i || '@acme.example',
              'staff' || i || '@acme.example'
       FROM generate_series(0, 999) AS i""",
    """INSERT INTO loom.namespace_grants (org, namespace, subject, role)
       SELECT org, namespace, owner_email, 'admin' FROM loom.namespaces""",
    """INSERT INTO loom.namespace_grants (org, namespace, subject, role)
       SELECT $1, 'user' || i, 'user' || (i + 1) || '@example.com', 'viewer'
       FROM generate_series(1, $2::int - 2, 10) AS i""",
    """INSERT INTO loom.sso_links (org, namespace, email, linked, linked_at)
       SELECT $1, 'user' || i, 'user' || i || '@example.com', true, now()
       FROM generate_series(5, $2::int - 1, 20) AS i""",
)
# An account of the person $1 in each of 2,000 other orgs, owned and named by their email:
# an exact match with no folded one beside it reads them all, or the whole org.
_ELSEWHERE = """INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)
    SELECT 'org' || i, 'user', $1, $1 FROM generate_series(1, 2000) AS i"""


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own, the single sign-on
    links' copy taken as passed, and a connection to it with the server's JSON codecs."""
    import asyncpg

    monkeypatch.setattr(mode_steps, "_passed", {pg_sso_links.STEP})
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(conn)
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()


async def _seed(admin: Any, accounts: int) -> str:
    """`accounts` accounts of ORG, analyzed; a linked password account's email."""
    for sql in _SEED:
        await admin.execute(sql, *((ORG, accounts) if "$1" in sql else ()))
    await admin.execute("ANALYZE loom.namespaces, loom.namespace_grants, loom.sso_links")
    return f"user{accounts // 2 + 5}@example.com"


def _decision(person: str) -> scim_people._Decision:
    return scim_people._Decision(ORG, person, person, deadline=math.inf)


Read = tuple[Callable[[], Awaitable[Any]], set[str]]


def _reads(person: str) -> dict[str, Read]:
    """Each per-person read, with the indexes its statements read by."""
    owner, contact = "namespaces_owner_folded", "namespaces_contact_folded"
    grants = "namespace_grants_by_subject"
    return {
        "password sign-in": (lambda: login._head_credentials(person, ORG), {contact}),
        "identity provider sign-in": (
            lambda: pg_sso_links.reaching(person, DEPLOYMENT_IDP),
            {"namespaces_contact_active"},
        ),
        "refresh": (lambda: login.refreshed_roles(person, ORG, ["writer"]), {owner}),
        "aliases": (lambda: aliases.read_aliases(ORG, person, None), {owner, contact}),
        "grant map": (
            lambda: grant_cache._read(ORG, person),
            {owner, contact, "namespaces_released", grants},
        ),
        "restricted grants": (
            lambda: login.widen_with_restricted_grants(person, ORG, []),
            {grants},
        ),
        "JIT accounts": (lambda: jit.accounts_naming(ORG, person), {contact}),
        "SCIM owner": (lambda: _decision(person).owner(person), {owner, contact}),
        "SCIM contacts": (lambda: _decision(person).contacts(person, set(), set()), {owner}),
    }


async def _assert_indexed(admin: Any, sent: list[Statement], reads: dict[str, Read]) -> None:
    """Each read's statements on the registry or the grants, prepared again under the
    custom plan and the generic one: neither table read in full, at most BUFFERS shared
    buffers each, and the read's indexes used."""
    for read, (call, wanted) in reads.items():
        sent.clear()
        await call()
        statements = [
            s for s in sent if "loom.namespaces" in s[0] or "loom.namespace_grants" in s[0]
        ]
        assert statements, read
        for plan in ("force_custom_plan", "force_generic_plan"):
            used: set[str] = set()
            for statement in statements:
                nodes = await plan_nodes(admin, statement, plan)
                scanned = {n.get("Relation Name") for n in nodes if n["Node Type"] == "Seq Scan"}
                assert not scanned & {"namespaces", "namespace_grants"}, (read, plan, statement)
                root = nodes[0]
                buffers = root.get("Shared Hit Blocks", 0) + root.get("Shared Read Blocks", 0)
                assert buffers <= BUFFERS, (read, plan, buffers, statement)
                used |= {n["Index Name"] for n in nodes if "Index Name" in n}
            assert wanted <= used, (read, plan, used)


@pytest.mark.parametrize("accounts", [10_000, 100_000])
async def test_each_per_person_read_takes_its_index_and_a_few_buffers(
    admin: Any, accounts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    person = await _seed(admin, accounts)
    await _assert_indexed(admin, record_statements(admin, monkeypatch), _reads(person))


async def test_an_exact_match_reads_one_orgs_account_of_a_person_held_in_many(
    admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folded match beside the exact one keeps these reads on the org's account."""
    person = await _seed(admin, 10_000)
    await admin.execute(_ELSEWHERE, person)
    await admin.execute("ANALYZE loom.namespaces")
    exact = ("password sign-in", "refresh", "JIT accounts")
    reads = {name: read for name, read in _reads(person).items() if name in exact}
    await _assert_indexed(admin, record_statements(admin, monkeypatch), reads)


async def test_an_address_in_another_case_still_misses_where_an_exact_match_is_kept(
    admin: Any,
) -> None:
    person = await _seed(admin, 1_000)
    shouted = person.upper()
    assert await login._head_credentials(person, ORG)
    assert await login._head_credentials(shouted, ORG) == []
    assert await jit.accounts_naming(ORG, person)
    assert await jit.accounts_naming(ORG, shouted) == []
    assert await login.refreshed_roles(person, ORG, ["writer"]) == ["writer"]
    assert await login.refreshed_roles(shouted, ORG, ["writer"]) is None
    assert await pg_sso_links.reaching(person, DEPLOYMENT_IDP)
    assert await pg_sso_links.reaching(shouted, DEPLOYMENT_IDP) == []
    # The folded reads match in any case, as ClickHouse's lower() does.
    rows = await aliases._rows(ORG, shouted, None)
    assert [(r["owner_email"], r["contact_email"]) for r in rows] == [(person, person)]
