"""`grants.resolve` answers, for each spelling a namespace admin sends, the person's live
grant on the namespace it folds onto, as `grants.list` lists that person, or none.

A spelling folds as a grant row's subject does in the `grants.list` fold, by the one map
every grant fold reads: onto the person whose login handle or verified email it is, or who
holds it as a verified alias that ties them (`aliases.alias_holders`), the person
`grants.create` writes a grant to it for, else onto itself in any case. The statements run
on clickhouse-local against the production table definitions (those tests skip without the
binary); the answer's order, the statements sent, the bounds, the gate and the refusal of a
failed read are checked without it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.auth import aliases, bot_flags
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.code.app import member_writes
from server.core import grant_cache, mode_steps, pg
from server.core.ch import sequential_reads_active
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.identity.api.models_grants import (
    RESOLVE_MAX_SUBJECTS,
    GrantsListInput,
    GrantsResolveInput,
)
from server.identity.app.grants import handle_grants_list, handle_grants_resolve, held_aliases
from server.identity.store import grants as grants_repo
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import principal

_needs_ch = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "ns"
_T0 = datetime(2026, 1, 1)
RESOLVE = OPERATIONS_BY_NAME["grants.resolve"]


def _resolve(*subjects: str) -> GrantsResolveInput:
    return GrantsResolveInput(org=ORG, namespace=NS, subjects=list(subjects))


def _answer(subject: str, role: str, status: str = "active", seconds: int = 0) -> dict[str, Any]:
    return {
        "subject": subject,
        "role": role,
        "status": status,
        "granted_at": _T0 + timedelta(seconds=seconds),
        "granted_by": "admin",
    }


# --------------------------------------------------------------------------- no binary


def test_the_op_is_a_namespace_admins_read_that_keeps_no_answer() -> None:
    assert RESOLVE.required_role is Role.ADMIN
    assert RESOLVE.required_role is OPERATIONS_BY_NAME["grants.create"].required_role
    assert RESOLVE.idempotent and not RESOLVE.audit and not RESOLVE.read_only
    assert not RESOLVE.replays
    assert not RESOLVE.skip_namespace_authz and not RESOLVE.row_scoped
    assert not RESOLVE.deployment_scoped


async def test_every_spelling_is_answered_in_order_from_three_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    covered = {**_answer("bob@example.com", "writer"), "asks": ["Bob", "bob"]}
    sequential: list[bool] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        return [covered]

    ch = (
        RecordingCH()
        .on("position(subject, '@')", [{"subject": "Bob@Example.com"}, {"subject": "x@y.z"}])
        .on("SELECT DISTINCT tie_key", [])
        .on("FROM loom.namespace_grants FINAL", answer)
        .install(monkeypatch)
    )

    out = await handle_grants_resolve(_resolve("Bob", "nobody@example.com", "bob", "Bob"))

    assert [(r.asked, r.subject, r.role, r.status) for r in out.rows] == [
        ("Bob", "bob@example.com", "writer", "active"),
        ("nobody@example.com", None, None, None),
        ("bob", "bob@example.com", "writer", "active"),
        ("Bob", "bob@example.com", "writer", "active"),
    ]
    assert out.rows[1].model_dump() == {
        "asked": "nobody@example.com",
        "subject": None,
        "role": None,
        "status": None,
        "granted_at": None,
        "granted_by": None,
    }
    # The namespace's granted addresses, the aliases among them and the emails sent, then
    # the grants once for every spelling.
    granted, directory, statement = ch.statements()
    assert (granted.params["org"], granted.params["nss"]) == (ORG, [NS])
    assert "SELECT DISTINCT tie_key" in directory.sql
    assert ["bob@example.com", "nobody@example.com", "x@y.z"] in directory.params.values()
    # Each spelling is read once, however often it is sent.
    assert statement.params["asked0"] == [("Bob",), ("nobody@example.com",), ("bob",)]
    assert (statement.params["org"], statement.params["ns"]) == (ORG, NS)
    # Read past a grant another replica just wrote: the caller's next write follows it.
    assert sequential == [True]


@pytest.mark.parametrize(
    "failing",
    ["position(subject, '@')", "SELECT DISTINCT tie_key", "FROM loom.namespace_grants FINAL"],
)
async def test_a_failed_read_refuses_the_call_and_answers_no_one_as_ungranted(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    def fails(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Memory limit (total) exceeded", 241)

    ch = (
        RecordingCH()
        .on(failing, fails)
        .on("position(subject, '@')", [])
        .on("SELECT DISTINCT tie_key", [])
        .install(monkeypatch)
    )

    with pytest.raises(BackendUnavailableError) as refused:
        await handle_grants_resolve(_resolve("alice@example.com"))

    assert refused.value.status_code == 503
    detail = refused.value.to_detail()
    assert (detail["code"], detail["reason"], detail["retryable"]) == (
        "BACKEND_UNAVAILABLE",
        "grant_directory_unread",
        True,
    )
    assert ch.statements()[-1].sql.count(failing)


async def test_a_store_refusal_of_its_own_is_answered_as_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow(*_: Any, **__: Any) -> dict[str, Any]:
        raise BackendTimeoutError("the read ran past its deadline")

    RecordingCH().on("position(subject, '@')", []).on("SELECT DISTINCT tie_key", []).install(
        monkeypatch
    )
    monkeypatch.setattr(grants_repo, "covering", slow)
    with pytest.raises(BackendTimeoutError):
        await handle_grants_resolve(_resolve("alice@example.com"))


async def test_a_spelling_postgres_cannot_store_leaves_the_others_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a statement whose arguments hold such text is not sent
    and answers no rows, which would answer everyone as ungranted: the spelling is left
    out of every statement instead, and names no row."""
    sent: list[tuple[Any, ...]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(args)
        if pg.unstorable(args):
            return []
        if "k.tie_key" in sql:  # the directory read of the emails sent
            row = ("alice@example.com", "alice", "alice@example.com", False)
            return [
                dict(zip(("tie_key", "owner_email", "contact_email", "alias"), row, strict=True))
            ]
        if "SELECT DISTINCT subject" in sql:
            return [{"subject": "alice"}]
        if "FROM loom.namespaces" in sql:
            return [{"owner_email": "alice", "contact_email": "alice@example.com"}]
        return [{**_answer("alice", "admin"), "person": "alice"}]

    async def ready(step: str) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(mode_steps, "ready", ready)

    out = await handle_grants_resolve(
        _resolve("bad\x00name", "bad\x00@example.com", "alice@example.com")
    )

    assert [(r.asked, r.subject, r.role) for r in out.rows] == [
        ("bad\x00name", None, None),
        ("bad\x00@example.com", None, None),
        ("alice@example.com", "alice", "admin"),
    ]
    assert not any(pg.unstorable(args) for args in sent)
    # The fold is asked for the one person the spellings name.
    assert sent[-1][-1] == ["alice"]


def test_one_to_five_hundred_spellings_of_at_most_320_characters() -> None:
    assert (
        len(_resolve(*(f"p{i}@example.com" for i in range(RESOLVE_MAX_SUBJECTS))).subjects) == 500
    )
    for bad in ([], [f"p{i}@example.com" for i in range(501)], [""], ["x" * 321]):
        with pytest.raises(ValidationError):
            GrantsResolveInput(org=ORG, namespace=NS, subjects=bad)


def test_a_refused_body_repeats_no_address() -> None:
    with pytest.raises(ValidationError) as refused:
        GrantsResolveInput(org=ORG, namespace=NS, subjects=["alice@example.com", "x" * 321])
    assert "alice@example.com" not in str(refused.value)
    assert "xxxx" not in str(refused.value)


@pytest.fixture
def no_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    """No caller holds a grant row: each is gated on its token's own roles."""

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)


async def _refusal(role: Role, op: str) -> str | None:
    """The gate's refusal of a caller holding `role` on the namespace, None when admitted."""
    auth = principal(role, org=ORG, namespaces=(NS,), subject=f"{role.name.lower()}-person")
    try:
        await member_writes.authorize_op(auth, OPERATIONS_BY_NAME[op], org=ORG, namespace=NS)
    except PermissionError as e:
        return f"{type(e).__name__}: {e}"
    return None


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER])
async def test_a_caller_below_admin_is_refused_as_the_other_grant_writes_refuse_it(
    no_grants: None, role: Role
) -> None:
    refusal = await _refusal(role, "grants.resolve")
    assert refusal is not None
    assert refusal == await _refusal(role, "grants.create") == await _refusal(role, "grants.revoke")


async def test_an_admin_of_the_namespace_is_admitted(no_grants: None) -> None:
    assert await _refusal(Role.ADMIN, "grants.resolve") is None


async def test_an_admin_of_another_namespace_is_refused_as_for_grants_create(
    no_grants: None,
) -> None:
    auth = principal(Role.ADMIN, org=ORG, namespaces=("elsewhere",), subject="admin-elsewhere")
    refusals = []
    for op in ("grants.resolve", "grants.create"):
        with pytest.raises(PermissionError) as refused:
            await member_writes.authorize_op(auth, OPERATIONS_BY_NAME[op], org=ORG, namespace=NS)
        refusals.append(str(refused.value))
    assert refusals[0] == refusals[1]


async def test_a_grants_only_service_account_holding_admin_is_admitted(no_grants: None) -> None:
    """Fails when a bot registered grants-only, holding admin on the namespace and nothing
    else, is refused the op: a reconciler's token reads who is covered before it grants."""
    auth = AuthInfo(
        subject="sa:grants-bot",
        org=ORG,
        namespaces=(NS,),
        roles=(),
        ns_roles=((NS, "admin"),),
        is_service_account=True,
        bot_flags=BotFlags(grants_only=True),
    )
    op = OPERATIONS_BY_NAME["grants.resolve"]
    assert bot_flags.refusal(auth, op, ORG, NS) is None
    await member_writes.authorize_op(auth, op, org=ORG, namespace=NS)


# --------------------------------------------------------------------- clickhouse-local


@dataclass
class _Grant:
    subject: str
    role: str
    seconds: int
    status: str = "active"
    revoked: bool = False
    namespace: str = NS
    granted_by: str = "admin"


@dataclass
class _Account:
    handle: str
    email: str
    # A password account's email is verified only when linked; an SSO account's always is.
    password: bool = False
    linked: bool = False
    active: bool = True


@dataclass
class _Alias:
    person: str
    address: str
    state: str = "verified"


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class _LocalCH:
    """The grants, the account directory and the persons' aliases on clickhouse-local;
    records each statement."""

    def __init__(
        self, grants: list[_Grant], accounts: list[_Account], aliases: list[_Alias]
    ) -> None:
        self.grants = grants
        self.accounts = accounts
        self.aliases = aliases
        self.statements: list[str] = []

    def setup(self) -> list[str]:
        grants = []
        for g in self.grants:
            at = f"'{_T0 + timedelta(seconds=g.seconds):%Y-%m-%d %H:%M:%S}'"
            grants.append(
                f"('{ORG}', {_quote(g.namespace)}, {_quote(g.subject)}, {_quote(g.role)}, {at}, "
                f"{_quote(g.granted_by)}, {at if g.revoked else 'NULL'}, 1, {_quote(g.status)})"
            )
        accounts = [
            f"('{ORG}', 'home-{a.handle}', {_quote(a.handle)}, {_quote(a.email)}, "
            f"{str(a.active).lower()}, {_quote('hash' if a.password else '')})"
            for a in self.accounts
        ]
        links = [
            f"({_quote(a.email)}, '{ORG}', 'home-{a.handle}', 1, 'admin', now64(3), 1)"
            for a in self.accounts
            if a.linked
        ]
        aliases = [
            f"('{ORG}', {_quote(a.person)}, {_quote(a.address)}, 'admin', {_quote(a.state)}, 1)"
            for a in self.aliases
        ]
        out = [
            ddl("namespace_grants"),
            ddl("namespaces"),
            ddl("sso_links"),
            ddl("person_aliases"),
            "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at, "
            f"granted_by, revoked_at, version, status) VALUES {', '.join(grants)}",
            "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, active, "
            f"password_hash) VALUES {', '.join(accounts)}",
        ]
        if links:
            out.append(
                "INSERT INTO loom.sso_links (email, org, namespace, linked, linked_by, "
                f"linked_at, version) VALUES {', '.join(links)}"
            )
        if aliases:
            out.append(
                "INSERT INTO loom.person_aliases (org, person, address, origin, state, "
                f"version) VALUES {', '.join(aliases)}"
            )
        return out

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.statements.append(sql)
        rows = run(self.setup(), sql, params)
        for r in rows:  # typed as the driver returns them
            if "granted_at" in r:
                r["granted_at"] = datetime.fromisoformat(r["granted_at"])
            if r.get("pending_since"):
                r["pending_since"] = datetime.fromisoformat(r["pending_since"])
        return rows


def _world() -> _LocalCH:
    return _LocalCH(
        [
            # A row under a handle, and one under a verified email.
            _Grant("alice", "admin", 1),
            # Granted by a service account, which grants.list names by its `sa:` subject.
            _Grant("bob@example.com", "writer", 2, granted_by="sa:grants-bot"),
            # Rows under an unverified account's email and handle.
            _Grant("una@example.com", "viewer", 3),
            _Grant("ursa", "viewer", 4),
            # A password account whose email is linked: verified.
            _Grant("lin", "viewer", 5),
            # A deactivated account's email.
            _Grant("gone@example.com", "viewer", 6),
            # Revoked.
            _Grant("rev@example.com", "writer", 7, revoked=True),
            # A request not yet approved, and nothing active.
            _Grant("pat@example.com", "writer", 8, status="pending"),
            # One person's two rows: the newest names them, the highest role is theirs.
            _Grant("carol", "admin", 9),
            _Grant("carol@example.com", "viewer", 10),
            # Only another namespace's grant.
            _Grant("dave", "admin", 11, namespace="elsewhere"),
            _Grant("sa:bot", "viewer", 12),
            # A row under the handle of a person who proved an alias.
            _Grant("lee", "viewer", 13),
            # A row stored under an address before its person proved it as an alias.
            _Grant("kim@old.example.com", "viewer", 14),
        ],
        [
            _Account("alice", "alice@example.com"),
            _Account("bob", "bob@example.com"),
            _Account("una", "una@example.com", password=True),
            _Account("ursa", "ursa@example.com", password=True),
            _Account("lin", "lin@example.com", password=True, linked=True),
            _Account("gone", "gone@example.com", active=False),
            _Account("rev", "rev@example.com"),
            _Account("pat", "pat@example.com"),
            _Account("carol", "carol@example.com"),
            _Account("dave", "dave@example.com"),
            _Account("lee", "lee@example.com"),
            _Account("kim", "kim@example.com"),
            _Account("ivy", "ivy@example.com"),
        ],
        [
            _Alias("lee", "lee@old.example.com"),
            _Alias("lee", "lee@pending.example.com", state="pending"),
            # An address another account holds ties nothing to lee.
            _Alias("lee", "bob@example.com"),
            _Alias("kim", "kim@old.example.com"),
            _Alias("ivy", "ivy@old.example.com"),
        ],
    )


# Each spelling asked, and the (subject, role, status) it is answered, or None.
_FOLDS: dict[str, tuple[str, str, str] | None] = {
    "alice@example.com": ("alice", "admin", "active"),  # a handle's row, asked by email
    "Alice@Example.COM": ("alice", "admin", "active"),
    "alice": ("alice", "admin", "active"),
    "bob": ("bob@example.com", "writer", "active"),  # an email's row, asked by handle
    "BOB@example.com": ("bob@example.com", "writer", "active"),
    "una": None,  # an unverified email ties nothing
    "una@example.com": ("una@example.com", "viewer", "active"),
    "ursa@example.com": None,
    "ursa": ("ursa", "viewer", "active"),
    "lin@example.com": ("lin", "viewer", "active"),
    "gone": None,  # a deactivated account ties nothing
    "gone@example.com": ("gone@example.com", "viewer", "active"),
    "rev@example.com": None,
    "rev": None,
    "pat": ("pat@example.com", "writer", "pending"),
    "carol": ("carol@example.com", "admin", "active"),
    "carol@example.com": ("carol@example.com", "admin", "active"),
    "dave": None,
    "dave@example.com": None,
    "sa:bot": ("sa:bot", "viewer", "active"),
    "nobody@example.com": None,
    # A verified alias folds onto its person, as grants.create writes a grant to it for them.
    "lee@old.example.com": ("lee", "viewer", "active"),
    "LEE@Old.Example.com": ("lee", "viewer", "active"),
    "lee@example.com": ("lee", "viewer", "active"),
    "lee@pending.example.com": None,  # an alias not yet proved ties nothing
    # A row stored under an address its person proved later is the person's.
    "kim@old.example.com": ("kim@old.example.com", "viewer", "active"),
    "kim": ("kim@old.example.com", "viewer", "active"),
    "kim@example.com": ("kim@old.example.com", "viewer", "active"),
    "ivy@old.example.com": None,  # no grant yet
}


@_needs_ch
async def test_each_spelling_folds_onto_the_persons_live_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    out = await handle_grants_resolve(_resolve(*_FOLDS))

    answered = {
        r.asked: None if r.subject is None else (r.subject, r.role, r.status) for r in out.rows
    }
    assert answered == _FOLDS
    # The namespace's granted addresses, the aliases among them and the emails sent, the
    # admission of those found, the grants folded.
    granted, tie, admission, grants = ch.statements
    assert "position(subject, '@')" in granted
    assert "SELECT DISTINCT tie_key" in tie and "loom.person_aliases" in tie
    assert "SELECT DISTINCT owner_email, contact_email" in admission
    assert "FROM loom.namespace_grants FINAL" in grants


@_needs_ch
async def test_a_grant_made_to_an_alias_address_is_found_by_that_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """grants.create writes a grant to a verified alias's address under the person's login
    handle (`aliases.canonical_subject`): the address, in any case, and the person's other
    spellings are answered with that row."""
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    stored = await aliases.canonical_subject(ORG, "ivy@old.example.com")
    assert stored == "ivy"
    ch.grants.append(_Grant(stored, "writer", 20))
    asked = ["ivy@old.example.com", "IVY@old.example.com", "ivy@example.com", "ivy"]

    out = await handle_grants_resolve(_resolve(*asked))

    assert [(r.asked, r.subject, r.role) for r in out.rows] == [(a, "ivy", "writer") for a in asked]


@_needs_ch
@pytest.mark.parametrize(("state", "people"), [("pending", 2), ("verified", 1)])
async def test_a_row_under_an_address_proved_later_lists_as_its_person(
    monkeypatch: pytest.MonkeyPatch, state: str, people: int
) -> None:
    """A row stored under an address before its person proved it as an alias lists, counts
    and resolves as that person once the alias ties them, as grants.revoke of the person
    reaches it; while the alias is unproved the address is a person of its own."""
    ch = _LocalCH(
        [_Grant("kim@old.example.com", "viewer", 1), _Grant("kim", "writer", 2)],
        [_Account("kim", "kim@example.com")],
        [_Alias("kim", "kim@old.example.com", state=state)],
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    listed = (await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))).rows
    counted = await grants_repo.member_count(ORG, [NS], held=await held_aliases(ORG, [NS]))
    (answer,) = (await handle_grants_resolve(_resolve("kim@old.example.com"))).rows

    if state == "verified":
        assert [(r.subject, r.role, r.also) for r in listed] == [
            ("kim", "writer", ["kim@old.example.com"])
        ]
        assert (answer.subject, answer.role) == ("kim", "writer")
    else:
        assert sorted((r.subject, r.role) for r in listed) == [
            ("kim", "writer"),
            ("kim@old.example.com", "viewer"),
        ]
        assert (answer.subject, answer.role) == ("kim@old.example.com", "viewer")
    assert counted == (people, 0)


@_needs_ch
async def test_a_covered_spelling_is_answered_the_row_grants_list_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    listed = {
        r.subject: r
        for r in (await handle_grants_list(GrantsListInput(org=ORG, namespace=NS))).rows
    }
    out = await handle_grants_resolve(_resolve(*_FOLDS))

    for r in out.rows:
        if r.subject is None:
            continue
        row = listed[r.subject]
        assert (r.role, r.status, r.granted_at, r.granted_by) == (
            row.role,
            row.status,
            row.granted_at,
            row.granted_by,
        ), r.asked
    # Every listed person is covered by one of its spellings.
    assert {r.subject for r in out.rows if r.subject} == set(listed)
    by_bot = {r.asked: r.granted_by for r in out.rows if r.subject == "bob@example.com"}
    assert by_bot == {"bob": "sa:grants-bot", "BOB@example.com": "sa:grants-bot"}
    assert listed["bob@example.com"].granted_by == "sa:grants-bot"


@_needs_ch
async def test_order_and_repeats_hold_over_the_real_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = ["bob", "nobody@example.com", "bob", "alice@example.com", "Bob"]

    out = await handle_grants_resolve(_resolve(*asked))

    assert [(r.asked, r.subject) for r in out.rows] == [
        ("bob", "bob@example.com"),
        ("nobody@example.com", None),
        ("bob", "bob@example.com"),
        ("alice@example.com", "alice"),
        ("Bob", "bob@example.com"),
    ]


@_needs_ch
async def test_five_hundred_spellings_are_four_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _world()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    asked = [f"p{i:03d}-{'x' * 300}@example.com" for i in range(RESOLVE_MAX_SUBJECTS - 1)]

    out = await handle_grants_resolve(_resolve(*asked, "alice@example.com"))

    # The granted addresses, the aliases, their admission and the grants, once each.
    assert len(out.rows) == 500 and len(ch.statements) == 4
    assert [r.subject for r in out.rows].count(None) == 499
    assert out.rows[-1].subject == "alice"
