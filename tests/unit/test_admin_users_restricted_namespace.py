"""admin.users and a restricted namespace, on clickhouse-local against the real tables.

The listing leaves out every membership of a restricted namespace the caller may not
read: its grants, its pending requests and its owner row, in the page and in `total`. A
call that names one is answered as a call that names a namespace with no members. A
caller who may read it lists its members, and naming it leaves one
`namespace.restricted_access` audit row."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import authz, context, fail_closed
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.identity.api.models_admin_users import AdminUsersInput, AdminUsersOutput
from server.identity.app import admin_users
from server.identity.app import namespace_classification as nc
from server.operations.base import Role
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# ann, boss, dan and vic each own a standard namespace of their name. `vault` is
# restricted and owned by vic; dan (asking for admin), ann and a service account hold
# grants on it, and the service account holds no other membership.
_ROWS = (
    ddl("namespaces"),
    ddl("namespace_grants"),
    ddl("sso_links"),
    ddl("audit_log"),
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email, classification,"
    " active, created_at, updated_at) VALUES"
    " ('o', 'ann', 'ann', 'ann@example.com', 'standard', 1, now(), now()),"
    " ('o', 'boss', 'boss', 'boss@example.com', 'standard', 1, now(), now()),"
    " ('o', 'dan', 'dan', 'dan@example.com', 'standard', 1, now(), now()),"
    " ('o', 'vic', 'vic', 'vic@example.com', 'standard', 1, now(), now()),"
    " ('o', 'vault', 'vic', '', 'restricted', 1, now(), now())",
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by,"
    " pending_role, version) VALUES"
    " ('o', 'vault', 'dan', 'writer', 'active', 'vic', 'admin', 1),"
    " ('o', 'vault', 'ann', 'viewer', 'active', 'vic', NULL, 1),"
    " ('o', 'vault', 'sa:vault-bot', 'writer', 'active', 'vic', NULL, 1),"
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
    "dan": [("vault", "writer", False, "admin")],
    "sa:vault-bot": [("vault", "writer", False, None)],
    "vic": [("vault", "admin", True, None)],
}
_EVERY_MEMBERSHIP = {
    subject: sorted(_OUTSIDE_VAULT.get(subject, []) + _IN_VAULT.get(subject, []))
    for subject in sorted({*_OUTSIDE_VAULT, *_IN_VAULT})
}


class _Recording(LocalCH):
    """LocalCH that keeps the text of each statement it is sent."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append(sql)
        return await super().query_all(sql, params, **kw)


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
    monkeypatch.setattr(settings, "restricted_serve", True)
    nc.reset()
    yield client
    nc.reset()


@pytest.fixture
def noted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """(namespace, op, transport) of each restricted-access audit row emitted."""
    rows: list[tuple[str, str, str]] = []

    async def _emit(event_type: str, **kw: Any) -> str:
        assert event_type == "namespace.restricted_access"
        rows.append((kw["namespace"], kw["subject"]["op"], kw["subject"]["transport"]))
        return "hash"

    monkeypatch.setattr("server.observability.audit.emit", _emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    return rows


def _caller(subject: str, *namespaces: str, role: Role = Role.ORG_ADMIN) -> AuthInfo:
    return AuthInfo(
        subject=subject, org="o", namespaces=namespaces, roles=(role,), is_service_account=False
    )


async def _users(caller: AuthInfo | None, **kw: Any) -> AdminUsersOutput:
    """admin.users as `caller`, service accounts included."""
    context.set_current_auth(caller)
    try:
        return await admin_users.handle_admin_users(
            AdminUsersInput(org="o", include_service_accounts=True, **kw)
        )
    finally:
        context.set_current_auth(None)


def _memberships(out: AdminUsersOutput) -> dict[str, list[tuple[str, str, bool, str | None]]]:
    return {
        u.subject: [(g.namespace, g.role, g.is_owner, g.pending_role) for g in u.grants]
        for u in out.users
    }


_NO_MEMBERS = AdminUsersOutput(users=[], total=0, platform_admins_configured=[]).model_dump()


@needs_clickhouse
@pytest.mark.parametrize(
    "role", [Role.ORG_ADMIN, Role.PLATFORM_ADMIN], ids=["org-admin", "platform-admin"]
)
async def test_a_restricted_namespace_the_caller_may_not_read_is_left_out(
    handler_client: _Recording, role: Role
) -> None:
    """A `*` claim does not name `vault`, so the restricted gate refuses it at viewer: no
    grant, pending request or owner row of `vault` is listed, and the service account
    whose only membership is there is on no page and not in `total`."""
    boss = _caller("boss", "*", role=role)
    out = await _users(boss)
    assert _memberships(out) == _OUTSIDE_VAULT
    assert (out.total, out.total_pending_elevations) == (4, 0)

    pages, cursor = [], None
    while True:
        page = await _users(boss, limit=2, cursor=cursor)
        pages.append([u.subject for u in page.users])
        assert page.total == 4
        cursor = page.next_cursor
        if cursor is None:
            break
    assert pages == [["ann", "boss"], ["dan", "vic"]]


@needs_clickhouse
async def test_naming_it_answers_as_a_namespace_with_no_members(
    handler_client: _Recording,
) -> None:
    """The answer for `vault` equals the answer for a name the org does not hold, field
    by field, and the handler sends the same statements for both."""
    boss = _caller("boss", "*")
    answers, sent = [], []
    for name in ("vault", "nosuch"):
        handler_client.sent.clear()
        answers.append((await _users(boss, namespace=name)).model_dump())
        sent.append(list(handler_client.sent))
    assert answers == [_NO_MEMBERS, _NO_MEMBERS]
    assert sent[0] == sent[1]
    assert len(sent[0]) == 2  # the subject read and the count; no page, so nothing else


@needs_clickhouse
async def test_a_caller_who_may_read_it_lists_its_members_and_leaves_the_access_row(
    handler_client: _Recording, noted: list[tuple[str, str, str]]
) -> None:
    """ann's token names `vault` and she holds a direct grant on it: naming it lists its
    members and writes one access row; a call that names no namespace, or a standard
    one, lists what she may read and writes none."""
    ann = _caller("ann", "ann", "vault")
    named = await _users(ann, namespace="vault")
    assert _memberships(named) == _IN_VAULT
    assert (named.total, named.total_pending_elevations) == (4, 1)
    assert noted == [("vault", "admin.users", "op")]

    whole = await _users(ann)
    assert _memberships(whole) == _EVERY_MEMBERSHIP
    assert (whole.total, whole.total_pending_elevations) == (5, 1)
    home = await _users(ann, namespace="ann")
    assert _memberships(home) == {
        "ann": [("ann", "admin", True, None)],
        "dan": [("ann", "viewer", False, None)],
    }
    assert noted == [("vault", "admin.users", "op")]


@needs_clickhouse
async def test_a_caller_who_may_not_read_it_leaves_no_access_row_when_it_names_it(
    handler_client: _Recording, noted: list[tuple[str, str, str]]
) -> None:
    await _users(_caller("boss", "*"), namespace="vault")
    assert noted == []


def test_an_unread_classification_lists_no_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the restricted set unreadable the answer holds no user and no statement is
    sent; the request is the server's. The platform-admin list comes from the settings
    and is answered as for any call."""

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

    async def _answer() -> tuple[AdminUsersOutput, bool]:
        request_work.begin()
        out = await _users(_caller("boss", "*", role=Role.PLATFORM_ADMIN))
        return out, fail_closed.answered_unverified()

    out, the_servers = asyncio.run(_answer())
    assert out.model_dump() == {**_NO_MEMBERS, "platform_admins_configured": ["root@example.com"]}
    assert the_servers is True


@needs_clickhouse
async def test_with_no_caller_nothing_is_left_out_and_no_access_row_is_written(
    handler_client: _Recording, noted: list[tuple[str, str, str]]
) -> None:
    """With auth off the listing holds `vault` under its four subjects, a call that names
    it lists them, and neither writes an access row."""
    whole = await _users(None)
    assert _memberships(whole) == _EVERY_MEMBERSHIP
    assert (whole.total, whole.total_pending_elevations) == (5, 1)
    named = await _users(None, namespace="vault")
    assert _memberships(named) == _IN_VAULT
    assert named.total == 4
    assert noted == []
