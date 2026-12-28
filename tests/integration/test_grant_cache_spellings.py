"""The claim cap's grant read: which tied spellings set the rank, under ClickHouse-only and
under the Postgres authority, where the same rows in the heads give the same grant map.

An active account whose email is verified ties its login handle and email as
one person, so a grant under either counts. The email is verified when the
account has no password (an SSO account) or is linked to it in `loom.sso_links`.
A password account's unverified email only caps. A deactivated account's pair,
and a released account's `released_aliases`, still tie the spellings, but only
to cap: their revoked rows cap a token's claim, their live grants never admit it.

A verified alias of the person of a held account ties too, so a grant stored under the
address counts as one under the handle; a pending or removed alias does not, nor does one
another person's account holds (its handle, or its verified email: a typed one holds
nothing), nor any alias of a deactivated person. One the person's own accounts hold ties.

A row under `public` is the public principal's grant, which every caller holds: for a
person whose older account's handle is `public` it ranks 0 and stays in the map, and the
public principal reads no tie, so it holds none of that person's rows. The grant listing
names the two apart, a revoke of either takes its own row alone, and the audience gate's
migration revokes each live row stored under `public` once.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import pg_alias_rows, pg_sso_links
from server.core import grant_cache, mode_steps, pg
from server.core.paths import REPO_ROOT
from server.core.repo_base import _default_client
from server.identity.store import grants as grants_repo
from server.settings import settings
from tests.integration._pg_database import own_database

# The ClickHouse half: under the Postgres authority `_read` reads the heads, which the `org`
# fixture does not write.
clickhouse_authority = pytest.mark.skipif(
    pg.enabled(), reason="the ClickHouse-only read; the Postgres half follows"
)

# (subject, its ranks, the spellings it holds, those that only cap); `{org}` is the org.
CASES = [
    # an active account: one person
    ("h", {"live": 2, "gone": 0}, ["h", "h", "h@x"], []),
    # an unverified email: caps, never admits
    ("u", {"live": 0, "gone": 0}, ["u"], ["u", "u@x"]),
    # a linked email: verified, one person
    ("l", {"live": 2, "gone": 0}, ["l", "l", "l@{org}.x"], []),
    # deactivated: caps, never admits
    ("d", {"live": 0, "gone": 0}, ["d"], ["d", "d@x"]),
    # released: caps, never admits
    ("r", {"live": 0, "gone": 0}, ["r"], ["r", "r@x"]),
    # a spelling's own grants count
    ("r@x", {"live": 2, "gone": 0}, ["r@x"], ["r", "r@x"]),
    # the row's current owner is not the released person
    ("q", {}, ["q"], ["q", "q@x"]),
    # nor is the released person its owner
    ("admin", {"live": 2, "gone": 0}, ["admin", "admin", "admin@x"], []),
    # verified aliases tie, unless another person's account holds the address (h@x, l's
    # linked email); u's typed email it does not hold
    (
        "al",
        {"al-ns": 2, "live": 2, "gone": 0},
        ["al", "al", "al@x", "al-old@x", "u@x"],
        [],
    ),
    # a deactivated person's verified alias ties nobody
    ("dd", {}, ["dd"], ["dd", "dd@x"]),
    # aliases only the person's own accounts hold tie: o@h, the handle of both, and o2@x,
    # the second's verified email, whose grant only the alias reaches from o@x
    ("o@x", {"o-own": 2, "o-ns": 2}, ["o@x", "o@h", "o@x", "o2@x", "o@h"], []),
    # three rows, each read: a verified account, an unverified one, a release that kept m
    (
        "m",
        {"m-held": 2, "m-capped": 0, "m-released": 0},
        ["m", "m", "m@x"],
        ["m", "m2@x", "m-old@x"],
    ),
]
_FIELDS = ("subject", "ranks", "held", "capping")


def _linked(org: str) -> str:
    """The linked account's email, one of the org's own: `loom.sso_links` is keyed by
    email."""
    return f"l@{org}.x"


def _accounts(org: str) -> list[dict[str, Any]]:
    def account(namespace: str, owner: str, contact: str, **over: Any) -> dict[str, Any]:
        row = {"namespace": namespace, "owner_email": owner, "contact_email": contact}
        return {**row, "password_hash": "", "active": True, "released_aliases": [], **over}

    return [
        account("h", "h", "h@x"),
        # A password account, never linked: its email is unverified.
        account("u", "u", "u@x", password_hash="x"),
        # A password account linked to its email: verified.
        account("l", "l", _linked(org), password_hash="x"),
        account("d", "d", "d@x", active=False),
        account("r", "", "", active=False, released_aliases=["r", "r@x"]),
        # Released, then re-registered by an admin: its owner is not the released person.
        account("q", "admin", "admin@x", released_aliases=["q", "q@x"]),
        # One person's two accounts, the second's email unverified, and a released row that
        # kept the person's handle beside another spelling.
        account("m1", "m", "m@x"),
        account("m2", "m", "m2@x", password_hash="x"),
        account("m3", "", "", active=False, released_aliases=["m", "m-old@x"]),
        # An older account whose handle is `public`, with a verified email.
        account("pub", "public", "p@x"),
        # The persons of the aliases (`_aliases`): one active, one deactivated.
        account("al", "al", "al@x"),
        account("dd", "dd", "dd@x", active=False),
        # One person's two accounts, whose handle is an email address, the second's stored in
        # capitals: the shared handle and the second's email are that person's aliases.
        account("o1", "o@h", "o@x"),
        account("o2", "O@H", "o2@x"),
    ]


def _aliases(org: str) -> list[tuple[str, str, str]]:
    """(person, address, state): the alias rows, as stored, in lower case."""
    return [
        ("al", "al-old@x", "verified"),
        ("al", "al-pending@x", "pending"),
        ("al", "al-gone@x", "removed"),
        ("al", "h@x", "verified"),
        ("al", "u@x", "verified"),
        ("al", _linked(org), "verified"),
        ("dd", "dd-old@x", "verified"),
        ("o@h", "o@h", "verified"),
        ("o@h", "o2@x", "verified"),
    ]


_ACCOUNT_COLUMNS = (
    "namespace",
    "owner_email",
    "contact_email",
    "password_hash",
    "active",
    "released_aliases",
)


def _grants(org: str) -> list[tuple[str, str, bool]]:
    """(namespace, subject, revoked): a live and a revoked writer grant of each spelling,
    and a live one of each of m's rows on a namespace of its own."""
    spellings = ("h@x", "d@x", "r@x", "admin@x", "u@x", _linked(org))
    shared = [(ns, s, ns == "gone") for s in spellings for ns in ("live", "gone")]
    own = [("m-held", "m@x", False), ("m-capped", "m2@x", False), ("m-released", "m-old@x", False)]
    # The public principal's grants, one on a collection beside the tied person's.
    public = [
        ("col-pub", "public", False),
        ("col-two", "public", False),
        ("col-two", "p@x", False),
        ("m-ns", "p@x", False),
    ]
    # A grant under each alias's address.
    aliased = [
        ("al-ns", "al-old@x", False),
        ("al-pend", "al-pending@x", False),
        ("al-rm", "al-gone@x", False),
        ("dd-ns", "dd-old@x", False),
        ("o-own", "o@h", False),
        ("o-ns", "o2@x", False),
    ]
    return shared + own + public + aliased


def _expected(
    org: str, ranks: dict[str, int], held: list[str], capping: list[str]
) -> grant_cache.GrantMap:
    named = [s.format(org=org) for s in held]
    return grant_cache.GrantMap(
        ranks=ranks, spellings=frozenset([*named, *capping]), held=tuple(named)
    )


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    name = f"it-spellings-{uuid.uuid4().hex[:8]}"
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    await client.insert(
        "loom.namespaces",
        [{**a, "org": name, "created_at": now, "updated_at": now} for a in _accounts(name)],
    )
    linked = _linked(name)
    link = {"email": linked, "org": name, "namespace": "l", "linked": 1, "linked_by": "it"}
    await client.insert("loom.sso_links", [{**link, "linked_at": now, "version": 1}])
    await client.insert(
        "loom.person_aliases",
        [
            {
                "org": name,
                "person": person,
                "address": address,
                "origin": "admin",
                "state": state,
                "entered_by": "it",
                "proved_at": now if state == "verified" else None,
                "version": time.time_ns(),
            }
            for person, address, state in _aliases(name)
        ],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    grants: list[dict[str, Any]] = [
        {
            "org": name,
            "namespace": namespace,
            "subject": subject,
            "role": "writer",
            "status": "active",
            "granted_at": now,
            "granted_by": "it",
            "revoked_at": now if revoked else None,
            "version": time.time_ns(),
        }
        for namespace, subject, revoked in _grants(name)
    ]
    # The same spelling in another org, where nothing ties it.
    grants.append({**grants[0], "org": f"{name}-other"})
    await client.insert(
        "loom.namespace_grants",
        grants,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    try:
        yield name
    finally:
        await client.execute(
            "ALTER TABLE loom.sso_links DELETE WHERE email = {e:String} SETTINGS mutations_sync = 2",
            params={"e": linked},
        )
        await client.execute(
            "ALTER TABLE loom.person_aliases DELETE WHERE org = {o:String}"
            " SETTINGS mutations_sync = 2",
            params={"o": name},
        )
        for table in ("loom.namespace_grants", "loom.namespaces"):
            for partition in (name, f"{name}-other"):
                await client.execute(
                    f"ALTER TABLE {table} DROP PARTITION {{p:String}}", params={"p": partition}
                )
        await client.disconnect()


@pytest.fixture
async def pg_org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """The same rows in the registry's, the links', the aliases' and the grants' heads, on a
    database of the test's own (LOOM_PG_DSN) under the Postgres authority, with no
    ClickHouse, the copies of the links and the alias rows taken as passed."""
    import asyncpg

    name = "spellings"
    monkeypatch.setattr(mode_steps, "_passed", {pg_sso_links.STEP, pg_alias_rows.STEP})
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            await conn.executemany(
                "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
                " password_hash, active, released_aliases) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                [(name, *(a[c] for c in _ACCOUNT_COLUMNS)) for a in _accounts(name)],
            )
            await conn.execute(
                "INSERT INTO loom.sso_links (org, namespace, email, linked, linked_by, linked_at)"
                " VALUES ($1, 'l', $2, true, 'it', now())",
                name,
                _linked(name),
            )
            await conn.executemany(
                "INSERT INTO loom.person_aliases (org, person, address, origin, state, version)"
                " VALUES ($1, $2, $3, 'admin', $4, 1)",
                [(name, *a) for a in _aliases(name)],
            )
            grants = [(name, *g) for g in _grants(name)]
            await conn.executemany(
                "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_by,"
                " revoked_at) VALUES ($1, $2, $3, 'writer', 'it', CASE WHEN $4 THEN now() END)",
                [*grants, (f"{name}-other", *grants[0][1:])],
            )
        finally:
            await conn.close()
        try:
            yield name
        finally:
            await pg.close_pool()


@clickhouse_authority
@pytest.mark.parametrize(_FIELDS, CASES)
async def test_which_tied_spellings_set_the_rank(
    org: str, subject: str, ranks: dict[str, int], held: list[str], capping: list[str]
) -> None:
    assert await grant_cache._read(org, subject) == _expected(org, ranks, held, capping)


@clickhouse_authority
async def test_a_spelling_tied_in_one_org_is_not_tied_in_another(org: str) -> None:
    # h@x holds a grant in the other org, but h is tied to h@x only in this one.
    assert (await grant_cache._read(f"{org}-other", "h")).ranks == {}
    assert (await grant_cache._read(f"{org}-other", "h@x")).ranks == {"live": 2}


@pytest.mark.parametrize(_FIELDS, CASES)
async def test_under_postgres_the_heads_give_the_same_grant_map(
    pg_org: str, subject: str, ranks: dict[str, int], held: list[str], capping: list[str]
) -> None:
    assert await grant_cache._read(pg_org, subject) == _expected(pg_org, ranks, held, capping)


async def test_under_postgres_a_spelling_tied_in_one_org_is_not_tied_in_another(
    pg_org: str,
) -> None:
    assert (await grant_cache._read(f"{pg_org}-other", "h")).ranks == {}
    assert (await grant_cache._read(f"{pg_org}-other", "h@x")).ranks == {"live": 2}


# ── the public principal ──────────────────────────────────────────────────

# The audience gate's statements: ClickHouse's, and the Postgres head's.
_GATE = REPO_ROOT / "schemas/migrations/347_audience_gate.sql"
_PG_GATE = REPO_ROOT / "schemas/pg_migrations/150_audience_gate.sql"


def _statement(path: Any) -> str:
    """The migration's one statement, without its comments and its closing `;`."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.startswith("--")).strip().rstrip(";")


async def _check_the_public_principal(org: str) -> None:
    tied = await grant_cache._read(org, "p@x")
    assert tied.ranks["col-pub"] == 0, "a row under a tied `public` never admits the person"
    assert tied.ranks["m-ns"] == 2 and "public" in tied.held
    principal = await grant_cache._read(org, "public")
    assert principal.ranks == {"col-pub": 2, "col-two": 2}, "it holds no row of the person"
    listed = await grants_repo.people_page(org, "col-two", after=None, limit=10, held={})
    assert sorted(p.subject for p in listed) == ["p@x", "public"]


async def _check_each_revoke_takes_its_own(org: str) -> None:
    """The rows `grants.revoke` takes on the collection both hold a row on: the person's
    alone for the person, the public principal's alone for `public`."""
    from server.identity.app import grants

    person, _ = await grants._live_grant_rows(org, "col-two", "p@x")
    assert [s for s, _ in person] == ["p@x"], "a revoke of the person leaves the public row"
    principal, _ = await grants._live_grant_rows(org, "col-two", "public")
    assert [s for s, _ in principal] == ["public"], "a revoke of public leaves the person's"


async def _check_revoked(org: str) -> None:
    assert not any((await grant_cache._read(org, "public")).ranks.values())
    assert (await grant_cache._read(org, "p@x")).ranks["col-two"] == 2, "the person's row stays"


@clickhouse_authority
async def test_a_tied_public_row_belongs_to_the_public_principal(org: str) -> None:
    await _check_the_public_principal(org)


async def test_under_postgres_a_tied_public_row_belongs_to_the_public_principal(
    pg_org: str,
) -> None:
    await _check_the_public_principal(pg_org)


@clickhouse_authority
async def test_a_revoke_of_the_person_or_of_public_takes_its_own_row(org: str) -> None:
    await _check_each_revoke_takes_its_own(org)


async def test_under_postgres_a_revoke_of_the_person_or_of_public_takes_its_own_row(
    pg_org: str,
) -> None:
    await _check_each_revoke_takes_its_own(pg_org)


@clickhouse_authority
async def test_the_gate_revokes_each_live_row_under_public_once(org: str) -> None:
    """The statement, held to this org: the live rows under `public` read revoked, none
    is live after it, and a second run writes no row."""
    client = _default_client()
    gate = f"{_statement(_GATE)} AND org = {{org:String}}"
    versions = (
        "SELECT count() AS n FROM loom.namespace_grants"
        " WHERE org = {org:String} AND lowerUTF8(subject) = 'public'"
    )
    live = (
        "SELECT count() AS n FROM loom.namespace_grants FINAL WHERE org = {org:String}"
        " AND lowerUTF8(subject) = 'public' AND revoked_at IS NULL"
    )
    await client.execute(gate, params={"org": org})
    await _check_revoked(org)
    assert (await client.query_one(live, params={"org": org}))["n"] == 0
    written = (await client.query_one(versions, params={"org": org}))["n"]
    await client.execute(gate, params={"org": org})
    assert (await client.query_one(versions, params={"org": org}))["n"] == written


async def test_under_postgres_the_gate_revokes_each_live_row_under_public_once(
    pg_org: str,
) -> None:
    import asyncpg

    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        assert await conn.execute(_statement(_PG_GATE)) == "UPDATE 2"
        assert await conn.execute(_statement(_PG_GATE)) == "UPDATE 0"
    finally:
        await conn.close()
    await _check_revoked(pg_org)
