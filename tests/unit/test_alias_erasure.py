"""A user erasure deletes the user's email aliases (`loom.person_aliases`) in both stores:
every row whose person is one of the user's spellings, or whose address is one the claim
check counts as the user's (their login handle or a verified email), in any state, under the
org's alias lease, its address kept in the address history first, and drops the cached alias
reads after, moving the org's grants watermark as every alias write does: the grant maps
hold a person's verified aliases. Another person's alias at an email the user's account
stores unverified stays, and the other rows the user entered as an org admin stay without
the user's name."""

from __future__ import annotations

import ast
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import alias_rows, pg_alias_rows
from server.core import grant_cache, mode_steps, pg, pg_grants
from server.core.grant_sql import VERIFIED_EMAIL_SQL
from server.erasure.app import saga_steps
from server.erasure.domain import receipts
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import mutations, steps_pg, steps_principals
from server.knowledge.store import person_addresses
from tests.unit.ch_fake import RecordingCH


@pytest.mark.asyncio
async def test_the_clickhouse_step_deletes_the_users_rows_and_blanks_what_they_entered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on("FROM loom.person_aliases", [{"n": 2}], times=1)
    ch.on("FROM loom.person_aliases", [{"n": 1}])
    ran: list[tuple[str, str, str, dict[str, Any]]] = []

    async def run_mutation(table: str, *, mutation: str, where: str, params: Any, **_: Any) -> None:
        ran.append((table, mutation, where, params))

    monkeypatch.setattr(mutations, "run_mutation", run_mutation)
    # lee's account stores lee@typed.example.com unverified: not an address of theirs.
    spellings, addresses = ["lee", "lee@example.com", "lee@typed.example.com"], ["lee"]
    assert (
        await steps_principals.delete_person_aliases_by_user("acme", spellings, addresses, ch=ch)
        == 3
    )
    (_, deleted, of_user, params), (_, blanked, entered, _) = ran
    # Every version of every row: a removed or pending row names the user too.
    counted_user, counted_entered = ch.calls
    assert of_user in counted_user.sql and entered in counted_entered.sql
    assert "FINAL" not in counted_user.sql + counted_entered.sql
    assert {table for table, *_ in ran} == {"loom.person_aliases"}
    # The person, stored lower-cased, by every spelling; the address by the user's own.
    assert deleted == "DELETE" and "has({spellings:Array(String)}, person)" in of_user
    assert "has({addresses:Array(String)}, address)" in of_user
    # The rows the user entered for others keep their person and address, not the user.
    assert blanked == "UPDATE entered_by = ''" and "lowerUTF8(entered_by)" in entered
    assert "person" not in entered and "address" not in entered
    assert params == {"org": "acme", "spellings": spellings, "addresses": addresses}


class _Conn:
    """A Postgres connection holding alias rows (person, address, who entered it): it
    answers the step's read with those its WHERE may hold and records each statement."""

    def __init__(self, rows: list[tuple[str, str, str]]) -> None:
        self.rows = rows
        self.asked: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
        self.asked.append((sql, args))
        return [
            {"person": person, "address": address, "entered_by": entered_by}
            for person, address, entered_by in self.rows
        ]

    async def execute(self, sql: str, *args: Any) -> str:
        self.asked.append((sql, args))
        return f"{sql.split()[0]} {len(args[1])}"


_Head = tuple[_Conn, list[Any], list[Any]]


@pytest.fixture
def head(monkeypatch: pytest.MonkeyPatch) -> _Head:
    """The head's rows, persons stored lower-cased, read back as `folded_or_wide` reads who
    entered them: `ÉMILE`'s capital is not ASCII, so `lower` under the "C" collation leaves
    it, and the step folds it in Python. Kim holds émile's verified email as an alias, pat
    the email émile's account stores unverified; émile entered ray's alias as an org
    admin, and an `Édith` entered élodie's. The changes its transaction records for the
    grant caches (`grant_cache.writing`) are kept too."""
    conn = _Conn(
        [
            ("émile", "emile@old.example.com", "op"),
            ("kim", "emile@example.com", "op"),
            ("pat", "emile@typed.example.com", "op"),
            ("élodie", "elodie@old.example.com", "Édith"),
            ("ray", "ray@old.example.com", "ÉMILE"),
        ]
    )
    marked: list[Any] = []
    changes: list[Any] = []

    @asynccontextmanager
    async def writing() -> Any:
        yield grant_cache.Writing(conn, changes)

    async def mark_step(c: Any, org: str) -> None:
        marked.append(c)

    monkeypatch.setattr(grant_cache, "writing", writing)
    monkeypatch.setattr(steps_pg, "_mark_step", mark_step)
    return conn, marked, changes


@pytest.mark.asyncio
async def test_the_postgres_step_deletes_and_marks_itself_in_one_transaction(
    head: _Head,
) -> None:
    conn, marked, changes = head
    spellings = ["émile", "emile@example.com", "emile@typed.example.com", "e\x00"]
    addresses = ["emile@example.com", "émile"]
    assert await steps_pg.delete_pg_person_aliases_by_user("acme", spellings, addresses) == 3
    (read, read_args), (delete, delete_args), (blank, blank_args) = conn.asked
    assert read.startswith(
        "SELECT person, address, entered_by FROM loom.person_aliases WHERE org = $1"
    )
    assert "person = ANY($2::text[])" in read and read.endswith("FOR UPDATE")
    assert "octet_length(entered_by) > length(entered_by)" in read
    assert read_args == ("acme", ["émile", "emile@example.com", "emile@typed.example.com"])
    # The user's own row and the row holding the user's verified email; never pat's alias at
    # the email the user's account stores unverified, nor another row the read brought back.
    assert delete.startswith("DELETE FROM loom.person_aliases WHERE org = $1")
    assert delete_args == ("acme", ["émile", "kim"], ["emile@old.example.com", "emile@example.com"])
    # The row the user entered for ray stays, without the user's name, one version above.
    assert blank.startswith(
        "UPDATE loom.person_aliases SET entered_by = '', version = version + 1 WHERE org = $1"
    )
    assert blank_args == ("acme", ["ray"], ["ray@old.example.com"])
    assert marked == [conn]
    # The deletion moves the org's grants watermark in the same transaction.
    assert [(c.org, c.subjects, c.kind) for c in changes] == [("acme", None, grant_cache.GRANTS)]
    conn.asked.clear()
    assert await steps_pg.delete_pg_person_aliases_by_user("a\x00", ["émile"], ["émile"]) == 0
    assert not conn.asked


@pytest.mark.asyncio
async def test_the_postgres_step_marks_itself_when_nothing_is_the_users(
    head: _Head,
) -> None:
    conn, marked, changes = head
    assert await steps_pg.delete_pg_person_aliases_by_user("acme", ["zoe"], ["zoe"]) == 0
    ((read, _),) = conn.asked
    assert read.startswith("SELECT") and marked == [conn]
    assert changes == []  # no alias went, so no grant map moves


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The saga steps' calls, in order: the lease, the address history's record of the rows'
    addresses, each store's delete, the grants watermark's move."""
    calls: list[str] = []

    async def changed(org: str, subjects: Any = None, *, kind: str = grant_cache.GRANTS) -> None:
        assert (org, subjects, kind) == ("acme", None, grant_cache.GRANTS)
        calls.append("watermark")

    async def folded(org: str, user_id: str) -> list[str]:
        return [user_id, f"{user_id}@example.com", f"{user_id}@typed.example.com"]

    async def addresses_of(org: str, names: list[str], ch: Any) -> list[str]:
        assert names == ["lee", "lee@example.com", "lee@typed.example.com"]
        return names[:2]

    async def stored(org: str, persons: Any, addresses: Any, ch: Any) -> set[str]:
        assert list(persons) == ["lee", "lee@example.com", "lee@typed.example.com"]
        assert list(addresses) == ["lee", "lee@example.com"]
        return {"lee.home@example.com", "lee@example.com"}

    async def record(org: str, addresses: Any, source: str) -> int:
        assert (org, sorted(addresses), source) == (
            "acme",
            ["lee.home@example.com", "lee@example.com"],
            person_addresses.ALIAS,
        )
        calls.append("kept")
        return len(addresses)

    @asynccontextmanager
    async def lease(org: str) -> Any:
        calls.append("lease")
        yield
        calls.append("released")

    def store(name: str) -> Any:
        async def delete(org: str, spellings: list[str], addresses: list[str]) -> int:
            assert spellings == ["lee", "lee@example.com", "lee@typed.example.com"]
            assert addresses == ["lee", "lee@example.com"]
            calls.append(name)
            return 1

        return delete

    monkeypatch.setattr(grant_cache, "changed", changed)
    monkeypatch.setattr(saga_steps, "folded_spellings", folded)
    monkeypatch.setattr(alias_rows, "addresses_of", addresses_of)
    monkeypatch.setattr(alias_rows, "claim_lease", lease)
    monkeypatch.setattr(alias_rows, "stored_addresses", stored)
    monkeypatch.setattr(person_addresses, "record", record)
    monkeypatch.setattr(saga_steps.pg_steps, "delete_pg_person_aliases_by_user", store("postgres"))
    monkeypatch.setattr(
        saga_steps.principal_steps, "delete_person_aliases_by_user", store("clickhouse")
    )
    return calls


@pytest.mark.asyncio
async def test_each_steps_delete_holds_the_alias_lease_where_writers_take_it(
    monkeypatch: pytest.MonkeyPatch, steps: list[str]
) -> None:
    by_name = dict(saga_steps.USER_STEPS)
    names = [n for n, _ in saga_steps.USER_STEPS]
    # Found by the spellings the directory still ties to the user: before their grants go.
    head, frozen = names.index("pg_person_aliases.delete"), names.index("person_aliases.delete")
    assert head + 1 == frozen < names.index("pg_grants.revoke")
    assert "pg_person_aliases.delete" in saga_steps.PG_ONLY_STEPS

    # The rows' addresses are kept in the history before any row goes, inside the lease, so
    # a mailbox at an address that was only the user's alias stays refused.
    assert await by_name["pg_person_aliases.delete"]("acme", "lee") == 1
    assert steps == ["lease", "kept", "postgres", "released"]
    steps.clear()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert await by_name["person_aliases.delete"]("acme", "lee") == 1
    # The watermark moves once the mutation has returned, inside the lease.
    assert steps == ["lease", "kept", "clickhouse", "watermark", "released"]
    steps.clear()
    # Under Postgres no writer touches the ClickHouse rows the head's copy left, and the
    # head's step kept their addresses.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await by_name["person_aliases.delete"]("acme", "lee") == 1
    assert steps == ["clickhouse"]


# -- the addresses an erasure takes as the user's --------------------------------------------

# lee's account: the login handle, the verified email, and a second row whose email the
# account stores unverified; kim's account holds a verified email of its own.
_ACCOUNTS = [
    {"owner_email": "Lee", "contact_email": "lee@example.com", "active": True, "verified": True},
    {
        "owner_email": "Lee",
        "contact_email": "lee@typed.example.com",
        "active": True,
        "verified": False,
    },
    {"owner_email": "kim", "contact_email": "kim@example.com", "active": True, "verified": True},
]
_SPELLINGS = ["lee", "lee@example.com", "lee@typed.example.com"]


@pytest.mark.asyncio
async def test_an_email_an_account_stores_unverified_is_no_address_of_the_user_in_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on("FROM loom.namespaces", _ACCOUNTS)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert await alias_rows.addresses_of("acme", _SPELLINGS, ch) == ["lee", "lee@example.com"]
    (read,) = ch.calls
    # Only a verified email is matched by its address; a handle in any state.
    contact = read.sql.split("OR (", 1)[1]
    assert "password_hash = ''" in contact and "LIMIT" in read.sql
    assert read.params["names"] == read.params["addresses"] == _SPELLINGS


@pytest.mark.asyncio
async def test_an_email_an_account_stores_unverified_is_no_address_of_the_user_in_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def ready(step: str) -> None:
        return None

    fetched: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fetched.append((sql, args))
        return _ACCOUNTS

    monkeypatch.setattr(mode_steps, "ready", ready)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_alias_rows.pg, "fetch", fetch)
    assert await alias_rows.addresses_of("acme", _SPELLINGS, None) == [
        "lee",
        "lee@example.com",
    ]
    ((sql, args),) = fetched
    assert "loom.namespaces" in sql and args == ("acme", _SPELLINGS, _SPELLINGS)
    assert await alias_rows.addresses_of("acme", [], None) == [] and len(fetched) == 1


# -- the spellings an entry of another caller's ledger row is matched by --------------------

# lee's account as above, and two more rows of it: one whose email is kim's verified email,
# which lee's account stores unverified, and one whose verified email pat's account
# holds verified too. pat's account also holds the address of one of lee's aliases. sam's
# account is deactivated.
_DIRECTORY = [
    *_ACCOUNTS,
    {"owner_email": "sam", "contact_email": "sam@example.com", "active": False, "verified": True},
    {"owner_email": "Lee", "contact_email": "kim@example.com", "active": True, "verified": False},
    {"owner_email": "Lee", "contact_email": "team@example.com", "active": True, "verified": True},
    {"owner_email": "pat", "contact_email": "team@example.com", "active": True, "verified": True},
    {
        "owner_email": "pat",
        "contact_email": "lee@held.example.com",
        "active": True,
        "verified": True,
    },
]
# lee's alias rows (person, address, state): one the directory admits as lee's, one not
# proved, one removed, and a verified one at an address pat's account holds; and a verified
# one of sam's that no other account holds.
_ALIASES = [
    ("lee", "lee@old.example.com", alias_rows.VERIFIED),
    ("lee", "lee@pending.example.com", alias_rows.PENDING),
    ("lee", "lee@gone.example.com", alias_rows.REMOVED),
    ("lee", "lee@held.example.com", alias_rows.VERIFIED),
    ("sam", "sam@old.example.com", alias_rows.VERIFIED),
]
_USER_SPELLINGS = [
    "kim@example.com",
    "lee",
    "lee@example.com",
    "lee@typed.example.com",
    "team@example.com",
]


def _stored_accounts(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The account rows a directory read answers. A read of one subject's ties answers the
    rows whose handle or email is the subject, in any letter case: the active ones where
    the statement keeps active accounts, the verified ones where it keeps verified emails.
    A read of the holders answers the rows whose handle is one of its names or whose
    verified email is one of its addresses, in any state."""
    if "sub" in params:
        sub = params["sub"].lower()
        active_only = "AND ifNull(active, true) = true" in sql
        verified_only = f"AND {VERIFIED_EMAIL_SQL}" in sql
        return [
            {"owner_email": row["owner_email"], "contact_email": row["contact_email"]}
            for row in _DIRECTORY
            if sub in (row["owner_email"].lower(), row["contact_email"].lower())
            and (row["active"] or not active_only)
            and (row["verified"] or not verified_only)
        ]
    names, addresses = set(params["names"]), set(params["addresses"])
    return [
        row
        for row in _DIRECTORY
        if row["owner_email"].lower() in names
        or (row["verified"] and row["contact_email"].lower() in addresses)
    ]


def _stored_aliases(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The alias rows a read answers: those whose person or whose address the statement
    names, in every state unless the statement leaves the removed ones out."""
    persons, addresses = set(params.get("persons", ())), set(params.get("addresses", ()))
    kept_out = {alias_rows.REMOVED} if "state != 'removed'" in sql else set()
    return [
        {"org": "acme", "person": person, "address": address, "origin": alias_rows.ADMIN}
        | {"state": state, "entered_by": "op", "proved_at": None, "version": 1}
        for person, address, state in _ALIASES
        if state not in kept_out and (person in persons or address in addresses)
    ]


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """The ClickHouse-only directory: the accounts of `_DIRECTORY` and the alias rows of
    `_ALIASES`, read by the saga's client and by the server's. No erasure of its users
    waits for a reconcile."""
    ch = RecordingCH().on("FROM loom.namespaces", _stored_accounts)
    ch.on("FROM loom.person_aliases", _stored_aliases)

    async def none_waiting(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(saga_steps.erasure_ledger, "waiting", none_waiting)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(saga_steps, "_default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


async def test_an_entry_is_matched_by_the_spellings_that_name_the_user_alone(
    directory: RecordingCH,
) -> None:
    """Fails when the entry list of a user erasure lacks the user id, the login handle, a
    verified email the user's account holds alone or an alias address the directory admits
    as the user's; or when it holds an email that account stores unverified, an address
    another account holds as its verified email, an address two accounts hold, or an
    alias address that is not proved, is removed or is held by another account; or when
    one of its four statements does not name the org by its bound parameter."""
    named = ["lee", "lee@example.com", "lee@old.example.com"]
    assert await saga_steps.naming_spellings("acme", "Lee", _USER_SPELLINGS) == named
    tie, accounts, aliases, admitted = directory.calls
    # Each statement keeps the rows of its own table by the org it binds. The table is
    # named with the predicate: the tie's text holds the predicate on another table too.
    tables = ["loom.namespaces", "loom.namespaces", "loom.person_aliases", "loom.namespaces"]
    for call, table in zip(directory.calls, tables, strict=True):
        assert f"FROM {table} FINAL WHERE org = {{org:String}} " in " ".join(call.sql.split())
        assert call.params["org"] == "acme"
    # The account's ties in any state, then the holders of every spelling in one read.
    assert tie.params["sub"] == "Lee" and "ifNull(active, true) = true" not in tie.sql
    assert accounts.params["names"] == accounts.params["addresses"] == _USER_SPELLINGS
    # The aliases of the user's account: the read names that person and no address.
    assert "FROM loom.person_aliases" in aliases.sql and aliases.params["persons"] == ["lee"]
    assert aliases.params["addresses"] == []
    assert "FROM loom.namespaces" in admitted.sql
    # Given the same spellings, the helper answers the same list for the account's verified email.
    assert await saga_steps.naming_spellings("acme", "lee@example.com", _USER_SPELLINGS) == named


async def test_the_entry_list_holds_the_accounts_verified_email_another_person_proved_as_an_alias(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the entry list of a user erasure leaves out the verified email of the
    user's account because another person holds a verified alias row at it: the account's
    hold decides whom the address names."""
    proved = ("pat", "lee@example.com", alias_rows.VERIFIED)
    monkeypatch.setitem(globals(), "_ALIASES", [*_ALIASES, proved])
    assert await saga_steps.naming_spellings("acme", "lee", _USER_SPELLINGS) == [
        "lee",
        "lee@example.com",
        "lee@old.example.com",
    ]
    # The ties, the holders, lee's own alias rows, then the read that judges them.
    assert len(directory.calls) == 4


async def test_no_read_judges_an_alias_for_an_account_that_holds_no_verified_alias(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a user erasure whose account holds no verified alias sends a read to
    judge aliases, or keeps in its entry list an email the account stores unverified."""
    # Of lee's alias rows, the one not proved and the removed one; pat's is verified.
    unverified = [alias for alias in _ALIASES if alias[2] != alias_rows.VERIFIED]
    proved = ("pat", "lee@typed.example.com", alias_rows.VERIFIED)
    monkeypatch.setitem(globals(), "_ALIASES", [*unverified, proved])
    assert await saga_steps.naming_spellings("acme", "lee", _USER_SPELLINGS) == [
        "lee",
        "lee@example.com",
    ]
    # Three reads, the ties, the holders and the alias rows: no account is read after them.
    assert ["FROM loom.namespaces" in call.sql for call in directory.calls] == [True, True, False]


async def test_the_entry_list_holds_an_email_the_account_stores_unverified_only_as_an_alias_the_directory_admits(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the entry list of a user erasure lacks an email the user's account
    stores unverified that the directory admits as the user's own verified alias, the
    account holding a verified email; when it holds that email where the directory does
    not admit the alias, the account having no verified email; or when the user steps'
    list holds it in either directory."""
    own = ("lee", "lee@typed.example.com", alias_rows.VERIFIED)
    monkeypatch.setitem(globals(), "_ALIASES", [*_ALIASES, own])
    assert await saga_steps.folded_spellings("acme", "lee") == _NAMED_ALONE
    assert await saga_steps.naming_spellings("acme", "lee", _NAMED_ALONE) == [
        "lee",
        "lee@example.com",
        "lee@old.example.com",
        "lee@typed.example.com",
    ]
    # lee's account with the email it stores unverified as its one email, and lee's alias at it.
    alone = [row for row in _DIRECTORY if row["contact_email"] == "lee@typed.example.com"]
    monkeypatch.setitem(globals(), "_DIRECTORY", alone)
    monkeypatch.setitem(globals(), "_ALIASES", [own])
    directory.calls.clear()
    # The ties, then the holders: the list reads no alias row.
    assert await saga_steps.folded_spellings("acme", "lee") == ["lee"]
    assert len(directory.calls) == 2
    assert await saga_steps.naming_spellings("acme", "lee", ["lee"]) == ["lee"]
    # The last of the four reads judges that alias, of an account with no verified email.
    assert len(directory.calls) == 6
    assert directory.calls[-1].params["names"] == ["lee", "lee@typed.example.com"]


@pytest.mark.parametrize("user_id", ["sam", "sam@example.com"])
async def test_the_entry_list_holds_the_alias_of_a_deactivated_account(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch, user_id: str
) -> None:
    """Fails when the ledger step of a user whose account is deactivated, named by its
    handle or by its verified email, binds an entry list without the handle, the verified
    email or a verified alias address no other account holds: the state of an account
    decides what it admits to, not which entries name it. The directory ties nothing to
    a deactivated account, so the user's spellings are the user id alone."""
    scrubbed: list[tuple[Any, ...]] = []

    async def scrub(*args: Any) -> int:
        scrubbed.append(args)
        return 1

    monkeypatch.setattr(saga_steps.memory_steps, "scrub_events_by_user", scrub)
    assert await saga_steps._step_scrub_events_by_user("acme", user_id) == 1
    named = ["sam", "sam@example.com", "sam@old.example.com"]
    assert scrubbed == [("acme", user_id, [user_id], named)]


async def test_a_user_id_two_accounts_hold_names_no_account(directory: RecordingCH) -> None:
    """Fails when the entry list of an erasure named by an address two accounts hold has
    more than that address: the handle of either account, an alias of either, or an email
    one of them stores unverified."""
    spellings = ["lee", "lee@typed.example.com", "pat", "team@example.com"]
    assert await saga_steps.naming_spellings("acme", "team@example.com", spellings) == [
        "team@example.com"
    ]
    # No account is the user's, so no alias is read: the ties, then the holders.
    assert ["FROM loom.namespaces" in call.sql for call in directory.calls] == [True, True]


async def test_a_user_id_no_account_holds_is_matched_alone(directory: RecordingCH) -> None:
    assert await saga_steps.naming_spellings("acme", "ray", ["ray"]) == ["ray"]
    assert ["FROM loom.namespaces" in call.sql for call in directory.calls] == [True, True]


async def test_the_holders_of_each_name_are_the_accounts_the_claim_check_counts(
    directory: RecordingCH,
) -> None:
    """A login handle, and a verified email of each account that holds it; an email an
    account stores unverified has no holder, and no name is no read."""
    assert await alias_rows.holders_of("acme", _USER_SPELLINGS, directory) == {
        "kim@example.com": {"kim"},
        "lee": {"lee"},
        "lee@example.com": {"lee"},
        "team@example.com": {"lee", "pat"},
    }
    assert await alias_rows.holders_of("acme", [], directory) == {}
    assert len(directory.calls) == 1


async def test_the_verified_pairs_are_those_of_the_persons(directory: RecordingCH) -> None:
    """The verified aliases of a person, in one read that names no address; an alias not
    proved or removed is no pair, and no person is no read."""
    assert await alias_rows.verified_pairs("acme", ["lee"], directory) == [
        ("lee", "lee@held.example.com"),
        ("lee", "lee@old.example.com"),
    ]
    assert await alias_rows.verified_pairs("acme", [], directory) == []
    (read,) = directory.calls
    assert read.params["persons"] == ["lee"]
    assert read.params["addresses"] == []


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param(1, id="the ties"),
        pytest.param(2, id="the holders"),
        pytest.param(3, id="the alias rows"),
        pytest.param(4, id="the admission"),
    ],
)
async def test_the_ledger_step_raises_when_a_read_of_the_entry_list_fails(
    monkeypatch: pytest.MonkeyPatch, refused: int
) -> None:
    """Fails when the ledger step of a user erasure sends a statement to the ledger, or
    another read, after one of the four reads of the entry list failed: the step fails
    closed."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # The recorder holds a statement before it asks for its answer: the n-th sees n.
        if len(ch.calls) == refused:
            raise RuntimeError("the directory cannot be read")
        stored = _stored_aliases if "FROM loom.person_aliases" in sql else _stored_accounts
        return stored(sql, params)

    ch = RecordingCH().on("FROM loom.namespaces", answer).on("FROM loom.person_aliases", answer)
    scrubbed: list[tuple[Any, ...]] = []

    async def spellings(org: str, user_id: str) -> list[str]:
        return _USER_SPELLINGS

    async def scrub(*args: Any) -> int:
        scrubbed.append(args)
        return 0

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(saga_steps, "_default_client", lambda: ch)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.memory_steps, "scrub_events_by_user", scrub)
    with pytest.raises(RuntimeError, match="cannot be read"):
        await saga_steps._step_scrub_events_by_user("acme", "lee")
    assert scrubbed == []
    # The reads end at the failed one; the third is the one read of the alias rows.
    alias_reads = [False, False, True, False][:refused]
    assert ["FROM loom.person_aliases" in call.sql for call in ch.calls] == alias_reads


async def test_the_ledger_step_binds_the_users_spellings_and_the_entry_list(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the ledger step passes one list for both, or binds a spelling another
    account holds: the columns are matched by the user's spellings (`folded_spellings`),
    an entry by those that name the user alone (`naming_spellings`), which also hold the
    alias address the directory admits as the user's."""
    scrubbed: list[tuple[Any, ...]] = []

    async def scrub(*args: Any) -> int:
        scrubbed.append(args)
        return 4

    monkeypatch.setattr(saga_steps.memory_steps, "scrub_events_by_user", scrub)
    assert await saga_steps._step_scrub_events_by_user("acme", "lee") == 4
    assert await saga_steps._step_scrub_events_by_user("acme", "kim@example.com") == 4
    named = ["kim", "kim@example.com"]
    assert scrubbed == [
        (
            "acme",
            "lee",
            ["lee", "lee@example.com"],
            ["lee", "lee@example.com", "lee@old.example.com"],
        ),
        ("acme", "kim@example.com", named, named),
    ]


async def test_the_newest_call_step_binds_the_entry_list(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest-call step of a user erasure hands its store function the org, the user
    id and the entry list (`naming_spellings`): the alias address the directory admits as
    the user's is in it, and no address another account holds."""
    deleted: list[tuple[Any, ...]] = []

    async def delete(*args: Any) -> int:
        deleted.append(args)
        return 2

    monkeypatch.setattr(saga_steps.memory_steps, "delete_last_seen_by_user", delete)
    assert await saga_steps._step_delete_last_seen_by_user("acme", "lee") == 2
    assert deleted == [("acme", "lee", ["lee", "lee@example.com", "lee@old.example.com"])]


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param(1, id="the ties"),
        pytest.param(2, id="the holders"),
        pytest.param(3, id="the alias rows"),
        pytest.param(4, id="the admission"),
    ],
)
async def test_the_newest_call_step_raises_when_a_read_of_the_entry_list_fails(
    monkeypatch: pytest.MonkeyPatch, refused: int
) -> None:
    """The newest-call step of a user erasure sends no statement to its table, and no
    other read, once one of the four reads of the entry list failed: the step fails
    closed."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # The recorder holds a statement before it asks for its answer: the n-th sees n.
        if len(ch.calls) == refused:
            raise RuntimeError("the directory cannot be read")
        stored = _stored_aliases if "FROM loom.person_aliases" in sql else _stored_accounts
        return stored(sql, params)

    ch = RecordingCH().on("FROM loom.namespaces", answer).on("FROM loom.person_aliases", answer)
    deleted: list[tuple[Any, ...]] = []

    async def spellings(org: str, user_id: str) -> list[str]:
        return _USER_SPELLINGS

    async def delete(*args: Any) -> int:
        deleted.append(args)
        return 0

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(saga_steps, "_default_client", lambda: ch)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.memory_steps, "delete_last_seen_by_user", delete)
    with pytest.raises(RuntimeError, match="cannot be read"):
        await saga_steps._step_delete_last_seen_by_user("acme", "lee")
    assert deleted == []
    assert len(ch.calls) == refused


def test_the_newest_call_step_runs_after_the_ledger_step_and_before_the_alias_steps() -> None:
    """The newest-call step of a user erasure runs after the ledger step, which rewrites
    the `subject` its table is filled from, and before each step that takes an address
    out of the entry list: the rewrite of the org identity source's memberships and the
    two alias steps."""
    names = [name for name, _ in saga_steps.USER_STEPS]
    step = names.index("subject_last_seen.delete")
    assert names.index("agent_events.scrub") < step
    for later in (
        "org_identity_members.rewrite",
        "pg_person_aliases.delete",
        "person_aliases.delete",
    ):
        assert step < names.index(later)


# -- the spellings the user steps select by --------------------------------------------------

_NAMED_ALONE = ["lee", "lee@example.com"]


async def test_a_users_spellings_leave_out_an_address_another_account_holds(
    directory: RecordingCH,
) -> None:
    """Fails when the spellings of a user erasure hold an address another account holds as
    its verified email, one a second account holds too or an email the account stores
    unverified, or lack the user id, the login handle or the account's verified email."""
    assert await saga_steps.folded_spellings("acme", "Lee") == _NAMED_ALONE
    tie, holders = directory.calls
    # The ties of the id, then the holders of every tied spelling in one read.
    assert tie.params["sub"] == "Lee" and "names" not in tie.params
    assert holders.params["names"] == holders.params["addresses"] == _USER_SPELLINGS
    # The list reads no alias row.
    assert not any("loom.person_aliases" in call.sql for call in directory.calls)


@pytest.mark.parametrize(
    ("user_id", "spellings"),
    [
        ("kim@example.com", ["kim", "kim@example.com"]),
        ("team@example.com", ["team@example.com"]),
        ("pat", ["lee@held.example.com", "pat"]),
    ],
)
async def test_a_users_spellings_hold_no_handle_and_no_address_of_another_account(
    directory: RecordingCH, user_id: str, spellings: list[str]
) -> None:
    """Fails when the spellings of an erasure named by an address hold the login handle of
    an account that stores the address and does not hold it, when those of an erasure named
    by an address two accounts hold are more than the address, or when those of a login
    handle hold an address a second account holds too."""
    assert await saga_steps.folded_spellings("acme", user_id) == spellings
    # The ties, then the holders: the list reads no alias row.
    assert ["FROM loom.namespaces" in call.sql for call in directory.calls] == [True, True]


@pytest.mark.parametrize(
    ("user_id", "spellings", "reads"),
    [
        ("lee@example.com", ["lee", "lee@example.com"], 2),
        ("lee@typed.example.com", ["lee@typed.example.com"], 2),
        ("kim", ["kim", "kim@example.com"], 2),
        ("sam", ["sam"], 1),
        ("sam@example.com", ["sam@example.com"], 1),
        ("ray", ["ray"], 1),
        ("", [], 0),
    ],
)
async def test_a_users_spellings_hold_what_the_directory_ties_to_them_alone(
    directory: RecordingCH, user_id: str, spellings: list[str], reads: int
) -> None:
    """Fails when the spellings of a user erasure lack the handle or the verified email of
    the one account that holds the id; when an id no account holds (an email an account
    stores unverified), or one the directory ties nothing to (a deactivated account's, one
    no account has, an empty one), answers more than itself; or when the list sends
    another count of reads than it needs: one where nothing is tied (none for an empty
    id), and the holders in a second."""
    assert await saga_steps.folded_spellings("acme", user_id) == spellings
    assert len(directory.calls) == reads


def _with_alias_of(holder: str) -> dict[str, Any]:
    """The file's directory with a verified alias of `holder` at the email lee's account
    stores unverified."""
    return {"_ALIASES": [*_ALIASES, (holder, "lee@typed.example.com", alias_rows.VERIFIED)]}


# The file's directory with an active account `ray` that stores the same email unverified.
_RAY_STORES_IT = {
    "_DIRECTORY": [
        *_DIRECTORY,
        {
            "owner_email": "ray",
            "contact_email": "lee@typed.example.com",
            "active": True,
            "verified": False,
        },
    ]
}


@pytest.mark.parametrize(
    ("change", "user_id"),
    [
        *[
            ({}, user_id)
            for user_id in (
                "Lee",
                "lee@example.com",
                "lee@typed.example.com",
                "kim@example.com",
                "team@example.com",
                "pat",
                "sam",
                "ray",
            )
        ],
        *[
            (_with_alias_of(holder), user_id)
            for holder in ("pat", "sam", "ray")
            for user_id in ("lee", "lee@typed.example.com")
        ],
        *[(_RAY_STORES_IT, user_id) for user_id in ("lee", "lee@typed.example.com", "ray")],
    ],
)
async def test_both_lists_hold_only_what_the_users_account_alone_holds(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], user_id: str
) -> None:
    """Fails when a list of a user erasure holds, beside the user id, a spelling that the
    one account holding the id does not hold alone: the user steps' list a spelling with
    no holder, with a second holder or of an id no one account holds, the entry list a
    spelling another account holds; when the entry list lacks a spelling of the user
    steps' list; or when either holds an email an account stores unverified that is not
    the id, whoever holds a verified alias at it and however many accounts store it."""
    for name, value in change.items():
        monkeypatch.setitem(globals(), name, value)
    uid = user_id.lower()
    spellings = await saga_steps.folded_spellings("acme", user_id)
    named = await saga_steps.naming_spellings("acme", user_id, spellings)
    assert uid in spellings and set(spellings) <= set(named)
    holders = await alias_rows.holders_of("acme", {*spellings, *named}, directory)
    mine = holders.get(uid, set())
    for spelling in set(spellings) - {uid}:
        assert len(mine) == 1 and holders.get(spelling) == mine, spelling
    for spelling in set(named) - {uid}:
        assert len(mine) == 1 and holders.get(spelling, mine) == mine, spelling
    for held in (spellings, named):
        assert "lee@typed.example.com" not in set(held) - {uid}


async def test_the_alias_steps_find_rows_by_the_users_spellings(directory: RecordingCH) -> None:
    """Fails when the names the alias steps of a user erasure select by hold the handle of
    another account or an address a second account holds: the persons are the user's
    spellings, the addresses those of them the claim check counts as held."""
    named = ["kim", "kim@example.com"]
    assert await saga_steps._alias_names("acme", "kim@example.com") == (named, named)
    assert await saga_steps._alias_names("acme", "lee") == (_NAMED_ALONE, _NAMED_ALONE)


async def test_the_org_identity_step_selects_by_the_users_spellings(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the org identity step of a user erasure writes `erased` for an address
    that is not one of the user's spellings, or rewrites or deletes memberships by a
    spelling that is not."""
    calls: list[tuple[str, list[str]]] = []

    def record(name: str) -> Any:
        async def call(org: str, spellings: list[str]) -> int:
            calls.append((name, list(spellings)))
            return 1

        return call

    async def no_source(org: str) -> None:
        return None

    monkeypatch.setattr(saga_steps.org_identity, "write_erased", record("erased"))
    monkeypatch.setattr(saga_steps.org_identity, "source_of", no_source)
    monkeypatch.setattr(saga_steps.org_identity, "rewrite_members", record("rewritten"))
    monkeypatch.setattr(
        saga_steps.ledger_steps, "delete_org_identity_members_by_user", record("deleted")
    )
    assert await saga_steps._step_rewrite_org_identity_members_by_user("acme", "lee") == 2
    assert calls == [
        ("erased", ["lee@example.com"]),
        ("rewritten", _NAMED_ALONE),
        ("deleted", _NAMED_ALONE),
    ]


async def test_the_census_and_a_step_bind_the_users_spellings(
    directory: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the census of a user scope or a step that passes the list on binds
    another list than the user's spellings, or when a census of another scope reads the
    directory."""
    assert await saga_steps.census_spellings("acme", "user_id", "lee") == _NAMED_ALONE
    read = len(directory.calls)
    assert await saga_steps.census_spellings("acme", "namespace", "lee") == []
    assert len(directory.calls) == read
    bound: list[tuple[str, list[str]]] = []

    async def record(org: str, spellings: list[str]) -> int:
        bound.append((org, list(spellings)))
        return 1

    monkeypatch.setattr(saga_steps.ledger_steps, "delete_knowledge_gaps_by_user", record)
    monkeypatch.setattr(saga_steps.ledger_steps, "delete_search_misses_by_user", record)
    assert await saga_steps._step_delete_search_misses_by_user("acme", "lee") == 2
    assert bound == [("acme", _NAMED_ALONE)] * 2


@pytest.mark.parametrize(
    "refused", [pytest.param("sub", id="the ties"), pytest.param("names", id="the holders")]
)
async def test_a_step_raises_when_a_read_of_the_users_spellings_fails(
    monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    """Fails when a step of a user erasure sends a statement after the read of the user's
    ties, or the read of who holds the tied spellings, failed: the step fails closed."""

    def accounts(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # The tie is the registry read that binds `sub`; the holders read binds `names`.
        if refused in params:
            raise RuntimeError("the directory cannot be read")
        return _stored_accounts(sql, params)

    ch = RecordingCH().on("FROM loom.namespaces", accounts)
    sent: list[tuple[Any, ...]] = []

    async def record(*args: Any) -> int:
        sent.append(args)
        return 0

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(saga_steps, "_default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(saga_steps.ledger_steps, "delete_knowledge_gaps_by_user", record)
    monkeypatch.setattr(saga_steps.ledger_steps, "delete_search_misses_by_user", record)
    with pytest.raises(RuntimeError, match="cannot be read"):
        await saga_steps._step_delete_search_misses_by_user("acme", "lee")
    assert sent == []
    assert len(ch.calls) == {"sub": 1, "names": 2}[refused]


_Fetches = list[tuple[str, tuple[Any, ...]]]


@pytest.fixture
def postgres_directory(monkeypatch: pytest.MonkeyPatch) -> tuple[_Fetches, RecordingCH]:
    """The directory under the Postgres authority: the accounts of `_DIRECTORY` and the
    alias rows of `_ALIASES`, read from the heads. The fetches, each as its text and its
    arguments, and the ClickHouse client of the saga and of the server, which answers no
    statement."""
    fetched: _Fetches = []

    async def ready(step: str) -> None:
        return None

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fetched.append((sql, args))
        if "FROM loom.person_aliases" in sql:
            return _stored_aliases(sql, {"addresses": args[1], "persons": args[2]})
        if "AS verified" in sql:  # the holders read alone says whether an email is verified
            return _stored_accounts(sql, {"names": args[1], "addresses": args[2]})
        # A tie keeps the rows its ClickHouse statement keeps: active accounts where the
        # text keeps them, verified emails where the text keeps them.
        marks = [
            "AND ifNull(active, true) = true" if "AND n.active" in sql else "",
            f"AND {VERIFIED_EMAIL_SQL}" if f"AND {pg_grants.VERIFIED_EMAIL}" in sql else "",
        ]
        return _stored_accounts(" ".join(marks), {"sub": args[1]})

    ch = RecordingCH()
    monkeypatch.setattr(mode_steps, "ready", ready)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(saga_steps, "_default_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return fetched, ch


async def test_a_users_spellings_are_read_from_the_heads_under_the_postgres_authority(
    postgres_directory: tuple[_Fetches, RecordingCH],
) -> None:
    """Fails when, under the Postgres authority, the spellings of a user erasure are another
    list than the ClickHouse-only one, are read in more than two fetches of the heads (the
    ties, the holders), fetch an alias row, or send a ClickHouse statement."""
    fetched, ch = postgres_directory
    assert await saga_steps.folded_spellings("acme", "lee") == _NAMED_ALONE
    tie, holders = fetched
    # The tie keeps active accounts and any email, as its ClickHouse statement does.
    assert tie[1] == ("acme", "lee") and "AND n.active" in tie[0]
    assert holders[1] == ("acme", _USER_SPELLINGS, _USER_SPELLINGS)
    assert not any("loom.person_aliases" in sql for sql, _ in fetched)
    assert ch.calls == []


async def test_the_entry_list_is_read_from_the_heads_under_the_postgres_authority(
    postgres_directory: tuple[_Fetches, RecordingCH],
) -> None:
    """Fails when, under the Postgres authority, the entry list of a user erasure is another
    list than the ClickHouse-only one, is read in more than four fetches of the heads,
    binds a fetch to another org, or sends a ClickHouse statement."""
    fetched, ch = postgres_directory
    named = ["lee", "lee@example.com", "lee@old.example.com"]
    assert await saga_steps.naming_spellings("acme", "Lee", _USER_SPELLINGS) == named
    tie, holders, aliases, admission = fetched
    # The account's ties in any state, then the holders of every spelling in one fetch.
    assert tie[1] == ("acme", "Lee") and "AND n.active" not in tie[0]
    assert "SELECT DISTINCT" in holders[0]
    assert holders[1] == ("acme", _USER_SPELLINGS, _USER_SPELLINGS)
    # The alias rows of the user's account: the fetch names that person and no address.
    assert aliases[0].endswith(
        "WHERE org = $1 AND (address = ANY($2::text[]) OR person = ANY($3::text[]))"
    )
    assert aliases[1] == ("acme", [], ["lee"])
    # The accounts that decide the admission of the account's two verified aliases.
    proved = ["lee@held.example.com", "lee@old.example.com"]
    assert "SELECT DISTINCT" in admission[0]
    assert admission[1] == ("acme", ["lee", *proved], proved)
    seen = list(fetched)
    for user_id, listed, fetches in [
        # A deactivated account: its handle, its verified email and its verified alias.
        ("sam", ["sam", "sam@example.com", "sam@old.example.com"], 4),
        # An account with no verified alias: no fetch decides an admission.
        ("kim@example.com", ["kim", "kim@example.com"], 3),
        # An id no account holds: the ties, then the holders.
        ("ray", ["ray"], 2),
    ]:
        fetched.clear()
        assert await saga_steps.naming_spellings("acme", user_id, [user_id]) == listed
        assert len(fetched) == fetches
        seen += fetched
    assert all("org = $1" in sql and args[0] == "acme" for sql, args in seen)
    assert ch.calls == []


@pytest.mark.parametrize(
    ("account", "user_id", "spellings"),
    [
        (
            {
                "owner_email": "ray",
                "contact_email": "lee@typed.example.com",
                "active": True,
                "verified": False,
            },
            "lee@typed.example.com",
            ["lee@typed.example.com"],
        ),
        (
            {
                "owner_email": "lee@typed.example.com",
                "contact_email": "",
                "active": False,
                "verified": False,
            },
            "lee",
            ["lee", "lee@example.com"],
        ),
    ],
)
async def test_a_users_spellings_hold_no_handle_of_two_storing_accounts_and_no_handle_of_another(
    directory: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
    account: dict[str, Any],
    user_id: str,
    spellings: list[str],
) -> None:
    """Fails when the spellings of an erasure named by an address no account holds that
    two active accounts store hold the login handle of either, or when those of a login
    handle hold an email the account stores that is the login handle of another account,
    a deactivated one too: an account holds its login handle in any state."""
    monkeypatch.setitem(globals(), "_DIRECTORY", [*_DIRECTORY, account])
    assert await saga_steps.folded_spellings("acme", user_id) == spellings
    # The ties, then the holders: the list reads no alias row.
    assert ["FROM loom.namespaces" in call.sql for call in directory.calls] == [True, True]


# -- the emails the entity step and the census key -------------------------------------------


def _email_hashes(*emails: str) -> list[str]:
    """The person hashes of `emails`, as a user saga pins them."""
    return sorted(person_hash("acme", "email", email) for email in emails)


@pytest.fixture
def keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The entity person keys read as the person hashes they are drawn from, so a case
    names the emails keyed with no entity hash key loaded."""

    async def keys(hashes: list[str]) -> list[str]:
        return sorted(hashes)

    monkeypatch.setattr(saga_steps, "scope_entity_keys", keys)


@pytest.mark.usefixtures("keyed")
@pytest.mark.parametrize(
    ("user_id", "emails", "reads"),
    [
        ("Lee", ["lee@example.com"], 3),
        ("team@example.com", ["team@example.com"], 3),
        ("kim@example.com", ["kim@example.com"], 3),
        ("sam@example.com", ["sam@example.com"], 2),
        ("sam", [], 1),
        ("ray", [], 1),
    ],
)
async def test_the_entity_keys_of_a_user_are_those_of_the_verified_emails_among_their_spellings(
    directory: RecordingCH, user_id: str, emails: list[str], reads: int
) -> None:
    """Fails when the entity step, a census or the pin of a user erasure keys a verified
    email of the user's account that a second account holds verified too, lacks the
    verified email only that account holds or an id that is itself an address, or keys
    anything for an id that is no address and has no verified email; or when the keys send
    another count of reads than they need: the verified ties in one, and the user's
    spellings after it, sent only where the verified ties answer an email (a verified
    email, or the id itself where it is an address)."""
    hashes = _email_hashes(*emails)
    assert await saga_steps.verified_contact_keys("acme", user_id) == hashes
    assert len(directory.calls) == reads
    assert await saga_steps.census_contact_keys("acme", "user_id", user_id) == hashes
    row: dict[str, Any] = {"id": "e1", "detail": "", "requested_at": datetime(2026, 3, 4)}
    await saga_steps.pin_person_hashes("acme", user_id, row)  # type: ignore[arg-type]
    assert receipts.pinned_person_hashes(row) == hashes


@pytest.mark.usefixtures("keyed")
async def test_a_saga_keys_the_person_hashes_its_row_pins_with_no_directory_read(
    directory: RecordingCH,
) -> None:
    """Fails when, inside `pinning_in` over a row that pins person hashes, the entity step
    or a census keys other hashes than the pinned ones, a later pin replaces them, or any
    of the three sends a directory read: a saga keys what its row pins."""
    pinned = _email_hashes("lee@example.com", "team@example.com")
    detail = receipts.pin_detail(
        pinned, spelling_hashes=pinned, address_hashes=pinned, naming_hashes=pinned
    )
    row: dict[str, Any] = {"id": "e1", "detail": detail}
    with saga_steps.pinning_in(row):
        assert await saga_steps.verified_contact_keys("acme", "lee") == pinned
        assert await saga_steps.census_contact_keys("acme", "user_id", "lee") == pinned
    await saga_steps.pin_person_hashes("acme", "lee", row)  # type: ignore[arg-type]
    assert receipts.pinned_person_hashes(row) == pinned
    assert row["detail"] == detail
    assert directory.calls == []


def _outermost(path: Path, refers: Callable[[ast.AST], bool]) -> set[str]:
    """The outermost functions of the module at `path` (`<module>` outside any) that hold a
    node `refers` accepts."""
    found: set[str] = set()

    def visit(node: ast.AST, inside: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and inside == "<module>":
            inside = node.name
        if refers(node):
            found.add(inside)
        for child in ast.iter_child_nodes(node):
            visit(child, inside)

    visit(ast.parse(path.read_text()), "<module>")
    return found


def _reads(reader: str, module: str = "aliases") -> Callable[[ast.AST], bool]:
    """Whether a node is `<module>.<reader>`, or imports that name from
    `server.auth.<module>`: the two forms the tree reads the directory in."""

    def refers(node: ast.AST) -> bool:
        if isinstance(node, ast.ImportFrom):
            return node.module == f"server.auth.{module}" and any(
                name.name == reader for name in node.names
            )
        if not isinstance(node, ast.Attribute) or node.attr != reader:
            return False
        owner = node.value
        return (isinstance(owner, ast.Name) and owner.id == module) or (
            isinstance(owner, ast.Attribute) and owner.attr == module
        )

    return refers


def _names_the_tied_spellings(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return any(name.name == "_tied_spellings" for name in node.names)
    if isinstance(node, ast.Attribute):
        return node.attr == "_tied_spellings"
    return isinstance(node, ast.Name) and node.id == "_tied_spellings"


def test_the_erasure_reads_the_directorys_ties_through_the_users_spellings_alone() -> None:
    """Fails when a module of the erasure package, or the hygiene command, reads every
    spelling the directory ties to a subject (`aliases.spellings`) anywhere but in
    `_tied_spellings` and in the fence other planes ask (`ledger_reads.names_a_person`,
    which refuses a write for a match and selects no row), names `_tied_spellings`
    anywhere but in `folded_spellings`, reads the emails the directory ties to a subject
    as verified (`aliases.verified_spellings`) anywhere but in `verified_person_hashes`,
    which keys of them only those `folded_spellings` keeps, or reads who holds a spelling
    (`alias_rows.holders_of`) anywhere but in `_held_alone`, the one rule of both lists.
    A new reader that selects a user's rows calls `folded_spellings`: a tied spelling, a
    verified email too, can name another account."""
    root = Path(__file__).resolve().parents[2] / "server"
    ties: dict[str, set[str]] = {}
    tied: dict[str, set[str]] = {}
    verified: dict[str, set[str]] = {}
    holders: dict[str, set[str]] = {}
    for path in sorted([*(root / "erasure").rglob("*.py"), root / "cli" / "hygiene.py"]):
        module = path.relative_to(root).as_posix()
        if found := _outermost(path, _reads("spellings")):
            ties[module] = found
        if found := _outermost(path, _names_the_tied_spellings):
            tied[module] = found
        if found := _outermost(path, _reads("verified_spellings")):
            verified[module] = found
        if found := _outermost(path, _reads("holders_of", "alias_rows")):
            holders[module] = found
    assert ties == {
        "erasure/app/ledger_reads.py": {"names_a_person"},
        "erasure/app/saga_steps.py": {"_tied_spellings"},
    }
    assert tied == {"erasure/app/saga_steps.py": {"folded_spellings"}}
    assert verified == {"erasure/app/saga_steps.py": {"verified_person_hashes"}}
    assert holders == {"erasure/app/saga_steps.py": {"_held_alone"}}
