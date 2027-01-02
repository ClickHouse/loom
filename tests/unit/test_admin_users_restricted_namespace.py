"""admin.users and a restricted namespace, on clickhouse-local against the real tables.

The listing leaves out every membership of a restricted namespace the caller may not
read: its grants, its pending requests and its owner row, in the page and in `total`. A
call that names one is answered as a call that names a namespace with no members. A
caller who may read it lists its members, and each call that names it leaves one
`namespace.restricted_access` audit row: a call repeated with one idempotency key runs
the handler again. With the restricted set unread the answer lists no user and
`degraded` says so."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.auth.bearer as bearer_mod
from server.auth import authz, context, fail_closed
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.core import org_admins, pg, request_work
from server.identity.api.models_admin_users import (
    AdminUsersInput,
    AdminUsersOutput,
    UserSummary,
)
from server.identity.api.ops_admin_users import admin_users as admin_users_op
from server.identity.app import admin_users
from server.identity.app import namespace_classification as nc
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, LocalCH, ddl
from tests.unit.grant_maps import install_grant_map
from tests.unit.nesting_transports import Transports, wire

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# ann, boss, dan and vic each own a standard namespace of their name. `vault` is
# restricted and owned by cy; dan (asking for admin), ann and a service account hold
# grants on it, and dee asked to join it. cy, dee and the service account hold no other
# membership.
_ROWS = (
    ddl("namespaces"),
    ddl("namespace_grants"),
    ddl("sso_links"),
    ddl("person_aliases"),
    ddl("audit_log"),
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, classification,"
    " active, created_at, updated_at) VALUES"
    " ('o', 'ann', 'ann', 'ann@example.com', 'standard', 1, now(), now()),"
    " ('o', 'boss', 'boss', 'boss@example.com', 'standard', 1, now(), now()),"
    " ('o', 'dan', 'dan', 'dan@example.com', 'standard', 1, now(), now()),"
    " ('o', 'vic', 'vic', 'vic@example.com', 'standard', 1, now(), now()),"
    " ('o', 'vault', 'cy', 'cy@example.com', 'restricted', 1, now(), now())",
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by,"
    " pending_role, version) VALUES"
    " ('o', 'vault', 'dan', 'writer', 'active', 'cy', 'admin', 1),"
    " ('o', 'vault', 'ann', 'viewer', 'active', 'cy', NULL, 1),"
    " ('o', 'vault', 'sa:vault-bot', 'writer', 'active', 'cy', NULL, 1),"
    " ('o', 'vault', 'dee', 'viewer', 'pending', 'dee', NULL, 1),"
    " ('o', 'ann', 'dan', 'viewer', 'active', 'ann', NULL, 1)",
)
# The direct grants the restricted gate asks for, by (org, namespace, subject).
_GRANTS = {("o", "vault", "ann"): Role.VIEWER}

# (namespace, role, is_owner, pending_role) of each membership, by subject.
_OUTSIDE_VAULT = {
    "ann": [("ann", "admin", True, None)],
    "boss": [("boss", "admin", True, None)],
    "dan": [("ann", "viewer", False, None), ("dan", "admin", True, None)],
    "vic": [("vic", "admin", True, None)],
}
_IN_VAULT = {
    "ann": [("vault", "viewer", False, None)],
    "cy": [("vault", "admin", True, None)],
    "dan": [("vault", "writer", False, "admin")],
    "dee": [("vault", "viewer", False, None)],
    "sa:vault-bot": [("vault", "writer", False, None)],
}
_EVERY_MEMBERSHIP = {
    subject: sorted(_OUTSIDE_VAULT.get(subject, []) + _IN_VAULT.get(subject, []))
    for subject in sorted({*_OUTSIDE_VAULT, *_IN_VAULT})
}


# One access row: (namespace, op, transport, actor, statements the handler had sent).
_Noted = tuple[str, str, str, str, int]


class _Recording(LocalCH):
    """LocalCH that keeps the text and the parameters of each statement it is sent."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)


@pytest.fixture(autouse=True)
def _no_org_admins(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org holds no org admin row; the rows here hold no `loom.org_admins`."""
    monkeypatch.setattr(org_admins, "admins", AsyncMock(return_value=set()))


@pytest.fixture
def handler_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Recording]:
    """The handler's client over the rows. The classification is read from the same rows
    through a client of its own, so `sent` holds the handler's statements only."""
    client, directory_client = _Recording(*_ROWS), LocalCH(*_ROWS)
    monkeypatch.setattr(admin_users, "get_client", lambda: client)
    monkeypatch.setattr("server.core.ch.get_client", lambda: directory_client)

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        return _GRANTS.get((org, namespace, subject))

    monkeypatch.setattr(authz, "grant_role_for", _grant)
    install_grant_map(monkeypatch, _GRANTS)
    monkeypatch.setattr(settings, "restricted_serve", True)
    nc.reset()
    yield client
    nc.reset()


@pytest.fixture
def noted(monkeypatch: pytest.MonkeyPatch, handler_client: _Recording) -> list[_Noted]:
    """Each restricted-access audit row emitted, with how many statements the handler
    had sent by then."""
    rows: list[_Noted] = []

    async def _emit(event_type: str, **kw: Any) -> str:
        assert event_type == "namespace.restricted_access"
        subject = kw["subject"]
        rows.append(
            (
                kw["namespace"],
                subject["op"],
                subject["transport"],
                kw["actor"],
                len(handler_client.sent),
            )
        )
        return "hash"

    monkeypatch.setattr("server.observability.audit.emit", _emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    return rows


def _caller(
    subject: str, *namespaces: str, roles: tuple[Role, ...] = (Role.ORG_ADMIN,)
) -> AuthInfo:
    return AuthInfo(
        subject=subject, org="o", namespaces=namespaces, roles=roles, is_service_account=False
    )


# A platform admin the op's gate admits: it holds org_admin in the org too, as the gate
# refuses a token that holds platform_admin alone.
_PLATFORM_ADMIN = (Role.PLATFORM_ADMIN, Role.ORG_ADMIN)


async def _users(caller: AuthInfo | None, **kw: Any) -> AdminUsersOutput:
    """admin.users as `caller`, service accounts included unless the call says."""
    context.set_current_auth(caller)
    try:
        return await admin_users.handle_admin_users(
            AdminUsersInput(org="o", **{"include_service_accounts": True, **kw})
        )
    finally:
        context.set_current_auth(None)


def _memberships(out: AdminUsersOutput) -> dict[str, list[tuple[str, str, bool, str | None]]]:
    return {
        u.subject: [(g.namespace, g.role, g.is_owner, g.pending_role) for g in u.grants]
        for u in out.users
    }


def _apart_from(
    sent: list[tuple[str, dict[str, Any]]], name: str
) -> list[tuple[str, dict[str, Any]]]:
    """The statements sent, each with its parameters but `name`."""
    return [(sql, {k: v for k, v in params.items() if k != name}) for sql, params in sent]


_NO_MEMBERS = AdminUsersOutput(users=[], total=0, platform_admins_configured=[]).model_dump()
# Subjects whose every membership is in `vault`: its owner, the one who asked to join it
# and the service account.
_ONLY_IN_VAULT = {"cy", "dee", "sa:vault-bot"}


@needs_clickhouse
@pytest.mark.parametrize(
    "roles", [(Role.ORG_ADMIN,), _PLATFORM_ADMIN], ids=["org-admin", "platform-admin"]
)
@pytest.mark.parametrize(
    "include_service_accounts", [True, False], ids=["every-subject", "people-only"]
)
async def test_a_restricted_namespace_the_caller_may_not_read_is_left_out(
    handler_client: _Recording, roles: tuple[Role, ...], include_service_accounts: bool
) -> None:
    """A `*` claim does not name `vault`, so the restricted gate refuses it at viewer: no
    grant, pending request or owner row of `vault` is listed, and its owner, the subject
    who asked to join it and its service account, who hold no other membership, are on no
    page and not in `total`. The four subjects listed each hold a contact email, so the
    listing of people only is the same. The restricted set was read: nothing is noted."""
    degradations.begin()
    boss = _caller("boss", "*", roles=roles)
    out = await _users(boss, include_service_accounts=include_service_accounts)
    assert _memberships(out) == _OUTSIDE_VAULT
    assert (out.total, out.total_pending_elevations) == (4, 0)

    pages, cursor = [], None
    while True:
        page = await _users(
            boss, include_service_accounts=include_service_accounts, limit=2, cursor=cursor
        )
        pages.append([u.subject for u in page.users])
        assert page.total == 4
        cursor = page.next_cursor
        if cursor is None:
            break
    assert pages == [["ann", "boss"], ["dan", "vic"]]
    assert _ONLY_IN_VAULT.isdisjoint(subject for listed in pages for subject in listed)
    assert degradations.current() == []


# 1,100 more restricted namespaces of 64 characters each, nobody's token naming one: with
# `vault`, more names than one parameter carries. Each has an owner and a member who hold
# no other membership.
_MANY_RESTRICTED = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, classification, active,"
    " created_at, updated_at)"
    " SELECT 'o', concat('r', leftPad(toString(number), 63, '0')),"
    " concat('owner-', toString(number)), 'restricted', 1, now(), now() FROM numbers(1100)",
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by,"
    " pending_role, version)"
    " SELECT 'o', concat('r', leftPad(toString(number), 63, '0')),"
    " concat('member-', toString(number)), 'viewer', 'active', 'cy', NULL, 1 FROM numbers(1100)",
)


@needs_clickhouse
async def test_more_restricted_namespaces_than_one_parameter_carries_are_all_left_out(
    handler_client: _Recording, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """1,101 restricted namespaces the gate refuses a `*` claim, their names longer
    together than one parameter may be, on a client that refuses a longer parameter:
    the listing holds the four subjects of the standard namespaces and `total` counts
    them. No owner or member of a restricted namespace is listed, the first name's and
    the last's included. Fails when a statement binds the list whole, and when one binds
    part of it."""
    client = FieldBoundCH(tmp_path, *_ROWS, *_MANY_RESTRICTED)
    directory_client = LocalCH(*_ROWS, *_MANY_RESTRICTED)
    monkeypatch.setattr(admin_users, "get_client", lambda: client)
    monkeypatch.setattr("server.core.ch.get_client", lambda: directory_client)

    out = await _users(_caller("boss", "*"))
    assert _memberships(out) == _OUTSIDE_VAULT
    assert (out.total, out.total_pending_elevations) == (4, 0)
    # the subjects, their count, their memberships, their last activity (its label lists
    # and its last events), their contacts, their aliases
    assert client.statements == 7


@needs_clickhouse
async def test_naming_it_answers_as_a_namespace_with_no_members(
    handler_client: _Recording,
) -> None:
    """The answer for `vault` equals the answer for a name the org does not hold, field
    by field, and the handler sends the same statements for both: their parameters
    differ by the name alone. A caller with nothing hidden sends them too, with the
    hidden namespaces as the one parameter that differs."""
    boss, ann = _caller("boss", "*"), _caller("ann", "ann", "vault")
    answers, sent = [], []
    for caller, name in ((boss, "vault"), (boss, "nosuch"), (ann, "nosuch")):
        handler_client.sent.clear()
        answers.append((await _users(caller, namespace=name)).model_dump())
        sent.append(list(handler_client.sent))
    assert answers == [_NO_MEMBERS] * 3
    hidden, missing, nothing_hidden = sent
    assert len(hidden) == 2  # the subject read and the count; no page, so nothing else
    assert _apart_from(hidden, "ns") == _apart_from(missing, "ns")
    assert _apart_from(missing, "ns_unlisted") == _apart_from(nothing_hidden, "ns_unlisted")
    assert [params["ns"] for _, params in hidden + missing] == ["vault"] * 2 + ["nosuch"] * 2
    assert [params["ns_unlisted"] for _, params in missing] == [["vault"]] * 2
    assert [params["ns_unlisted"] for _, params in nothing_hidden] == [[]] * 2


@needs_clickhouse
async def test_a_caller_who_may_read_it_lists_its_members_and_leaves_the_access_row(
    handler_client: _Recording, noted: list[_Noted]
) -> None:
    """ann's token names `vault` and she holds a direct grant on it: naming it lists its
    members and writes one access row, under her actor and before the first statement; a
    call that names no namespace, or a standard one, lists what she may read and writes
    none."""
    ann = _caller("ann", "ann", "vault")
    named = await _users(ann, namespace="vault")
    assert _memberships(named) == _IN_VAULT
    assert (named.total, named.total_pending_elevations) == (5, 1)
    access_row = ("vault", "admin.users", "op", "human:ann", 0)
    assert noted == [access_row]

    whole = await _users(ann)
    assert _memberships(whole) == _EVERY_MEMBERSHIP
    assert (whole.total, whole.total_pending_elevations) == (7, 1)
    home = await _users(ann, namespace="ann")
    assert _memberships(home) == {
        "ann": [("ann", "admin", True, None)],
        "dan": [("ann", "viewer", False, None)],
    }
    assert noted == [access_row]


@needs_clickhouse
async def test_a_caller_who_may_not_read_it_leaves_no_access_row_when_it_names_it(
    handler_client: _Recording, noted: list[_Noted]
) -> None:
    await _users(_caller("boss", "*"), namespace="vault")
    assert noted == []


def _sent(served: Transports, key: str, **arguments: Any) -> dict[str, Any]:
    """The answer to `POST /v1/admin.users` with an idempotency key, as the caller
    `served.auth` holds, service accounts included. MCP does not serve the op."""
    arguments = {"org": "o", "include_service_accounts": True, **arguments}
    answer = served.post(admin_users_op, arguments, key)
    assert answer.status_code == 200, answer.text
    return answer.json()  # type: ignore[no-any-return]


def _listed(answer: dict[str, Any]) -> dict[str, list[tuple[str, str, bool, str | None]]]:
    """`_memberships` of an answer as the router serves it."""
    return {
        u["subject"]: [
            (g["namespace"], g["role"], g["is_owner"], g.get("pending_role")) for g in u["grants"]
        ]
        for u in answer["users"]
    }


@needs_clickhouse
def test_a_call_repeated_with_one_idempotency_key_runs_the_handler_again(
    handler_client: _Recording,
    noted: list[_Noted],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behind the real router, two tokens of ann send one body under one key. The token
    that names `vault` lists every membership; the `*` token, which the restricted gate
    refuses there, is answered by a run of its own, without the memberships of `vault`.
    The naming token then names `vault` twice under one key and leaves two access rows.
    No answer is kept for a later call."""
    served = wire(monkeypatch, [admin_users_op])
    monkeypatch.setattr(
        bearer_mod, "authenticate_token", AsyncMock(side_effect=lambda _token: served.auth)
    )
    names_vault, star = _caller("ann", "ann", "vault"), _caller("ann", "*")

    for caller, memberships in ((names_vault, _EVERY_MEMBERSHIP), (star, _OUTSIDE_VAULT)):
        served.auth = caller
        handler_client.sent.clear()
        assert _listed(_sent(served, "one-key")) == memberships
        assert len(handler_client.sent) == 7  # the handler's statements, sent for this call
    assert noted == []

    served.auth = names_vault
    for _ in range(2):
        handler_client.sent.clear()
        assert _listed(_sent(served, "another-key", namespace="vault")) == _IN_VAULT
    assert noted == [("vault", "admin.users", "op", "human:ann", 0)] * 2
    assert served.stored == {}


def test_an_unread_classification_lists_no_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the restricted set unreadable the answer holds no user and no statement is
    sent; the request is the server's, and `degraded` says the set was not read. The
    platform-admin list comes from the settings and is answered as for any call."""

    class _Down:
        def restricted_code_namespaces(self, org: str) -> set[str]:
            raise ClassificationUnavailable(org)

    class _NoStatement:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            raise AssertionError(f"a statement was sent: {sql}")

    monkeypatch.setattr(context, "directory", lambda: _Down())
    monkeypatch.setattr(admin_users, "get_client", lambda: _NoStatement())
    monkeypatch.setattr(
        type(settings), "platform_admins_set", property(lambda _s: {"root@example.com"})
    )

    async def _answer() -> tuple[AdminUsersOutput, bool, list[str]]:
        request_work.begin()
        degradations.begin()
        out = await _users(_caller("boss", "*", roles=_PLATFORM_ADMIN))
        return out, fail_closed.answered_unverified(), degradations.current()

    out, the_servers, degraded = asyncio.run(_answer())
    assert out.model_dump() == {**_NO_MEMBERS, "platform_admins_configured": ["root@example.com"]}
    assert the_servers is True
    assert degraded == ["identity: restricted_unread"]


# ann's newest audit row, and dan's one row, are in `vault`.
_ACTIVITY = (
    "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id)"
    " VALUES ('2026-09-01 00:00:00', 'memory.set', 'o', 'ann', 'ann', '{}', 'r1'),"
    " ('2026-09-05 00:00:00', 'memory.set', 'o', 'vault', 'ann', '{}', 'r2'),"
    " ('2026-09-04 00:00:00', 'memory.set', 'o', 'vault', 'human:dan', '{}', 'r3')"
)


def _days(found: dict[str, Any] | None) -> dict[str, str] | None:
    """Each subject's last activity as its day, of those the rows name."""
    if found is None:
        return None
    return {s: str(at)[:10] for s, at in found.items() if s in ("ann", "dan") and at}


@needs_clickhouse
async def test_a_restricted_namespaces_audit_rows_move_no_last_activity_it_hides(
    handler_client: _Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row of `vault`, which the gate refuses the `*` caller, moves an
    account's last activity, in the listing or in the evidence pack's read of every actor.
    ann's token that names `vault`, which the gate admits, reads it."""
    client = LocalCH(*_ROWS, _ACTIVITY)
    monkeypatch.setattr(admin_users, "get_client", lambda: client)
    boss, ann = _caller("boss", "*"), _caller("ann", "ann", "vault")
    for caller, days in (
        (boss, {"ann": "2026-09-01"}),
        (ann, {"ann": "2026-09-05", "dan": "2026-09-04"}),
    ):
        listed = await _users(caller)
        assert _days({u.subject: u.last_active for u in listed.users}) == days
        context.set_current_auth(caller)
        try:
            assert _days(await admin_users.last_active_by_subject("o")) == days
        finally:
            context.set_current_auth(None)


async def test_the_packs_last_activity_refuses_or_is_withheld_where_the_hidden_namespaces_are_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the evidence pack's read of every actor answers a last activity while the
    namespaces a listing leaves out cannot be told. With the restricted set unread it
    answers 503, as the pack's scope read does; with the label state unread it is withheld,
    as the listing withholds it. No statement is sent."""
    from server.auth import namespace_labels
    from server.auth.namespace_labels import LabelStateUnavailable
    from server.core.errors import BackendUnavailableError

    class _Down:
        def restricted_code_namespaces(self, org: str) -> set[str]:
            raise ClassificationUnavailable(org)

    class _NoStatement:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            raise AssertionError(f"a statement was sent: {sql}")

    async def _unread(auth: Any, org: str) -> list[str]:
        raise LabelStateUnavailable()

    monkeypatch.setattr(admin_users, "get_client", lambda: _NoStatement())
    context.set_current_auth(_caller("boss", "*"))
    try:
        with monkeypatch.context() as down:
            down.setattr(context, "directory", lambda: _Down())
            request_work.begin()
            with pytest.raises(BackendUnavailableError) as refused:
                await admin_users.last_active_by_subject("o")
            assert refused.value.status_code == 503
        monkeypatch.setattr(
            context, "restricted_namespaces_hidden_from", AsyncMock(return_value=[])
        )
        monkeypatch.setattr(namespace_labels, "hidden_names", _unread)
        assert await admin_users.last_active_by_subject("o") is None
    finally:
        context.set_current_auth(None)


@needs_clickhouse
async def test_with_no_caller_nothing_is_left_out_and_no_access_row_is_written(
    handler_client: _Recording, noted: list[_Noted]
) -> None:
    """With auth off the listing holds `vault` under its five subjects, a call that names
    it lists them, and neither writes an access row."""
    whole = await _users(None)
    assert _memberships(whole) == _EVERY_MEMBERSHIP
    assert (whole.total, whole.total_pending_elevations) == (7, 1)
    named = await _users(None, namespace="vault")
    assert _memberships(named) == _IN_VAULT
    assert named.total == 5
    assert noted == []


# Who reads as a person, as a service account, or as neither, by the evidence each leaves:
# ann's contact email, pat's provisioned namespace, gil's audit row as a person; the
# service-account form of `sa:bot`. ivy was granted before any call, and the `process:` row
# of ci-bot is a token's claim, not the subject's form: neither shows which it is.
# `everyone` and `group:eng` are a collection's grant principals, no one's account, and
# `platform:sa:operator` an operator of the deployment's platform grant, as is
# `Platform:sa:legacy`, a row granted before the form was reserved.
_KINDS_ROWS = (
    ddl("namespaces"),
    ddl("namespace_grants"),
    ddl("sso_links"),
    ddl("person_aliases"),
    ddl("audit_log"),
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, classification,"
    " active, created_at, updated_at) VALUES"
    " ('o', 'ann', 'ann', 'ann@example.com', 'standard', 1, now(), now()),"
    " ('o', 'personal-pat', 'pat', '', 'standard', 1, now(), now())",
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by,"
    " pending_role, version) VALUES"
    " ('o', 'ann', 'ci-bot', 'writer', 'active', 'ann', NULL, 1),"
    " ('o', 'ann', 'everyone', 'viewer', 'active', 'ann', NULL, 1),"
    " ('o', 'ann', 'group:eng', 'viewer', 'active', 'ann', NULL, 1),"
    " ('o', 'ann', 'gil', 'writer', 'active', 'ann', NULL, 1),"
    " ('o', 'ann', 'ivy', 'viewer', 'active', 'ann', NULL, 1),"
    " ('o', 'ann', 'platform:sa:operator', 'viewer', 'active', 'ann', NULL, 1),"
    " ('o', 'ann', 'Platform:sa:legacy', 'viewer', 'active', 'ann', NULL, 1),"
    " ('o', 'ann', 'sa:bot', 'writer', 'active', 'ann', NULL, 1)",
    "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id) VALUES"
    " ('memory.set', 'o', 'ann', 'human:gil', '{}', 'r1'),"
    " ('memory.set', 'o', 'ann', 'process:ci-bot', '{}', 'r2')",
)


@needs_clickhouse
async def test_an_account_is_a_person_or_a_service_account_only_by_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a person granted before their first call (no provisioned namespace, no
    email, no password) is left out of the listing of people or called a service account,
    or when a service account's subject, a collection's grant principal or an operator's
    platform grant is listed without `include_service_accounts`."""
    client = LocalCH(*_KINDS_ROWS)
    monkeypatch.setattr(admin_users, "get_client", lambda: client)
    monkeypatch.setattr("server.core.ch.get_client", lambda: LocalCH(*_KINDS_ROWS))
    nc.reset()
    boss = _caller("boss", "*")
    try:
        everyone = await _users(boss)
        people = await _users(boss, include_service_accounts=False)
    finally:
        nc.reset()
    assert {u.subject: u.is_service_account for u in everyone.users} == {
        "ann": False,
        "ci-bot": None,
        "everyone": None,
        "gil": False,
        "group:eng": None,
        "ivy": None,
        "pat": False,
        "Platform:sa:legacy": None,
        "platform:sa:operator": None,
        "sa:bot": True,
    }
    assert [u.subject for u in people.users] == ["ann", "ci-bot", "gil", "ivy", "pat"]
    assert people.total == 5


async def test_on_postgres_the_listing_of_people_leaves_out_an_operator_in_any_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the Postgres listing without service accounts matches `platform:` in one
    case only, so a row granted before the form was reserved (`Platform:sa:legacy`) lists
    as a person, as the ClickHouse case above checks there."""
    sent: list[str] = []

    async def fetch_rows(sql: str, *_args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return []

    monkeypatch.setattr(admin_users.pg, "fetch_rows", fetch_rows)
    await admin_users._pg_page(
        AdminUsersInput(org="o", include_service_accounts=False), "", [], None
    )
    page, total = sent
    for sql in (page, total):
        assert "NOT starts_with(lower(subject), 'platform:')" in sql


async def test_on_postgres_the_listing_of_a_caller_it_scopes_takes_its_org_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the Postgres listing of a caller the listing scopes (any but the access
    administrator, `_administers_listing`) binds no term of its org scope in the page, the count and the page's rows, each in both
    halves, or binds one for the access administrator's listing, which takes none: a scope
    of the whole org's collections, reserved names and hidden names, and a member's
    namespaces."""
    from server.auth import sharing
    from server.core.naming import NOT_RESERVED_PG

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [{"subject": "eve", "n": 1}] if "count(" not in sql else [{"n": 1}]

    monkeypatch.setattr(admin_users.pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(context, "org_wide_read_hidden", AsyncMock(return_value=["cellar"]))
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-open"]))
    monkeypatch.setattr(context, "rollup_member_namespaces", AsyncMock(return_value=["eve"]))
    scopes = []
    for caller in (_session("*"), _session("eve")):
        context.set_current_auth(caller)
        try:
            scopes.append(await admin_users._account_scope("o"))
        finally:
            context.set_current_auth(None)
    whole, member = scopes
    for scope, terms, bound in (
        (
            whole,
            [
                "(NOT starts_with(namespace, $4::text) OR namespace = ANY($5::text[]))",
                NOT_RESERVED_PG,
                "NOT (namespace = ANY($6::text[]))",
            ],
            ("col-", ["col-open"], ["cellar"]),
        ),
        (member, ["namespace = ANY($4::text[])"], (["eve"],)),
        (None, [], ()),
    ):
        sent.clear()
        await admin_users._pg_page(AdminUsersInput(org="o"), "after", ["vault"], scope)
        (page, page_args), (_count, count_args), (rows, rows_args) = sent
        for sql, _args in sent:
            for term in terms:
                assert sql.count(term) == 2  # the grants and the owners
        n = 4 + len(bound)
        assert f"subject > ${n}" in page and f"LIMIT ${n + 1}" in page
        assert page_args == ("o", ["vault"], "", *bound, "after", 201)
        assert count_args == ("o", ["vault"], "", *bound)
        assert f"subject = ANY(${n}::text[])" in rows
        assert rows_args == ("o", ["vault"], "", *bound, ["eve"])


# eve owns `eve`, whose row holds no contact, and `cellar`, whose row holds her contact
# email and a password (`password`); fay owns `fay` and `personal-fay`, restricted, the
# namespace Loom provisions for a person's token. Each case hides `cellar` from the caller
# one way; the collection case names it `col-cellar`. A row with no password keeps a
# verified email (`VERIFIED_EMAIL_SQL`). eve's audit rows are of `eve`, then of `cellar`.
def _contact_rows(cellar: str, classification: str, password: str = "hash") -> tuple[str, ...]:
    return (
        ddl("namespaces"),
        ddl("namespace_grants"),
        ddl("sso_links"),
        ddl("person_aliases"),
        ddl("audit_log"),
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        " password_hash, classification, active, created_at, updated_at) VALUES"
        " ('o', 'eve', 'eve', '', '', 'standard', 1, now(), now()),"
        f" ('o', '{cellar}', 'eve', 'eve@example.com', '{password}', '{classification}', 1,"
        " now(), now()),"
        " ('o', 'fay', 'fay', '', '', 'standard', 1, now(), now()),"
        " ('o', 'personal-fay', 'fay', '', '', 'restricted', 1, now(), now())",
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject) VALUES"
        " ('2026-09-01 00:00:00', 'memory.get', 'o', 'eve', 'eve', '{}'),"
        f" ('2026-09-05 00:00:00', 'memory.get', 'o', '{cellar}', 'eve', '{{}}')",
    )


# (contact_email, has_password_auth, is_service_account) of eve and fay.
_Contact = tuple[str, bool, bool | None]


async def _listed_users(
    monkeypatch: pytest.MonkeyPatch,
    rows: tuple[str, ...],
    caller: AuthInfo | None,
    revoked: tuple[str, ...] = (),
) -> list[UserSummary]:
    """The users `_answer` lists."""
    return (await _answer(monkeypatch, rows, caller, revoked)).users


async def _answer(
    monkeypatch: pytest.MonkeyPatch,
    rows: tuple[str, ...],
    caller: AuthInfo | None,
    revoked: tuple[str, ...] = (),
    client: LocalCH | None = None,
) -> AdminUsersOutput:
    """admin.users over `rows` as `caller`, whose subject holds no live grant: a row of a
    grant it no longer holds on each of `revoked`, and no other grant row. The handler
    reads through `client` where one is given."""
    from server.core import grant_cache

    monkeypatch.setattr(admin_users, "get_client", lambda: client or LocalCH(*rows))
    monkeypatch.setattr("server.core.ch.get_client", lambda: LocalCH(*rows))
    install_grant_map(monkeypatch, {})
    if revoked:

        async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
            return grant_cache.GrantMap(ranks=dict.fromkeys(revoked, 0))

        monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    monkeypatch.setattr(settings, "restricted_serve", True)
    nc.reset()
    try:
        return await _users(caller)
    finally:
        nc.reset()


async def _contacts_listed(
    monkeypatch: pytest.MonkeyPatch,
    rows: tuple[str, ...],
    caller: AuthInfo | None,
    revoked: tuple[str, ...] = (),
) -> dict[str, _Contact]:
    users = await _listed_users(monkeypatch, rows, caller, revoked)
    return {u.subject: (u.contact_email, u.has_password_auth, u.is_service_account) for u in users}


@needs_clickhouse
@pytest.mark.parametrize("how", ["restricted", "labelled", "collection", "repository"])
async def test_a_contact_on_a_namespace_row_the_caller_may_not_read_is_not_answered(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when an account's contact email, its password flag or the evidence of a person
    is read from the row of a namespace the caller may not read: a restricted one the gate
    refuses it, one whose default label it does not hold, a collection it cannot read or a
    repository its reach does not cover. eve and fay then show no evidence either way."""
    from server.auth import namespace_labels, sharing

    cellar = "col-cellar" if how == "collection" else "cellar"
    rows = _contact_rows(cellar, "restricted" if how == "restricted" else "standard")
    if how == "labelled":

        async def labelled(auth: Any, org: str, among: Any = None) -> list[str]:
            return [cellar]

        monkeypatch.setattr(namespace_labels, "hidden_names", labelled)
    if how == "collection":
        monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    if how == "repository":
        monkeypatch.setattr(context, "repositories_hidden", AsyncMock(return_value=[cellar]))
    listed = await _contacts_listed(monkeypatch, rows, _caller("boss", "*"))
    assert listed == {"eve": ("", False, None), "fay": ("", False, None)}


@needs_clickhouse
async def test_a_verified_email_only_a_row_the_caller_may_not_read_holds_marks_no_platform_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `is_platform_admin` is read from a verified email that only the row of a
    namespace the caller may not read holds: eve, whom the platform-admin list names by
    that email, is marked although `cellar` is restricted and the gate refuses it the
    caller. With auth off the row is read and marks her."""
    listed = {"eve@example.com"}
    monkeypatch.setattr(type(settings), "platform_admins_set", property(lambda _s: listed))
    rows = _contact_rows("cellar", "restricted", password="")
    for caller, marked in ((None, True), (_caller("boss", "*"), False)):
        users = await _listed_users(monkeypatch, rows, caller)
        assert {u.subject: u.is_platform_admin for u in users} == {"eve": marked, "fay": False}


@needs_clickhouse
async def test_a_claim_capped_at_a_revoked_grant_gives_no_contact_and_no_last_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a token that also names `cellar`, where its subject's grant was revoked,
    is listed a membership of `cellar` or reads eve's contact, password flag or last
    activity from it although the gate refuses it there, as an org-wide `audit.list` by it
    hides `cellar` (`every_namespace_scope`): an org admin's `*` token of a third-party
    client's session, which reads the org whole by its claim and holds no org admin's
    reach, so no access administration. eve is listed her row on `eve` alone, gus, whose
    one membership is a grant on `cellar`, is not listed or counted, and the evidence
    pack's read of every actor answers only `eve`'s row. An org admin's own token that
    names `cellar` alone is its access administrator: it is listed `cellar`'s members and
    reads its rows, as its reach, which no grant caps, admits it there, and `audit.list`
    reads it."""
    monkeypatch.setattr(context, "repositories_hidden", AsyncMock(return_value=[]))
    rows = (
        *_contact_rows("cellar", "standard"),
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_by, version)"
        " VALUES ('o', 'cellar', 'gus', 'viewer', 'boss', 1)",
    )
    session = AuthInfo(
        subject="boss",
        org="o",
        namespaces=("*", "cellar"),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
        session_id="s1",
    )
    assert context.reads_every_namespace(session, "o") and not authz.org_reach(session, "o")
    out = await _answer(monkeypatch, rows, session, revoked=("cellar",))
    assert _memberships(out) == {
        "eve": [("eve", "admin", True, None)],
        "fay": [("fay", "admin", True, None)],
    }
    assert out.total == 2
    assert {u.subject: (u.contact_email, u.has_password_auth) for u in out.users} == {
        "eve": ("", False),
        "fay": ("", False),
    }
    assert {u.subject: str(u.last_active)[:10] for u in out.users if u.last_active} == {
        "eve": "2026-09-01"
    }
    context.set_current_auth(session)
    try:
        found = await admin_users.last_active_by_subject("o")
    finally:
        context.set_current_auth(None)
    assert {s: str(at)[:10] for s, at in (found or {}).items()} == {"eve": "2026-09-01"}
    minted = _caller("boss", "cellar")
    out = await _answer(monkeypatch, rows, minted, revoked=("cellar",))
    assert _memberships(out)["gus"] == [("cellar", "viewer", False, None)]
    assert ("cellar", "admin", True, None) in _memberships(out)["eve"]
    assert out.total == 3
    assert {u.subject: str(u.last_active)[:10] for u in out.users if u.last_active} == {
        "eve": "2026-09-05"
    }
    assert {u.subject: u.contact_email for u in out.users}["eve"] == "eve@example.com"


@needs_clickhouse
async def test_collections_that_cannot_be_told_withhold_every_contact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the contacts are read although the collections the caller reads could not
    be, where a row of a collection it cannot read could give them: every account's
    contact, password flag and evidence of a person is withheld with its last activity, and
    `degraded` names both."""
    from server.auth import sharing
    from server.auth.namespace_labels import LabelStateUnavailable

    async def unread(auth: Any, org: str) -> list[str]:
        raise LabelStateUnavailable()

    monkeypatch.setattr(sharing, "readable", unread)
    with degradations.scoped():
        listed = await _contacts_listed(
            monkeypatch, _contact_rows("cellar", "standard"), _caller("boss", "*")
        )
        notes = degradations.current()
    assert listed == {"eve": ("", False, None), "fay": ("", False, None)}
    assert [n.split(" (")[0] for n in notes] == [
        "identity: last_active_unread",
        "identity: contacts_unread",
    ]


@needs_clickhouse
async def test_with_no_caller_every_row_of_an_account_is_its_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With auth off nothing is hidden: eve's contact and password come from `cellar`, and
    fay's provisioned namespace shows she is a person."""
    listed = await _contacts_listed(monkeypatch, _contact_rows("cellar", "restricted"), None)
    assert listed == {"eve": ("eve@example.com", True, False), "fay": ("", False, False)}


async def test_on_postgres_the_contacts_read_no_row_the_caller_may_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the Postgres read of the contacts binds no term for the namespaces the
    caller may not read: for a caller that reads the org whole, the collections it reads,
    the reserved names and the names it is hidden; for any other, the namespaces it reads."""
    from server.auth import sharing
    from server.core.naming import NOT_RESERVED_PG

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(admin_users.pg, "enabled", lambda: True)
    monkeypatch.setattr(admin_users.pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr(
        context, "org_wide_read_hidden", AsyncMock(return_value=["cellar", "vault"])
    )
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=["col-open"]))
    monkeypatch.setattr(context, "rollup_member_namespaces", AsyncMock(return_value=["eve"]))
    for caller in (_caller("boss", "*"), _session("eve")):
        context.set_current_auth(caller)
        try:
            scope = await admin_users._account_scope("o")
        finally:
            context.set_current_auth(None)
        await admin_users._contacts(None, "o", ["eve"], scope)  # type: ignore[arg-type]
    [(every, every_args), (member, member_args)] = sent
    assert "(NOT starts_with(namespace, $4::text) OR namespace = ANY($5::text[]))" in every
    assert NOT_RESERVED_PG in every
    assert "NOT (namespace = ANY($6::text[]))" in every
    assert every_args[3:] == ("col-", ["col-open"], ["cellar", "vault"])
    assert "namespace = ANY($4::text[])" in member
    assert member_args[3:] == (["eve"],)


def _session(*namespaces: str) -> AuthInfo:
    """An org admin's token for a third-party client's session, whose claim names
    `namespaces` and no `*`: no org admin's reach, so it reads as a member does."""
    return AuthInfo(
        subject="boss",
        org="o",
        namespaces=namespaces,
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
        session_id="s1",
    )


def _child(*namespaces: str) -> AuthInfo:
    """A child token of an org admin, made from another token, whose claim names
    `namespaces`: no org admin's reach, so it reads as a member does."""
    return AuthInfo(
        subject="boss",
        org="o",
        namespaces=namespaces,
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
        parents=("t1",),
    )


@needs_clickhouse
@pytest.mark.parametrize("token", [_session, _child], ids=["session", "child"])
async def test_an_org_admin_token_that_reads_as_a_member_is_listed_nothing_outside(
    monkeypatch: pytest.MonkeyPatch, token: Any
) -> None:
    """Fails when an org admin's token that reads the org as a member does, one whose claim
    names `eve` alone and holds no org admin's reach (a third-party client's session, or a
    child token), is listed a membership of a namespace its `audit.list` does not read, or
    reads eve's contact, password flag or last activity from `cellar`, a standard one: the
    listing holds only eve's owner row on `eve`, and neither fay, whose every membership is
    outside, nor eve's row on `cellar`; `total` counts eve alone. The op gate admits such a
    token, and the evidence pack's read of every actor answers only what `eve`'s rows
    give."""
    from server.auth.authz import gate_flags
    from server.code.app.member_writes import authorize_op

    rows = _contact_rows("cellar", "standard")
    caller = token("eve")
    assert not context.reads_every_namespace(caller, "o")
    await authorize_op(
        caller, admin_users_op, org="o", namespace=None, **gate_flags(admin_users_op)
    )
    out = await _answer(monkeypatch, rows, caller)
    assert _memberships(out) == {"eve": [("eve", "admin", True, None)]}
    assert out.total == 1
    assert [(u.contact_email, u.has_password_auth) for u in out.users] == [("", False)]
    assert [str(u.last_active)[:10] for u in out.users] == ["2026-09-01"]
    context.set_current_auth(caller)
    try:
        found = await admin_users.last_active_by_subject("o")
    finally:
        context.set_current_auth(None)
    assert {s: str(at)[:10] for s, at in (found or {}).items()} == {"eve": "2026-09-01"}


@needs_clickhouse
async def test_a_grant_read_that_fails_in_the_scope_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read of the caller's grants, which leaves a restricted namespace
    out of its scope without marking the request (a cut), is answered as a narrower scope:
    a person's own sign-in with a `*` claim, whose live grant decides each restricted
    namespace, finds its grant map unread. The listing's own filter hides `cellar` and
    `personal-fay` and goes on, then `admin.users` and the evidence pack's read of every
    actor answer 503 before any statement is sent."""
    from server.auth import sharing
    from server.core import grant_cache
    from server.core.errors import BackendUnavailableError

    rows = _contact_rows("cellar", "restricted")
    sent: list[str] = []

    class _Listing(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    async def unread(org: str, subject: str) -> grant_cache.GrantMap:
        raise BackendUnavailableError("the grant map could not be read")

    monkeypatch.setattr(admin_users, "get_client", lambda: _Listing(*rows))
    monkeypatch.setattr("server.core.ch.get_client", lambda: LocalCH(*rows))
    monkeypatch.setattr(grant_cache, "grant_map", unread)
    # The org holds no collection, so the failed map is the restricted gate's alone.
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    monkeypatch.setattr(context, "repositories_hidden", AsyncMock(return_value=[]))
    monkeypatch.setattr(settings, "restricted_serve", True)
    caller = _session("*")
    assert caller.own_sign_in and context.reads_every_namespace(caller, "o")
    nc.reset()
    context.set_current_auth(caller)
    try:
        request_work.begin()
        with pytest.raises(BackendUnavailableError) as refused:
            await admin_users.handle_admin_users(AdminUsersInput(org="o"))
        assert refused.value.status_code == 503
        assert sent == []
        request_work.begin()
        with pytest.raises(BackendUnavailableError) as refused:
            await admin_users.last_active_by_subject("o")
        assert refused.value.status_code == 503
    finally:
        context.set_current_auth(None)
        nc.reset()


@needs_clickhouse
async def test_under_a_narrowed_audience_the_listing_keeps_to_what_the_audience_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller that reads the org whole, under an audience that reads `eve`
    alone, is listed a membership of another namespace: under a narrowed audience no
    caller's listing is the access administrator's, so it takes the org scope, which keeps
    to the audience's namespaces (`OrgScopeFilter.audience`). A member, whose claim names
    `eve` and `fay`, is listed `eve` alone too: its scope is the gate's under the audience."""
    from server.auth import reach

    group = reach.Reach(org="o", audience=reach.Audience("group", name="g", sent="group:g"))

    async def audience_namespaces(org: str, of: reach.Audience) -> frozenset[str]:
        assert (org, of) == ("o", group.audience)
        return frozenset({"eve"})

    monkeypatch.setattr(reach, "audience_namespaces", audience_namespaces)
    monkeypatch.setattr(context, "repositories_hidden", AsyncMock(return_value=[]))
    for caller in (_caller("boss", "*"), _session("eve", "fay")):
        with reach.bound(group):
            out = await _answer(monkeypatch, _contact_rows("cellar", "standard"), caller)
        assert _memberships(out) == {"eve": [("eve", "admin", True, None)]}
        assert out.total == 1


class _PgHead:
    """`server.core.pg` as the handler reads it on the Postgres head, each statement kept
    and none answered; the classification and the scope are read as on ClickHouse."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def enabled(self) -> bool:
        return True

    async def fetch_rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
        return []

    def __getattr__(self, name: str) -> Any:
        return getattr(pg, name)


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("caller", ["claim_revoked", "audience_reads_none"])
async def test_a_caller_whose_scope_admits_no_namespace_is_listed_no_one(
    monkeypatch: pytest.MonkeyPatch, authority: str, caller: str
) -> None:
    """Fails when a caller the listing scopes, whose org scope admits no namespace though
    no read failed, is listed a membership, counted in `total`, or sends a statement of
    the listing: a session whose claim names `cellar` alone, where its grant was revoked,
    and an org admin's own token under an audience that reads no namespace of the org.
    Such a scope holds no term, so on ClickHouse the listing would keep to nothing but the
    names every listing leaves out, and on the Postgres head its terms cannot be
    rendered."""
    from server.auth import reach

    async def audience_namespaces(org: str, of: reach.Audience) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(reach, "audience_namespaces", audience_namespaces)
    monkeypatch.setattr(context, "repositories_hidden", AsyncMock(return_value=[]))
    head = _PgHead()
    if authority == "postgres":
        monkeypatch.setattr(admin_users, "pg", head)
    rows = _contact_rows("cellar", "standard")
    client = _Recording(*rows)
    revoked: tuple[str, ...] = ()
    bound: reach.Reach | None = None
    if caller == "claim_revoked":
        token, revoked = _session("cellar"), ("cellar",)
    else:
        group = reach.Audience("group", name="g", sent="group:g")
        token, bound = _caller("boss", "*"), reach.Reach(org="o", audience=group)
    with reach.bound(bound) if bound else contextlib.nullcontext():
        out = await _answer(monkeypatch, rows, token, revoked, client)
        context.set_current_auth(token)
        try:
            scope = await admin_users._account_scope("o")
        finally:
            context.set_current_auth(None)
    assert not scope.accessible
    assert (out.users, out.total) == ([], 0)
    assert client.sent == [] and head.sent == []


@needs_clickhouse
async def test_a_member_whose_collections_cannot_be_read_is_answered_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller that reads the org as a member does is listed while the
    namespaces it reads cannot be told (its collections unread): its listing keeps to
    them, so it answers 503 rather than a listing of the org, and the evidence pack's read
    of every actor refuses the same way rather than withholding the last activity."""
    from server.auth import sharing
    from server.auth.namespace_labels import LabelStateUnavailable

    monkeypatch.setattr(sharing, "readable", AsyncMock(side_effect=LabelStateUnavailable()))
    with pytest.raises(LabelStateUnavailable):
        await _answer(monkeypatch, _contact_rows("cellar", "standard"), _session("eve"))
    context.set_current_auth(_session("eve"))
    try:
        with pytest.raises(LabelStateUnavailable):
            await admin_users.last_active_by_subject("o")
    finally:
        context.set_current_auth(None)
