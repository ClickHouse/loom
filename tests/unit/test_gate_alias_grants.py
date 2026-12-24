"""The namespace gate admits a person by a grant stored under an address they proved as a
verified alias, one stored before the proof included (`grant_cache.GrantMap`): on
clickhouse-local against the real tables, in the grant map's one statement and in the gate's
uncached read of one namespace (`authz.grant_role_for`). The Postgres statement's arguments
and answer are checked by shape in test_grant_map_one_statement.py, and its SQL runs in
tests/integration/test_grant_cache_spellings.py.

Only an alias `alias_rows.admitted` would admit counts: a pending or removed one, one whose
person is deactivated or holds no verified email, one at an address another account holds,
and one at an address beyond ASCII admit nobody, and the address itself holds none of the
person's rows. Every alias write moves the org's grants watermark (`alias_rows.write`, and a
directory retirement's `alias_rows.remove_unchanged`), so a removal or a proof reaches this
process at once and every other at its next poll, as a deactivation does; a grant read that
cannot reach the aliases refuses."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import alias_rows, aliases, authz, pg_alias_rows
from server.auth.alias_rows import AliasRow
from server.core import grant_cache, pg
from server.core.errors import BackendUnavailableError
from server.operations.base import Role, rank_role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.claim_cap,  # the grant map reads real rows here
]

ORG = "acme"
KELVIN = "\u212a"  # KELVIN SIGN: `str.lower()` lowers it to the ASCII `k`


def _account(
    namespace: str, owner: str, email: str, *, password_hash: str = "", active: int = 1
) -> str:
    """An account row: an SSO account (its email verified) unless it has a password."""
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, active, created_at, updated_at) VALUES"
        f" ('{ORG}', '{namespace}', '{owner}', '{email}', '{password_hash}', {active},"
        " now() - 60, now() - 60)"
    )


def _alias(
    person: str,
    address: str,
    state: str = "verified",
    *,
    origin: str = alias_rows.ADMIN,
    version: int = 1,
) -> str:
    """An alias row: an admin's, entered by `ops`, unless `origin` is the directory's."""
    entered_by = "ops" if origin == alias_rows.ADMIN else ""
    return (
        "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by,"
        " proved_at, version) VALUES"
        f" ('{ORG}', '{person}', '{address}', '{origin}', '{state}', '{entered_by}', now(),"
        f" {version})"
    )


def _grant(namespace: str, subject: str, *, revoked: bool = False) -> str:
    revoked_at = "now()" if revoked else "NULL"
    return (
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status,"
        " granted_at, granted_by, revoked_at, version) VALUES"
        f" ('{ORG}', '{namespace}', '{subject}', 'writer', 'active', now(), 'ops',"
        f" {revoked_at}, 1)"
    )


SETUP = (
    ddl("namespaces"),
    ddl("sso_links"),
    ddl("person_aliases"),
    ddl("namespace_grants"),
    # ann: an SSO account with a verified alias, granted under it before the proof, and a
    # revoked row under it; a pending alias and a removed one, each granted.
    _account("ann", "ann", "ann@corp.example"),
    _alias("ann", "a.smith@old.example"),
    _alias("ann", "ann.p@old.example", "pending"),
    _alias("ann", "ann.r@old.example", "removed"),
    _grant("team-a", "a.smith@old.example"),
    _grant("team-c", "A.Smith@Old.example", revoked=True),
    _grant("team-p", "ann.p@old.example"),
    _grant("team-r", "ann.r@old.example"),
    _grant("team-h", "ann"),
    # bea: deactivated since her proof.
    _account("bea", "bea", "bea@corp.example", active=0),
    _alias("bea", "bea@old.example"),
    _grant("team-b", "bea@old.example"),
    # cy: five verified aliases. Another SSO account's email is the first (in another
    # case), an inactive account's login handle the second, an SSO account's email with a
    # Kelvin sign the third, another account's login handle with a Kelvin sign the fourth,
    # and an email a password account only typed the fifth.
    _account("cy", "cy", "cy@corp.example"),
    *(_alias("cy", a) for a in ("cy@old.example", "cy2@old.example", "kay@old.example")),
    _alias("cy", "kim@old.example"),
    _alias("cy", "cy3@old.example"),
    _account("dee", "dee", "Cy@Old.example"),
    _account("cy2-old", "cy2@old.example", "", active=0),
    _account("kel", "kel", f"{KELVIN}ay@old.example"),
    _account("kim", f"{KELVIN}im@old.example", "kim@corp.example"),
    _account("typo", "typo", "cy3@old.example", password_hash="argon2-hash"),
    *(
        _grant(ns, a)
        for ns, a in (
            ("team-cy1", "cy@old.example"),
            ("team-cy2", "cy2@old.example"),
            ("team-kay", "kay@old.example"),
            ("team-kim", "kim@old.example"),
            ("team-cy3", "cy3@old.example"),
        )
    ),
    # hal: three verified aliases no other account holds, each granted.
    _account("hal", "hal", "hal@corp.example"),
    *(_alias("hal", f"hal{n}@old.example") for n in (1, 2, 3)),
    *(_grant(f"team-hal{n}", f"hal{n}@old.example") for n in (1, 2, 3)),
    # eve: a password account whose email no provider vouched for.
    _account("eve", "eve", "eve@corp.example", password_hash="argon2-hash"),
    _alias("eve", "eve@old.example"),
    _grant("team-e", "eve@old.example"),
    # fay: an alias at an address with a letter beyond ASCII.
    _account("fay", "fay", "fay@corp.example"),
    _alias("fay", "fäy@old.example"),
    _grant("team-f", "fäy@old.example"),
    # gina: a login handle that is itself an email.
    _account("gina", "gina@corp.example", "gina@corp.example"),
    _alias("gina@corp.example", "g@acme.example"),
    _grant("team-g", "g@acme.example"),
)


class _CH(LocalCH):
    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    aliases._CACHE.clear()
    grant_cache.clear()
    yield
    aliases._CACHE.clear()
    grant_cache.clear()


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH(*SETUP)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "ranks", "aliased"),
    [
        # Granted under the address before the proof: the row admits ann, and its revoked
        # row in another case caps her claim there.
        ("ann", {"team-a": 2, "team-c": 0, "team-h": 2}, {"a.smith@old.example"}),
        ("ann@corp.example", {"team-a": 2, "team-c": 0, "team-h": 2}, {"a.smith@old.example"}),
        # Deactivated: no alias of hers is read.
        ("bea", {}, set()),
        # Held by another account (any case), an inactive account's handle, an email or a
        # handle with a Kelvin sign; an email a password account only typed holds nothing.
        ("cy", {"team-cy3": 2}, {"cy3@old.example"}),
        # No verified email of the person's own: no alias ties them.
        ("eve", {}, set()),
        # An address beyond ASCII ties nobody at the gate.
        ("fay", {}, set()),
        ("gina@corp.example", {"team-g": 2}, {"g@acme.example"}),
        # The address itself holds its own rows, none of the person's.
        ("a.smith@old.example", {"team-a": 2, "team-c": 0}, set()),
    ],
)
async def test_the_grant_map_holds_the_aliases_admitted_and_their_rows(
    ch: _CH, subject: str, ranks: dict[str, int], aliased: set[str]
) -> None:
    got = await grant_cache._read(ORG, subject)
    assert got.ranks == ranks
    assert got.held[0] == subject
    proved = {"a.smith@old.example", "ann.p@old.example", "ann.r@old.example", "bea@old.example"}
    proved |= {"cy@old.example", "cy2@old.example", "kay@old.example", "kim@old.example"}
    proved |= {"cy3@old.example"}
    proved |= {"eve@old.example", "fäy@old.example", "g@acme.example"}
    held = set(got.held) - {subject}
    assert held & proved == aliased
    # An entry is dropped by a grant written under any spelling it holds.
    assert aliased <= got.spellings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "limit", "aliased"),
    [
        # Past the cap, the first aliases in address order are read and the rest dropped.
        ("hal", 3, ["hal1@old.example", "hal2@old.example", "hal3@old.example"]),
        ("hal", 2, ["hal1@old.example", "hal2@old.example"]),
        # The cap cuts the verified aliases before the check that no other account holds
        # them: cy's first in address order, `cy2@old.example`, which an inactive
        # account's handle holds, takes the one place, so cy holds none rather than the
        # next one, `cy3@old.example`, which admits cy.
        ("cy", 1, []),
        ("cy", 2, ["cy3@old.example"]),
    ],
)
async def test_a_read_past_the_alias_cap_holds_fewer_aliases_never_more(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, subject: str, limit: int, aliased: list[str]
) -> None:
    """`_alias_limit()` bounds the aliases one read takes (`LIMIT`), in person and address
    order: a read past it holds fewer of them, and their rows set no rank."""
    monkeypatch.setattr(grant_cache, "_alias_limit", lambda: limit)
    got = await grant_cache._read(ORG, subject)
    assert [s for s in got.held if s.endswith("@old.example")] == aliased
    assert got.ranks == {"team-" + a.split("@")[0]: 2 for a in aliased}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "role"),
    [
        ("team-a", Role.WRITER),  # stored under the verified alias before the proof
        ("team-h", Role.WRITER),  # under the login handle
        ("team-p", None),  # a pending alias admits nothing
        ("team-r", None),  # nor a removed one
        ("team-c", None),  # the alias's row there is revoked
    ],
)
async def test_the_uncached_grant_read_admits_by_the_rows_the_map_does(
    ch: _CH, namespace: str, role: Role | None
) -> None:
    """`check_authorized` with no cached map reads one namespace's rows under the spellings
    the map holds, so neither of the gate's reads admits by a row the other refuses."""
    assert await authz.grant_role_for(ORG, namespace, "ann") == role
    assert rank_of(await grant_cache.grant_map(ORG, "ann"), namespace) == role


def rank_of(found: grant_cache.GrantMap, namespace: str) -> Role | None:
    return rank_role(found.rank(namespace) or 0)


@pytest.mark.asyncio
async def test_an_unreadable_alias_store_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the aliases unreadable (no such table), the one statement fails: the grant map
    refuses (503), and the uncached read answers no grant, the handle's own row included,
    never a map without the aliases' check."""
    from server.auth import fail_closed

    client = _CH(*(s for s in SETUP if "person_aliases" not in s))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    with pytest.raises(Exception, match="person_aliases"):
        await grant_cache._read(ORG, "ann")
    with pytest.raises(BackendUnavailableError):
        await grant_cache.grant_map(ORG, "ann")
    role, noted = await fail_closed.noting_failures(authz.grant_role_for(ORG, "team-h", "ann"))
    assert role is None and noted


# -- the watermark ----------------------------------------------------------------------------


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    client = KeptCH(tmp_path, *SETUP, ddl("acl_versions"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(alias_rows, "get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    return client


def _row(address: str, state: str, version: int) -> AliasRow:
    return AliasRow(
        org=ORG,
        person="ann",
        address=address,
        origin="admin",
        state=state,
        entered_by="ops",
        proved_at=datetime(2026, 1, 1),
        version=version,
    )


async def _marks(kept: KeptCH) -> int:
    rows = await kept.query_all(
        "SELECT sum(changes) AS n FROM loom.acl_versions"
        " WHERE org = {org:String} AND kind = 'grants'",
        {"org": ORG},
    )
    return int(rows[0]["n"])


@pytest.mark.asyncio
async def test_a_removal_or_a_proof_here_moves_the_watermark_and_applies_at_once(
    kept: KeptCH,
) -> None:
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-a") == 2
    await alias_rows.write([_row("a.smith@old.example", alias_rows.REMOVED, 2)])
    # This process reads again at once; every other one at its next poll.
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-a") is None
    assert await _marks(kept) == 1
    # The pending alias, proved: its row admits from the write on.
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-p") is None
    await alias_rows.write([_row("ann.p@old.example", alias_rows.VERIFIED, 2)])
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-p") == 2
    assert await _marks(kept) == 2


@pytest.mark.asyncio
async def test_a_directory_retirement_here_moves_the_watermark_and_applies_at_once(
    kept: KeptCH,
) -> None:
    """Fails when a retirement's write of `removed` over a directory alias
    (`alias_rows.remove_unchanged`) leaves the org's cached grant maps and alias generation
    as they were: the retired alias would keep admitting through a map read before it, here
    and in every other process, until `grant_cache_ttl_seconds`."""
    # The org identity source's directory holds ann's alias now, and a retirement picks it.
    await kept.execute(_alias("ann", "a.smith@old.example", origin=alias_rows.DIRECTORY, version=2))
    picked = await alias_rows.directory_aliases(ORG, after=("", ""), limit=10)
    assert [(a.address, a.origin) for a in picked] == [
        ("a.smith@old.example", alias_rows.DIRECTORY)
    ]
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-a") == 2
    generation = aliases.generation(ORG)
    assert await alias_rows.remove_unchanged(ORG, picked) == 1
    # This process reads again at once; every other one at its next poll.
    found = await grant_cache.grant_map(ORG, "ann")
    assert found.rank("team-a") is None and "a.smith@old.example" not in found.held
    assert await _marks(kept) == 1
    assert aliases.generation(ORG) > generation
    # The same page again: its row changed since the pick, so nothing is written or moved.
    generation = aliases.generation(ORG)
    assert await alias_rows.remove_unchanged(ORG, picked) == 0
    assert await _marks(kept) == 1
    assert aliases.generation(ORG) == generation


class _LostReply(KeptCH):
    """Writes an alias row, then loses the reply."""

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        await super().insert(table, rows, settings)
        if table == alias_rows.TABLE:
            raise TimeoutError("reply lost")


@pytest.mark.asyncio
async def test_a_removal_whose_reply_is_lost_still_moves_the_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _LostReply(tmp_path, *SETUP, ddl("acl_versions"))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(alias_rows, "get_client", lambda: client)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-a") == 2
    with pytest.raises(TimeoutError):
        await alias_rows.write([_row("a.smith@old.example", alias_rows.REMOVED, 2)])
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-a") is None
    assert await _marks(client) == 1


async def _another_process_writes(kept: KeptCH, statement: str) -> None:
    """A change another process made, with the watermark row its write adds."""
    await kept.execute(statement)
    await kept.insert("loom.acl_versions", [grant_cache.watermark_row(ORG)])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        # A removal of the alias.
        _alias("ann", "a.smith@old.example", "removed").replace(", 1)", ", 2)"),
        # A deactivation of ann's account.
        _account("ann", "ann", "ann@corp.example", active=0).replace("now() - 60", "now()"),
        # Another account coming to hold the address.
        _account("u-new", "u-new", "a.smith@old.example"),
    ],
    ids=["removal", "deactivation", "another-account"],
)
async def test_another_process_s_change_ends_the_alias_at_the_next_poll(
    kept: KeptCH, change: str
) -> None:
    await grant_cache.poll()
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-a") == 2
    await _another_process_writes(kept, change)
    # Served from the cache until this process hears the watermark move...
    assert (await grant_cache.grant_map(ORG, "ann")).rank("team-a") == 2
    await grant_cache.poll()
    # ...then read again: the stranded row admits ann no more.
    found = await grant_cache.grant_map(ORG, "ann")
    assert found.rank("team-a") is None and "a.smith@old.example" not in found.held


# -- the write under Postgres -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_alias_write_under_postgres_moves_the_watermark_in_its_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row and the org's grants generation commit in one `grant_cache.writing`
    transaction, which drops this process's maps and notifies the others after it."""

    changes: list[Any] = []
    upserted: list[tuple[Any, list[dict[str, Any]]]] = []
    conn = object()

    @asynccontextmanager
    async def writing() -> Any:
        yield grant_cache.Writing(conn, changes)

    async def upsert(c: Any, rows: list[dict[str, Any]]) -> None:
        upserted.append((c, rows))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(grant_cache, "writing", writing)
    monkeypatch.setattr(pg_alias_rows, "upsert", upsert)
    row = _row("a.smith@old.example", alias_rows.REMOVED, 2)
    await alias_rows.write([row, replace(row, org="globex")])
    ((on, rows),) = upserted
    assert on is conn and [r["org"] for r in rows] == [ORG, "globex"]
    assert [(c.org, c.subjects, c.kind) for c in changes] == [
        ("acme", None, grant_cache.GRANTS),
        ("globex", None, grant_cache.GRANTS),
    ]


@pytest.mark.asyncio
async def test_a_directory_retirement_under_postgres_moves_the_watermark_in_its_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a retirement's locked re-read and write of `removed` run in a transaction
    that moves no grants generation, or when a page whose rows all changed since its pick
    moves one."""

    changes: list[Any] = []
    upserted: list[tuple[Any, list[dict[str, Any]]]] = []
    reads: list[tuple[Any, bool]] = []
    conn = object()

    @asynccontextmanager
    async def writing() -> Any:
        yield grant_cache.Writing(conn, changes)

    # A plain transaction, which moves no generation: a retirement that used one would
    # fail on the recorded changes below, not on a missing pool.
    @asynccontextmanager
    async def transaction() -> Any:
        yield object()

    unchanged = _row("a.smith@old.example", alias_rows.VERIFIED, 1)
    rewritten = _row("ann.x@old.example", alias_rows.VERIFIED, 2)

    async def held(
        c: Any, org: str, addresses: Any, persons: Any, *, lock: bool = False
    ) -> list[dict[str, Any]]:
        reads.append((c, lock))
        return [asdict(unchanged), asdict(replace(rewritten, version=3))]

    async def upsert(c: Any, rows: list[dict[str, Any]]) -> None:
        upserted.append((c, rows))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(grant_cache, "writing", writing)
    monkeypatch.setattr(pg_alias_rows, "held", held)
    monkeypatch.setattr(pg_alias_rows, "upsert", upsert)
    generation = aliases.generation(ORG)
    assert await alias_rows.remove_unchanged(ORG, [unchanged, rewritten]) == 1
    assert [(c.org, c.subjects, c.kind) for c in changes] == [(ORG, None, grant_cache.GRANTS)]
    assert reads == [(conn, True)]
    ((on, rows),) = upserted
    assert on is conn
    assert [(r["address"], r["state"]) for r in rows] == [
        ("a.smith@old.example", alias_rows.REMOVED)
    ]
    assert aliases.generation(ORG) > generation
    # A page whose every row changed since its pick writes nothing and moves nothing.
    changes.clear()
    upserted.clear()
    generation = aliases.generation(ORG)
    assert await alias_rows.remove_unchanged(ORG, [rewritten]) == 0
    assert upserted == [] and changes == []
    assert aliases.generation(ORG) == generation
