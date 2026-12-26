"""A user erasure deletes the user's email aliases (`loom.person_aliases`) in both stores:
every row whose person is one of the user's spellings, or whose address is one the claim
check counts as the user's (their login handle or a verified email), in any state, under the
org's alias lease, its address kept in the address history first, and drops the cached alias
reads after, moving the org's grants watermark as every alias write does: the grant maps
hold a person's verified aliases. Another person's alias at an email the user typed and no
provider vouched for stays, and the other rows the user entered as an org admin stay without
the user's name."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.auth import alias_rows, pg_alias_rows
from server.core import grant_cache, mode_steps, pg
from server.erasure.app import saga_steps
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
    # lee typed lee@typed.example.com, which no provider vouched for: not an address of theirs.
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
    the email émile typed and no provider vouched for; émile entered ray's alias as an org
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
    # the email the user only typed, nor another row the read brought back.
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

# lee's account: the login handle, the provider-verified email, and a second row whose email
# lee typed and no provider vouched for; kim's account holds a verified email of its own.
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
async def test_an_email_no_provider_vouched_for_is_no_address_of_the_user_in_clickhouse(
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
async def test_an_email_no_provider_vouched_for_is_no_address_of_the_user_in_postgres(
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
