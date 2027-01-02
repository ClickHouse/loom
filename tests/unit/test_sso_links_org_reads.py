"""A read of one org's SSO links under ClickHouse-only reads that org's links, not every
org's. `loom.sso_links` sorts by `(email, org, namespace)`, so an `org` filter on the table
prunes nothing. The reads that check a verified email (`grant_sql.VERIFIED_EMAIL_SQL`), join
a reader's links or list a released account's links read the `by_org` projection, sorted by
`(org, namespace, email)`, and fold each key's versions themselves
(`grant_sql.org_links_sql`); a sign-in's read of an email's unlinked accounts reads the
email's links on the table's key. Each read runs on clickhouse-local over the production
tables, in two stores that differ only in other orgs' links, and its rows read are
clickhouse-local's own progress: in the crowded store each mention of the table reads at
most the two granules around the rows it asks for."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import alias_rows, aliases, context, reader_identity, sso_links
from server.core import grant_cache
from server.core.grant_sql import org_links_sql
from server.identity.api.models_grants import GrantsListInput
from server.identity.app import admin_users, grants
from server.identity.store import namespaces
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

pytestmark = pytest.mark.claim_cap  # the grant map reads real rows here

ORG = "o"
# The deployment's identity provider, whose sign-in evidence proves a domain.
ISSUER = "https://idp.example"
# Other orgs' links in the crowded store: 37 granules of the table.
OTHERS = 300_000
# The table's granule, which schema.sql sets.
GRANULE = 8192
_TABLES = (
    "namespace_grants",
    "namespaces",
    "sso_links",
    "person_aliases",
    "agent_events",
    "agent_events_private",
)
# A namespace's grants: one person under two spellings, and two others.
_GRANTS = """INSERT INTO loom.namespace_grants
(org, namespace, subject, role, granted_at, granted_by, revoked_at, version, status) VALUES
('o', 'mine', 'eve', 'writer', '2026-01-01 00:00:01', 'op', NULL, 1, 'active'),
('o', 'mine', 'pat@example.com', 'viewer', '2026-01-01 00:00:02', 'op', NULL, 1, 'active'),
('o', 'mine', 'pat', 'writer', '2026-01-01 00:00:03', 'op', NULL, 1, 'active'),
('o', 'mine', 'lee', 'viewer', '2026-01-01 00:00:04', 'op', NULL, 1, 'active')"""
# The org's accounts: eve's and pat's linked password accounts, lee's SSO account with
# its sign-in's evidence (an older version of it first), a self-signup account typing
# pat's address, unlinked, and kim's account, linked and then unlinked; eve's verified
# alias.
_PEOPLE = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, password_hash)"
    " VALUES ('o', 'home-eve', 'eve', 'eve@example.com', 'h'),"
    " ('o', 'home-pat', 'pat', 'pat@example.com', 'h'),"
    " ('o', 'home-lee', 'lee', 'lee@example.com', ''),"
    " ('o', 'home-max', 'max', 'pat@example.com', 'h'),"
    " ('o', 'home-kim', 'kim', 'kim@example.com', 'h')",
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version,"
    " hosted_domain, issuer) VALUES"
    " ('eve@example.com', 'o', 'home-eve', 1, 'admin', now64(3), 1, '', ''),"
    " ('pat@example.com', 'o', 'home-pat', 1, 'admin', now64(3), 1, '', ''),"
    " ('kim@example.com', 'o', 'home-kim', 1, 'admin', now64(3), 1, '', ''),"
    f" ('lee@example.com', 'o', 'home-lee', 1, 'lee', now64(3), 1, 'old.example', '{ISSUER}')",
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version,"
    " hosted_domain, issuer) VALUES"
    " ('kim@example.com', 'o', 'home-kim', 0, 'admin', now64(3), 2, '', ''),"
    f" ('lee@example.com', 'o', 'home-lee', 1, 'lee', now64(3), 2, 'example.com', '{ISSUER}')",
    "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by, version)"
    " VALUES ('o', 'eve', 'eve@mail.example.com', 'user', 'verified', 'eve', 1)",
)
# Other orgs' links, their emails sorting among the org's own, merged as a store's parts
# come to be.
_OTHER_ORGS = (
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    " SELECT concat(lower(hex(sipHash64(number))), '@other.example'),"
    " concat('p', toString(number % 1000)), concat('home-', toString(number)), 1, 'admin',"
    f" now64(3), 1 FROM numbers({OTHERS})",
    *(f"OPTIMIZE TABLE loom.{t} FINAL" for t in ("namespaces", "sso_links")),
)


@pytest.fixture(scope="module")
def stores(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Two stores that differ only in other orgs' links. The cases on them run real SQL, so
    they skip without the `clickhouse` binary."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    made = {"alone": (_GRANTS, *_PEOPLE), "crowded": (_GRANTS, *_PEOPLE, *_OTHER_ORGS)}
    out = {}
    for name, rows in made.items():
        path = tmp_path_factory.mktemp(name)
        run([*(ddl(t) for t in _TABLES), *rows], "SELECT 1", path=path)
        out[name] = path
    return out


class _Measured:
    """A client over a store that keeps each statement and the rows ClickHouse read for it.
    Rows come back typed as the driver types a grant's time."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.reads: list[tuple[str, int]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path)
        self.reads.append((sql, read))
        for r in rows:
            if isinstance(r.get("granted_at"), str):
                r["granted_at"] = datetime.fromisoformat(r["granted_at"])
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None

    async def insert(self, *_: Any, **__: Any) -> None:
        raise AssertionError("a read wrote")


@pytest.fixture(autouse=True)
def _oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sign-in through `ISSUER`, so a passwordless account's link evidence proves a domain."""
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)


@pytest.fixture(autouse=True)
def _cold() -> Iterator[None]:
    """No grant map or tied spelling of the org outlives a case."""
    grant_cache.clear()
    aliases.invalidate_org(ORG)
    yield
    grant_cache.clear()
    aliases.invalidate_org(ORG)


async def _measured(
    monkeypatch: pytest.MonkeyPatch, path: Path, read: Callable[[], Awaitable[Any]]
) -> tuple[Any, list[tuple[str, int]]]:
    """One cold `read` over the store at `path`: its answer and each statement's rows read."""
    grant_cache.clear()
    aliases.invalidate_org(ORG)
    client = _Measured(path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(alias_rows, "get_client", lambda: client)
    monkeypatch.setattr(sso_links, "get_client", lambda: client)
    return await read(), client.reads


async def _grant_map() -> Any:
    found = await grant_cache.grant_map(ORG, "pat")
    return sorted(found.ranks.items()), sorted(found.spellings)


async def _grants_list() -> Any:
    out = await grants.handle_grants_list(GrantsListInput(org=ORG, namespace="mine"))
    return [(r.subject, tuple(r.also), r.role) for r in out.rows]


def _shown(identity: reader_identity.ReaderIdentity | None) -> Any:
    return identity and (identity.subject, sorted(identity.emails), sorted(identity.domains))


async def _one_reader() -> Any:
    return _shown(await reader_identity.resolve_reader(ORG, "lee"))


async def _readers() -> Any:
    found = await reader_identity.resolve_readers(ORG, ["eve", "lee", "kim"])
    return {s: _shown(i) for s, i in found.items()}


async def _held_by_accounts() -> Any:
    return await alias_rows.held_by_accounts(ORG, ["pat@example.com", "kim@example.com"])


async def _admins_mailed() -> Any:
    return await namespaces.login_emails(ORG, ["eve", "pat@example.com", "kim@example.com"])


async def _users_contacts() -> Any:
    every = await context.resolve_org_scope(ORG)  # auth off: every namespace
    rows = await admin_users._contacts(_client(), ORG, ["eve", "max", "kim"], every)
    return sorted((r["subject"], r["contact"], r["verified_email"]) for r in rows)


async def _principal_check() -> Any:
    return await aliases.held_by_loom_principal(ORG, "pat@example.com")


async def _links_forgotten() -> Any:
    """`person.remove` releasing an account whose link was dropped, so it writes nothing."""
    return await sso_links.forget_account(ORG, "home-kim", "admin", ch=_client())


async def _unlinked() -> Any:
    found = await sso_links.unlinked_accounts("pat@example.com")
    return sorted(r["namespace"] for r in found)


async def _unlinked_in_org() -> Any:
    found = await sso_links.unlinked_accounts("kim@example.com", org=ORG)
    return sorted(r["namespace"] for r in found)


def _client() -> Any:
    from server.core.ch import get_client

    return get_client()


@pytest.mark.parametrize(
    ("read", "answer"),
    [
        (_grant_map, ([("mine", 2)], ["pat", "pat@example.com"])),
        (
            _grants_list,
            [("lee", (), "viewer"), ("pat", ("pat@example.com",), "writer"), ("eve", (), "writer")],
        ),
        (_one_reader, ("lee", ["lee@example.com"], ["example.com"])),
        (
            _readers,
            {
                "eve": ("eve", ["eve@example.com", "eve@mail.example.com"], []),
                "lee": ("lee", ["lee@example.com"], ["example.com"]),
                "kim": ("kim", [], []),
            },
        ),
        (_held_by_accounts, {"pat@example.com"}),
        (_admins_mailed, ["eve@example.com", "pat@example.com"]),
        (
            _users_contacts,
            [
                ("eve", "eve@example.com", "eve@example.com"),
                ("kim", "kim@example.com", ""),
                ("max", "pat@example.com", ""),
            ],
        ),
        (_principal_check, True),
        (_links_forgotten, None),
        (_unlinked, ["home-max"]),
        (_unlinked_in_org, ["home-kim"]),
    ],
    ids=[
        "grant map",
        "grants.list",
        "one reader",
        "many readers",
        "held by accounts",
        "admins mailed",
        "users' contacts",
        "principal check",
        "links forgotten",
        "unlinked accounts",
        "unlinked accounts of an org",
    ],
)
async def test_a_read_of_one_orgs_links_reads_none_of_another_orgs(
    stores: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when a read of the org's links, or of an email's, reads every org's links: its
    rows read, and with them its time, would grow with each org's links and tell another
    tenant's size. Both stores answer alike, with the same statements, and each statement
    reads in the crowded one at most two granules more per mention of the table."""
    alone, alone_reads = await _measured(monkeypatch, stores["alone"], read)
    crowded, crowded_reads = await _measured(monkeypatch, stores["crowded"], read)
    assert alone == crowded == answer
    assert [sql for sql, _ in crowded_reads] == [sql for sql, _ in alone_reads]
    assert any("loom.sso_links" in sql for sql, _ in crowded_reads)
    for (sql, few), (_, many) in zip(alone_reads, crowded_reads, strict=True):
        assert many - few <= 2 * GRANULE * sql.count("loom.sso_links"), sql


_LINK = (
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version,"
    " hosted_domain, issuer) VALUES"
)
_Row = tuple[str, str, int, int, str, str]


def _inserts(rows: list[_Row]) -> list[str]:
    """One insert per row of the org, so each is a part of its own, then another org's link of
    the same key."""
    values = [
        f"('{email}', 'o', '{ns}', {linked}, 'op', now64(3), {version}, '{hd}', '{iss}')"
        for email, ns, linked, version, hd, iss in rows
    ]
    return [
        *(f"{_LINK} {v}" for v in values),
        f"{_LINK} ('a@x', 'p', 'n', 1, 'op', now64(3), 9, '', '')",
    ]


def _shown_links(found: list[dict[str, Any]]) -> list[tuple[str, str, str, str]]:
    return [(r["email"], r["namespace"], r["hosted_domain"], r["issuer"]) for r in found]


_FOLDED = (
    "SELECT email, namespace, hosted_domain, issuer"
    f" FROM ({org_links_sql('hosted_domain', 'issuer')}) ORDER BY ALL"
)


@pytest.mark.parametrize(
    ("rows", "answer"),
    [
        ([("a@x", "n", 1, 1, "d.example", "")], [("a@x", "n", "d.example", "")]),
        ([("a@x", "n", 1, 1, "", ""), ("a@x", "n", 0, 2, "", "")], []),
        (
            [("a@x", "n", 1, 1, "", ""), ("a@x", "n", 0, 2, "", ""), ("a@x", "n", 1, 3, "", "i")],
            [("a@x", "n", "", "i")],
        ),
        # The highest version wins, whatever the order of the writes.
        ([("a@x", "n", 0, 5, "", ""), ("a@x", "n", 1, 4, "d.example", "")], []),
        # A link and an unlink of one version in two parts: the unlink.
        ([("a@x", "n", 1, 7, "", ""), ("a@x", "n", 0, 7, "", "")], []),
        ([("a@x", "n", 0, 7, "", ""), ("a@x", "n", 1, 7, "", "")], []),
        # One email's links to two accounts, and another org's link of the same key.
        (
            [("a@x", "n", 1, 1, "", ""), ("a@x", "m", 1, 1, "", ""), ("a@x", "n", 0, 2, "", "")],
            [("a@x", "m", "", "")],
        ),
    ],
    ids=["linked", "unlinked", "linked again", "out of order", "tie", "tie reversed", "keys"],
)
def test_the_fold_answers_each_keys_newest_version(rows: list[_Row], answer: list[Any]) -> None:
    """Fails when the org's links read from the projection answer otherwise than each key's
    newest version: the projection is read without FINAL, so the fold picks the row of the
    highest version, an unlink on a version tie while the two rows are in separate parts,
    and leaves out an unlinked key. Merges are stopped, so each row stays in its part."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    setup = [ddl("sso_links"), "SYSTEM STOP MERGES loom.sso_links", *_inserts(rows)]
    assert _shown_links(run(setup, _FOLDED, {"org": ORG})) == answer


@pytest.mark.parametrize(
    ("rows", "answer"),
    [
        ([("a@x", "n", 1, 7, "", ""), ("a@x", "n", 0, 7, "", "")], []),
        ([("a@x", "n", 0, 7, "", ""), ("a@x", "n", 1, 7, "", "")], [("a@x", "n", "", "")]),
        (
            [("a@x", "n", 1, 7, "a.example", ""), ("a@x", "n", 1, 7, "b.example", "")],
            [("a@x", "n", "b.example", "")],
        ),
    ],
    ids=["unlink last", "link last", "domain last"],
)
def test_a_merge_keeps_the_tied_row_written_last(
    tmp_path: Path, rows: list[_Row], answer: list[Any]
) -> None:
    """Pins what the fold answers for two rows of one version once a merge has met them: the
    part keeps the row written last, as FINAL answers, so the unlink wins a tie only until
    then, and of two links the one written last gives the signed domain and issuer."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    setup = [ddl("sso_links"), *_inserts(rows), "OPTIMIZE TABLE loom.sso_links FINAL"]
    folded = _shown_links(run(setup, _FOLDED, {"org": ORG}, path=tmp_path))
    final = run(
        [],
        "SELECT email, namespace, hosted_domain, issuer FROM loom.sso_links FINAL"
        " WHERE org = {org:String} AND linked = 1 ORDER BY ALL",
        {"org": ORG},
        path=tmp_path,
    )
    assert folded == _shown_links(final) == answer
