"""The reads that take in every account or alias of an org, or every org's SSO links, run
as private work inside a request. Under ClickHouse-only `loom.namespaces` is sorted by
`(org, namespace)`, `loom.person_aliases` by `(org, person, address)` and `loom.sso_links`
by `(email, org, namespace)`. So a read of the accounts that hold an address, or of the
aliases at an address, takes in every such row of the org; a read of an org's links takes
in every org's links; and a read of one person's aliases, or of one email's links, takes
in the rest of their granules. Those reads are the grant folds of `grants.list`,
`grants.resolve` and a namespace's member count (the statement that folds each granted
spelling onto its person), a reader's contact rows (`reader_identity.resolve_reader(s)`),
the mail guard's person stores (`mail_guard.facts_for`), the alias claim check's reads
(`server.auth.alias_rows`), the addresses an admin mail goes to
(`namespaces.login_emails`), the users' contact rows of `admin.users`
(`admin_users._contacts`), the principal check of `person.export`
(`aliases.held_by_loom_principal`), the read of a namespace's links when `person.remove`
releases its account (`sso_links.forget_account`) and the reads before a link write
(`sso_links._write`). The request counts the same statements, rows and bytes, the same
`ch` and `pg` parts of `Server-Timing` and the same figures on its ledger row whether the
stores hold other principals' accounts, aliases and links, and another org's links, or
not, and answers the same. Each statement runs on clickhouse-local over the production
tables, and its rows read are clickhouse-local's own progress; the Postgres authority's
reads are checked with reads that note what a store's client notes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest

from server.auth import (
    alias_rows,
    aliases,
    context,
    pg_alias_rows,
    pg_sso_links,
    reader_identity,
    scim,
    sso_links,
)
from server.core import ch, governance_journal, grant_cache, leases, pg, request_work
from server.core.store import governance_outbox
from server.erasure.app import speaker_entries
from server.identity.api.models_grants import GrantsListInput, GrantsResolveInput
from server.identity.app import admin_users, grants, namespace_inventory
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces
from server.knowledge.app import mail_guard, org_identity
from server.knowledge.store import person_addresses
from server.observability.event_args import request_work_columns
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    NEWER_CAPITAL,
    NEWER_CAPITAL_LOWERED,
    assert_folds_apart,
    ddl,
    rows_read,
    run,
)

ORG = "o"
# A governed write's read of the stored rows, which the unit suite's fakes stand in for.
_STORED_ROWS = governance_journal._held
# The query tag of the request, and the op its first word names.
TAG, OP = "grants.list req-1", "grants.list"
_TABLES = (
    "namespace_grants",
    "namespaces",
    "sso_links",
    "person_aliases",
    "agent_events",
    "agent_events_private",
)
# The namespace's grants, the same in every world: one person under two spellings.
_GRANTS = """INSERT INTO loom.namespace_grants
(org, namespace, subject, role, granted_at, granted_by, revoked_at, version, status) VALUES
('o', 'mine', 'eve', 'writer', '2026-01-01 00:00:01', 'op', NULL, 1, 'active'),
('o', 'mine', 'pat@example.com', 'viewer', '2026-01-01 00:00:02', 'op', NULL, 1, 'active'),
('o', 'mine', 'pat', 'writer', '2026-01-01 00:00:03', 'op', NULL, 1, 'active'),
('o', 'mine', 'lee', 'viewer', '2026-01-01 00:00:04', 'op', NULL, 1, 'active')"""
# The namespace's people's accounts, a released spelling of one, one's link and alias.
_PEOPLE = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, released_aliases)"
    " VALUES ('o', 'home-eve', 'eve', 'eve@example.com', []),"
    " ('o', 'home-pat', 'pat', 'pat@example.com', ['pat@old.example.com'])",
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    " VALUES ('eve@example.com', 'o', 'home-eve', 1, 'admin', now64(3), 1)",
    "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by, version)"
    " VALUES ('o', 'eve', 'eve@mail.example.com', 'user', 'verified', 'eve', 1)",
)
# Other principals' accounts, each with a verified email and a released spelling, their
# links and their verified aliases.
_OTHERS = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, released_aliases)"
    " SELECT 'o', concat('home-member', toString(number)), concat('member', toString(number)),"
    " concat('member', toString(number), '@example.com'),"
    " [concat('member', toString(number), '@old.example.com')] FROM numbers(300)",
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    " SELECT concat('member', toString(number), '@example.com'), 'o',"
    " concat('home-member', toString(number)), 1, 'admin', now64(3), 1 FROM numbers(300)",
    "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by, version)"
    " SELECT 'o', concat('member', toString(number)),"
    " concat('member', toString(number), '@mail.example.com'), 'user', 'verified',"
    " concat('member', toString(number)), 1 FROM numbers(300)",
    # Another org's links: `loom.sso_links` sorts by email first, so they sort among the
    # org's own.
    "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, linked_at, version)"
    " SELECT concat('other', toString(number), '@other.example'), 'p',"
    " concat('home-other', toString(number)), 1, 'admin', now64(3), 1 FROM numbers(300)",
    # Merged, as a store's parts come to be: a person's rows share granules with others'.
    *(f"OPTIMIZE TABLE loom.{t} FINAL" for t in ("namespaces", "sso_links", "person_aliases")),
)


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Two stores that differ only in other principals' accounts, links and aliases, and in
    another org's links.
    The cases on them run real SQL, so they skip without the `clickhouse` binary."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    made = {"alone": (_GRANTS, *_PEOPLE), "registered": (_GRANTS, *_PEOPLE, *_OTHERS)}
    out = {}
    for name, rows in made.items():
        path = tmp_path_factory.mktemp(name)
        run([*(ddl(t) for t in _TABLES), *rows], "SELECT 1", path=path)
        out[name] = path
    return out


class _Measured:
    """A client over a world: each statement's rows read noted on the bound work, as the
    client notes a statement's summary (64 bytes a row), and the `log_comment` it would
    send. Rows come back typed as the driver types a grant's time. An insert is noted as a
    statement that reads nothing and kept here: every case shares the world."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.comments: list[str] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        request_work.note_ch_summary({"read_rows": 0, "read_bytes": 0, "elapsed_ns": 1_000_000})
        self.comments.append(str(ch.query_settings().get("log_comment", "")))
        self.inserted.append((table, rows))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        self.comments.append(str(ch.query_settings().get("log_comment", "")))
        for r in rows:
            if isinstance(r.get("granted_at"), str):
                r["granted_at"] = datetime.fromisoformat(r["granted_at"])
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


class _Counted(NamedTuple):
    """What one cold read answered and left on the request it ran in."""

    answer: Any
    # The counted statements, rows read and bytes read.
    work: tuple[int, int, int]
    timing: str  # the `Server-Timing` the request would send
    ledger: dict[str, str]  # the request's figures on its ledger row
    comments: list[str]  # each statement's `log_comment`


@pytest.fixture(autouse=True)
def _cold() -> Iterator[None]:
    """No grant map or tied spelling of the org outlives a case."""
    grant_cache.clear()
    aliases.invalidate_org(ORG)
    yield
    aliases.invalidate_org(ORG)


async def _counted(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    read: Callable[[], Awaitable[Any]],
    *,
    request: bool = True,
) -> _Counted:
    """One cold `read` in its own HTTP request under `TAG`, or with `request` False in a
    worker pass's own work."""
    grant_cache.clear()
    aliases.invalidate_org(ORG)
    client = _Measured(path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(alias_rows, "get_client", lambda: client)
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(TAG),
    ):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return _Counted(answer, work, timing, request_work_columns(bag), client.comments)


async def _apart(
    monkeypatch: pytest.MonkeyPatch, worlds: dict[str, Path], read: Callable[[], Awaitable[Any]]
) -> tuple[_Counted, _Counted]:
    """`read` in both worlds; fails when the request's figures or the answer differ."""
    alone = await _counted(monkeypatch, worlds["alone"], read)
    crowded = await _counted(monkeypatch, worlds["registered"], read)
    assert crowded.answer == alone.answer
    assert (crowded.work, crowded.timing, crowded.ledger) == (
        alone.work,
        alone.timing,
        alone.ledger,
    )
    return alone, crowded


# -- the grant folds ---------------------------------------------------------------------------


async def _grants_list() -> Any:
    out = await grants.handle_grants_list(GrantsListInput(org=ORG, namespace="mine"))
    return [(r.subject, tuple(r.also), r.role) for r in out.rows]


async def _grants_resolve() -> Any:
    asked = ["pat@example.com", "eve", "nobody@example.com"]
    out = await grants.handle_grants_resolve(
        GrantsResolveInput(org=ORG, namespace="mine", subjects=asked)
    )
    return [(r.asked, r.subject, r.role) for r in out.rows]


async def _member_count() -> Any:
    return await namespace_inventory._member_count(ORG, ["mine"])


@pytest.mark.parametrize(
    ("read", "answer"),
    [
        (
            _grants_list,
            [("lee", (), "viewer"), ("pat", ("pat@example.com",), "writer"), ("eve", (), "writer")],
        ),
        (
            _grants_resolve,
            [
                ("pat@example.com", "pat", "writer"),
                ("eve", "eve", "writer"),
                ("nobody@example.com", None, None),
            ],
        ),
        (_member_count, (3, 0)),
    ],
    ids=["grants.list", "grants.resolve", "member count"],
)
async def test_a_grant_fold_counts_no_account_of_the_org_on_the_request(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when the statement that folds each granted spelling onto its person counts on
    the request: under ClickHouse-only it takes in every account of the org, so a namespace
    viewer's `grants.list` would tell through its rows and bytes how many accounts the org
    holds. The fold and the namespace's grants are read in one statement, so the request
    counts neither."""
    alone, crowded = await _apart(monkeypatch, worlds, read)
    assert crowded.answer == answer
    assert crowded.comments and set(crowded.comments) == {OP}


# -- a reader's contact rows -------------------------------------------------------------------


def _shown(identity: reader_identity.ReaderIdentity | None) -> Any:
    return identity and (identity.subject, sorted(identity.emails), sorted(identity.domains))


async def _one_reader() -> Any:
    return _shown(await reader_identity.resolve_reader(ORG, "eve"))


async def _readers() -> Any:
    found = await reader_identity.resolve_readers(ORG, ["eve", "pat@example.com"])
    return {s: _shown(i) for s, i in found.items()}


async def _person_check() -> Any:
    return await reader_identity.refused_persons(ORG, ["pat@example.com", "box@example.com"])


@pytest.mark.parametrize(
    ("read", "answer"),
    [
        (_one_reader, ("eve", ["eve@example.com", "eve@mail.example.com"], [])),
        (
            _readers,
            {
                "eve": ("eve", ["eve@example.com", "eve@mail.example.com"], []),
                "pat@example.com": ("pat", ["pat@example.com"], []),
            },
        ),
        (_person_check, frozenset({"pat@example.com"})),
    ],
    ids=["one reader", "many readers", "person check"],
)
async def test_a_readers_contact_rows_count_no_work_on_the_request(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when the contact rows of a reader count on the request: under ClickHouse-only
    the statement reads every account of the org, by handle or address, and every org's SSO
    links, and a connected account, a consent, a source registration, an access
    explanation, an item check and a mirrored read each resolve a reader."""
    alone, crowded = await _apart(monkeypatch, worlds, read)
    assert crowded.answer == answer
    assert crowded.comments and set(crowded.comments) == {OP}


# -- the mail guard's person stores and the alias claim check --------------------------------


async def _held_by_accounts() -> Any:
    return await alias_rows.held_by_accounts(ORG, ["pat@example.com", "box@example.com"])


async def _released_by_accounts() -> Any:
    return await alias_rows.released_by_accounts(ORG, ["pat@old.example.com", "box@example.com"])


async def _addresses_named() -> Any:
    return await alias_rows.addresses_named(ORG, ["eve@mail.example.com", "box@example.com"])


async def _claim_check() -> Any:
    claim = alias_rows.AliasClaim("eve", "box@example.com", alias_rows.ADMIN, alias_rows.PENDING)
    return await alias_rows.check(ORG, [claim])


async def _own_aliases() -> Any:
    return [(r.person, r.address) for r in await alias_rows.own(ORG, ["eve"])]


async def _removal_handles() -> Any:
    return sorted(await alias_rows._handles(ORG, "eve@example.com"))


async def _directory_persons() -> Any:
    return await alias_rows.persons_of(ORG, ["pat@example.com", "box@example.com"])


async def _erasure_holders() -> Any:
    return await alias_rows.holders_of(ORG, ["pat@example.com"], ch.get_client())


async def _erasure_addresses() -> Any:
    return await alias_rows.stored_addresses(ORG, ["eve"], ["box@example.com"], ch.get_client())


async def _retirement_page() -> Any:
    return await alias_rows.directory_aliases(ORG, after=("", ""), limit=10)


@asynccontextmanager
async def _lease(name: str, **_: Any) -> AsyncIterator[bool]:
    """The org's alias lease, held at once."""
    yield True


async def _retirement_reread() -> Any:
    """A retirement's re-read of an alias it picked, which changed since the pick, so it
    writes nothing."""
    picked = alias_rows.AliasRow(
        ORG, "eve", "eve@mail.example.com", alias_rows.DIRECTORY, "verified", "", None, 0
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(leases, "cluster_lease", _lease)
        return await alias_rows.remove_unchanged(ORG, [picked])


@pytest.mark.parametrize(
    ("read", "answer"),
    [
        (_held_by_accounts, {"pat@example.com"}),
        (_released_by_accounts, {"pat@old.example.com"}),
        (_addresses_named, {"eve@mail.example.com"}),
        (_claim_check, ([alias_rows.AliasClaim("eve", "box@example.com", "admin", "pending")], 0)),
        (_own_aliases, [("eve", "eve@mail.example.com")]),
        (_removal_handles, ["eve", "eve@example.com"]),
        (_directory_persons, {"pat@example.com": "pat"}),
        (_erasure_holders, {"pat@example.com": {"pat"}}),
        (_erasure_addresses, {"eve@mail.example.com"}),
        (_retirement_page, []),
        (_retirement_reread, 0),
    ],
    ids=[
        "held by accounts",
        "released by accounts",
        "addresses named",
        "claim check",
        "own aliases",
        "removal handles",
        "directory persons",
        "erasure holders",
        "erasure addresses",
        "retirement page",
        "retirement re-read",
    ],
)
async def test_an_alias_row_read_counts_no_work_on_the_request(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when a read of `server.auth.alias_rows` counts on the request: under
    ClickHouse-only the accounts that hold an address, and the aliases at one, are every
    account and every alias of the org, and one person's aliases the rest of their
    granules."""
    alone, crowded = await _apart(monkeypatch, worlds, read)
    assert crowded.answer == answer
    assert crowded.comments and set(crowded.comments) == {OP}


async def _admins_mailed() -> Any:
    return await namespaces.login_emails(ORG, ["eve", "pat@example.com", "lee"])


async def _users_contacts() -> Any:
    every = await context.resolve_org_scope(ORG)  # auth off: every namespace
    rows = await admin_users._contacts(ch.get_client(), ORG, ["eve", "pat"], every)
    return sorted((r["subject"], r["contact"], r["verified_email"]) for r in rows)


async def _principal_check() -> Any:
    return await aliases.held_by_loom_principal(ORG, "box@example.com")


async def _links_forgotten() -> Any:
    """`person.remove` releasing an account none links, so it writes nothing."""
    return await sso_links.forget_account(ORG, "home-lee", "admin", ch=ch.get_client())


@pytest.mark.parametrize(
    ("read", "answer"),
    [
        (_admins_mailed, ["eve@example.com", "pat@example.com"]),
        (
            _users_contacts,
            [
                ("eve", "eve@example.com", "eve@example.com"),
                ("pat", "pat@example.com", "pat@example.com"),
            ],
        ),
        (_principal_check, False),
        (_links_forgotten, None),
    ],
    ids=["admins mailed", "users' contacts", "principal check", "links forgotten"],
)
async def test_another_read_of_every_orgs_links_counts_no_work_on_the_request(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when another read of an org's SSO links counts on the request: under
    ClickHouse-only it reads every org's links. Those that check a verified email also read
    every account of the org: the addresses of the admins a `namespace.join` mails (none of
    them the caller's) and of the admins a source's removal mails, and the caller's own
    address for an org deletion's receipt; the users' contact rows of `admin.users`; and
    `person.export`'s check of whether an address names a Loom principal, which also reads
    the org's whole ledger on a false answer. `person.remove` reads the links of the
    account it releases."""
    alone, crowded = await _apart(monkeypatch, worlds, read)
    assert crowded.answer == answer
    assert crowded.comments and set(crowded.comments) == {OP}


async def _linked_released() -> Any:
    """`person.remove` releasing an account a link names: the link is dropped."""
    client = cast(_Measured, ch.get_client())
    await sso_links.forget_account(ORG, "home-eve", "admin", ch=client)
    written = [r for table, rows in client.inserted if table == sso_links.TABLE for r in rows]
    return [(r["email"], r["org"], r["namespace"], r["linked"]) for r in written]


async def _record_inserted(rows: list[dict[str, Any]], **_: Any) -> None:
    """A governance record's outbox insert, sent through the request's client."""
    await ch.get_client().insert(governance_outbox.TABLE, rows)


@pytest.mark.parametrize("journal", ["", "bucket"], ids=["no journal", "journal"])
async def test_releasing_a_linked_account_counts_its_writes_alone(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, journal: str
) -> None:
    """Fails when a read before an unlink counts on the request: the email's newest version
    and, with a journal store, the written links' stored rows, read by key. Under
    ClickHouse-only `email` leads the key, so each takes in the rest of the email's
    granule, other orgs' links. The request counts the writes alone, the same in both
    worlds, under its tag."""
    monkeypatch.setattr(settings, "governance_journal_store", journal)
    monkeypatch.setattr(governance_journal, "_held", _STORED_ROWS)
    monkeypatch.setattr(governance_outbox, "insert_ch", _record_inserted)
    alone, crowded = await _apart(monkeypatch, worlds, _linked_released)
    assert crowded.answer == [("eve@example.com", ORG, "home-eve", 0)]
    # The link's insert, the org's grant watermark and, with a journal store, the unlink's
    # restrictive record before them; the reads carry the op alone.
    writes = 3 if journal else 2
    assert crowded.work == (writes, 0, 0)
    assert crowded.comments.count(TAG) == writes
    assert crowded.comments.count(OP) == (3 if journal else 2)


@pytest.fixture
def other_person_stores(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The mail guard's stores beside the account registry and the aliases, each a read
    noted as a store's client notes one, of as many rows as `rows["read"]` says: the
    provisioning store's users, the directory's people, the address history and the
    keep-out entries."""
    rows = {"read": 0}

    async def noted(*_: Any) -> set[Any]:
        request_work.note_ch_summary(
            {"read_rows": rows["read"], "read_bytes": 64 * rows["read"], "elapsed_ns": 1}
        )
        return set()

    monkeypatch.setattr(scim, "addresses_held", noted)
    monkeypatch.setattr(org_identity, "known_address", noted)
    monkeypatch.setattr(person_addresses, "held", noted)
    monkeypatch.setattr(speaker_entries, "emails_held", noted)
    return rows


async def test_the_mail_guards_facts_count_no_work_on_the_request(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, other_person_stores: dict[str, int]
) -> None:
    """Fails when a read of the mail guard's person stores counts on a namespace admin's
    `knowledge.source.update` with mail fields: each store holds other people's
    addresses, and the accounts and aliases are every one of the org's."""

    async def facts() -> Any:
        found = await mail_guard.facts_for(ORG, ["pat@example.com", "box@example.com"])
        return found.readable, sorted(found.person_forms)

    other_person_stores["read"] = 2
    alone = await _counted(monkeypatch, worlds["alone"], facts)
    other_person_stores["read"] = 500
    crowded = await _counted(monkeypatch, worlds["registered"], facts)
    assert alone.answer == crowded.answer == (True, ["pat@example.com"])
    assert (crowded.work, crowded.timing, crowded.ledger) == (
        alone.work,
        alone.timing,
        alone.ledger,
    )


async def test_a_worker_pass_counts_the_fold(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside a request the reads are for no caller, so a pass counts them where it counts
    its work, the org's every account included, under its own tag."""
    alone = await _counted(monkeypatch, worlds["alone"], _member_count, request=False)
    crowded = await _counted(monkeypatch, worlds["registered"], _member_count, request=False)
    assert alone.answer == crowded.answer
    assert alone.work[0] == crowded.work[0] > 1
    assert crowded.work[1] - alone.work[1] >= 300
    assert set(crowded.comments) == {TAG}


# -- the Postgres authority ------------------------------------------------------------------


async def _noted_pg(*_: Any, **__: Any) -> list[Any]:
    """A pooled Postgres statement, as the store's client notes one."""
    request_work.note_pg_statement(1.0)
    return []


async def _pg_fold() -> Any:
    return await grants_repo._person_of(ORG, ["pat@example.com"], {})


@asynccontextmanager
async def _transaction() -> AsyncIterator[None]:
    """A Postgres transaction that sends nothing of its own."""
    yield None


_HELD, _ACCOUNTS = (pg_alias_rows, "held"), (pg_alias_rows, "accounts")


@pytest.mark.parametrize(
    ("patched", "read"),
    [
        ([(pg, "fetch_rows")], _pg_fold),
        ([(pg_sso_links, "reader_rows")], _one_reader),
        ([(pg_sso_links, "reader_rows_many")], _readers),
        ([_ACCOUNTS], _held_by_accounts),
        ([(pg_alias_rows, "released")], _released_by_accounts),
        ([_HELD], _addresses_named),
        ([_HELD, _ACCOUNTS], _claim_check),
        ([(pg_alias_rows, "own")], _own_aliases),
        ([_ACCOUNTS], _removal_handles),
        ([_ACCOUNTS], _directory_persons),
        ([(pg_alias_rows, "directory_page")], _retirement_page),
        ([_HELD], _retirement_reread),
        ([(pg, "fetch_rows")], _admins_mailed),
    ],
    ids=[
        "grant fold",
        "one reader",
        "many readers",
        "held by accounts",
        "released by accounts",
        "addresses named",
        "claim check",
        "own aliases",
        "removal handles",
        "directory persons",
        "retirement page",
        "retirement re-read",
        "admins mailed",
    ],
)
async def test_a_postgres_registry_read_counts_no_work_on_the_request(
    monkeypatch: pytest.MonkeyPatch,
    patched: list[tuple[Any, str]],
    read: Callable[[], Awaitable[Any]],
) -> None:
    """Under the Postgres authority the same reads are private work too: the request's
    `pg` part and its ledger figures count none of them."""

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return subject

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", _transaction)
    monkeypatch.setattr(aliases, "canonical_subject", canonical)
    for module, attr in patched:
        monkeypatch.setattr(module, attr, _noted_pg)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        await read()
    assert (bag.pg_statements, request_work_columns(bag)) == (0, {})


async def test_the_postgres_contact_rows_of_admin_users_stay_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the users' contact rows of `admin.users` read the
    registry's head within the caller's org and the links' head by key, so the request
    counts that statement."""
    bag = request_work.RequestWork()
    counted: list[bool] = []

    async def fetch_rows(*_: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        counted.append(request_work.current() is bag)
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    unused: Any = None  # the Postgres arm sends nothing through the ClickHouse client
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        every = await context.resolve_org_scope(ORG)  # auth off: every namespace
        await admin_users._contacts(unused, ORG, ["eve"], every)
    assert counted == [True]
    assert bag.pg_statements == 1


async def test_a_postgres_grant_page_counts_its_grant_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the page reads the namespace's grants in statements of
    their own, which read no account (`_granted_subjects`, `_pg_people`), so the request
    counts both; the read of the granted spellings' accounts alone is private work."""
    bag = request_work.RequestWork()
    counted: dict[str, bool] = {}

    async def fetch_rows(sql: str, *_: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        if sql == grants_repo._PG_PERSON_ROWS:
            counted["accounts"] = request_work.current() is bag
            return []
        if "SELECT DISTINCT subject" in sql:
            counted["subjects"] = request_work.current() is bag
            return [{"subject": "pat@example.com"}]
        counted["page"] = request_work.current() is bag
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(grants_repo, "_default_client", lambda: None)
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        await grants_repo.people_page(ORG, "mine", after=None, limit=10, held={})
    assert counted == {"subjects": True, "accounts": False, "page": True}
    assert bag.pg_statements == 2


async def _admins_principal_check() -> Any:
    """An administrator of `mine` asking whether an address spelled with U+A7DC names a
    Loom principal."""
    return await aliases.held_by_loom_principal(
        ORG, f"{NEWER_CAPITAL}box@example.com", namespaces=["mine"]
    )


async def test_a_postgres_administrators_account_fold_counts_no_work_on_the_request(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority an administrator's check reads the grants of its
    namespaces with the ledger in one counted statement; the registry's head then reads
    back an account stored with U+019B, which `str.lower()` keeps apart from the address,
    and a statement of its own folds it with `lowerUTF8`, as private work. The request
    counts the first statement alone, and both are sent. Fails when the account fold
    counts on the request: whether it runs depends on other principals' accounts."""
    from server.core import mode_steps, pg_grants

    assert_folds_apart()

    async def fetch_rows(sql: str, *_: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        if "loom.namespace_grants" in sql:
            return []
        account = f"{NEWER_CAPITAL_LOWERED}box@example.com"
        return [{"owner_email": account, "contact_email": "", "verified": False}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(mode_steps, "_passed", {pg_grants.STEP, pg_sso_links.STEP})
    alone, crowded = await _apart(monkeypatch, worlds, _admins_principal_check)
    assert crowded.answer is True
    assert crowded.work[0] == 1
    assert crowded.comments == [TAG, OP]
