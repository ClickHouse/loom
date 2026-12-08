"""One org-level call answers "what can I approve"."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

import server.identity.app.grants as grants_mod
from server.auth.authz import row_in_scope as _REAL_ROW_IN_SCOPE
from server.auth.jwt import AuthInfo
from server.identity.domain.grants import PendingGrant
from server.identity.store import grants as grants_repo
from server.operations.base import Role

ORG = "clickhouse"


@pytest.mark.asyncio
async def test_pending_for_me_reads_one_query_scoped_by_the_callers_aliases(monkeypatch) -> None:
    import server.auth.aliases as aliases
    import server.auth.context as ctx
    from server.identity.api.models_grants import GrantsPendingForMeInput

    calls: list[tuple[str, list[str], int]] = []

    async def _pending(org: str, subjects: list[str], *, limit: int = 500, ch: Any = None):
        calls.append((org, subjects, limit))
        rows = [
            {
                "namespace": "code-private",
                "kind": "code",
                "subject": "bob",
                "role": "viewer",
                "status": "pending",
                "pending_role": None,
                "pending_since": datetime(2026, 9, 18, 12),
                "granted_at": datetime(2026, 9, 18, 12),
            },
            {
                "namespace": "team",
                "kind": "memory",
                "subject": "carol",
                "role": "viewer",
                "status": "active",
                "pending_role": "writer",
                "pending_since": None,
                "granted_at": datetime(2026, 9, 18, 11),
            },
        ]
        return [PendingGrant.from_row(r) for r in rows]

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject, subject + "@x"]

    monkeypatch.setattr(grants_repo, "pending_for_admins", _pending)
    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    monkeypatch.setattr(
        ctx,
        "current_auth",
        lambda: AuthInfo(
            subject="alice",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        ),
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert calls == [(ORG, ["alice", "alice@x"], 500)]
    rows = {r.namespace: r for r in out.rows}
    # a join request: role IS the request
    assert (
        rows["code-private"].requested_role == "viewer"
        and rows["code-private"].current_role == "viewer"
    )
    assert rows["code-private"].kind == "code"
    # an elevation request on an existing grant
    assert rows["team"].requested_role == "writer" and rows["team"].current_role == "viewer"
    # no pending_since → falls back to granted_at so the bell can sort
    assert rows["team"].pending_since == datetime(2026, 9, 18, 11)


def _request(namespace: str, subject: str, at: datetime) -> PendingGrant:
    return PendingGrant.from_row(
        {
            "namespace": namespace,
            "kind": "memory",
            "subject": subject,
            "role": "writer",
            "status": "pending",
            "pending_role": None,
            "pending_since": at,
            "granted_at": at,
        }
    )


def _wire_queues(
    monkeypatch: pytest.MonkeyPatch,
    auth: AuthInfo,
    *,
    unowned: list[PendingGrant],
    admitted: set[str],
    windows: list[int] | None = None,
) -> list[tuple[str, str, Role]]:
    """The caller's own admin queue holds one request on `team`; `unowned` are the
    requests on namespaces with no admin; the gate admits the caller as admin on
    `admitted`. Returns the gate checks made; `windows` gets the offset of each read."""
    import server.auth.aliases as aliases
    import server.auth.authz as authz
    import server.auth.context as ctx

    checked: list[tuple[str, str, Role]] = []
    windows = windows if windows is not None else []

    async def _pending(org: str, subjects: list[str], *, limit: int = 500, ch: Any = None):
        return [_request("team", "carol", datetime(2026, 9, 18, 11))]

    async def _unowned(
        org: str, subjects: list[str], *, limit: int = 500, offset: int = 0, ch: Any = None
    ):
        assert subjects == [auth.subject]
        windows.append(offset)
        return unowned[offset : offset + limit]

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject]

    async def _in_scope(org: str, namespace: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        checked.append((org, namespace, role))
        return namespace in admitted

    monkeypatch.setattr(grants_repo, "pending_for_admins", _pending)
    monkeypatch.setattr(grants_repo, "pending_without_admin", _unowned)
    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    monkeypatch.setattr(authz, "row_in_scope", _in_scope)
    monkeypatch.setattr(ctx, "current_auth", lambda: auth)
    return checked


def _org_admin(**kw: Any) -> AuthInfo:
    return AuthInfo(
        **{
            "subject": "boss",
            "org": ORG,
            "namespaces": ("*",),
            "roles": (Role.ORG_ADMIN,),
            "is_service_account": False,
            **kw,
        }
    )


@pytest.mark.asyncio
async def test_an_org_admin_is_shown_the_requests_on_a_namespace_with_no_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request on a namespace no one administers waits on the org's admins: each one the
    gate admits as an admin of that namespace, where `grants.approve` will take their
    decision. A namespace the gate refuses them (a restricted one) is not listed."""
    from server.identity.api.models_grants import GrantsPendingForMeInput

    checked = _wire_queues(
        monkeypatch,
        _org_admin(),
        unowned=[
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
            _request("hidden", "dan", datetime(2026, 9, 18, 13)),
            _request("orphan", "eve", datetime(2026, 9, 18, 10)),
        ],
        admitted={"orphan"},
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject, r.has_admin) for r in out.rows] == [
        ("orphan", "bob", False),
        ("team", "carol", True),
        ("orphan", "eve", False),
    ]
    # One gate check per namespace, at the role grants.approve needs.
    assert sorted(checked) == [(ORG, "hidden", Role.ADMIN), (ORG, "orphan", Role.ADMIN)]

    limited = await grants_mod.handle_grants_pending_for_me(
        GrantsPendingForMeInput(org=ORG, limit=2)
    )
    assert [r.subject for r in limited.rows] == ["bob", "carol"]


@pytest.mark.asyncio
async def test_the_gate_keeps_a_restricted_namespace_with_no_admin_off_an_org_admins_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No org authority reaches a restricted namespace, so the real gate leaves its request
    off the list: to an org admin who may not know the name, it would confirm it."""
    import server.auth.authz as authz
    import server.identity.app.namespace_classification as nc
    from server.identity.api.models_grants import GrantsPendingForMeInput

    async def _no_grant(*_: Any) -> None:
        return None

    async def _not_code(*_: Any) -> bool:
        return False

    _wire_queues(
        monkeypatch,
        _org_admin(),
        unowned=[
            _request("secret", "dan", datetime(2026, 9, 18, 13)),
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
        ],
        admitted=set(),
    )
    monkeypatch.setattr(authz, "row_in_scope", _REAL_ROW_IN_SCOPE)
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _not_code)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({"secret"}))
    try:
        out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    finally:
        nc.reset()
    assert [(r.namespace, r.has_admin) for r in out.rows] == [
        ("orphan", False),
        ("team", True),
    ]


@pytest.mark.asyncio
async def test_refused_rows_filling_the_first_window_do_not_hide_older_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate runs after the read, so a first window of refused rows is followed by the
    next one until `limit` rows pass, each namespace checked once."""
    from server.identity.api.models_grants import GrantsPendingForMeInput

    windows: list[int] = []
    checked = _wire_queues(
        monkeypatch,
        _org_admin(),
        unowned=[
            _request("hidden", "dan", datetime(2026, 9, 18, 14)),
            _request("hidden", "fay", datetime(2026, 9, 18, 13)),
            _request("hidden", "gus", datetime(2026, 9, 18, 12, 30)),
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
            _request("orphan", "eve", datetime(2026, 9, 18, 10)),
        ],
        admitted={"orphan"},
        windows=windows,
    )
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG, limit=2))
    assert [(r.namespace, r.subject) for r in out.rows] == [("orphan", "bob"), ("team", "carol")]
    # Three refused rows fill the first window and half the second.
    assert windows == [0, 2, 4]
    assert sorted(checked) == [(ORG, "hidden", Role.ADMIN), (ORG, "orphan", Role.ADMIN)]


@pytest.mark.asyncio
async def test_a_platform_admin_is_shown_the_requests_but_not_a_repositorys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform admin passes `org_admin` in any org, and the real gate admits them as an
    admin of any namespace of it but a repository, which their authority does not
    administer: a repository's request stays off their list."""
    import server.auth.authz as authz
    from server.auth.directory import directory
    from server.identity.api.models_grants import GrantsPendingForMeInput

    async def _no_grant(*_: Any) -> None:
        return None

    async def _not_code(*_: Any) -> bool:
        return False

    async def _is_repository(org: str, namespace: str) -> bool:
        return namespace == "repo"

    _wire_queues(
        monkeypatch,
        AuthInfo(
            subject="ops",
            org="home",
            namespaces=("*",),
            roles=(Role.PLATFORM_ADMIN,),
            is_service_account=False,
        ),
        unowned=[
            _request("repo", "dan", datetime(2026, 9, 18, 13)),
            _request("orphan", "bob", datetime(2026, 9, 18, 12)),
        ],
        admitted=set(),
    )
    monkeypatch.setattr(authz, "row_in_scope", _REAL_ROW_IN_SCOPE)
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _not_code)
    monkeypatch.setattr(directory(), "is_repository", _is_repository)
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject, r.has_admin) for r in out.rows] == [
        ("orphan", "bob", False),
        ("team", "carol", True),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth",
    [
        # A namespace admin everywhere by claim is not an org admin.
        AuthInfo(
            subject="boss",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        ),
        # A scoped token carries no org authority, whatever its flat roles.
        _org_admin(ns_roles=(("team", "admin"),)),
    ],
)
async def test_anyone_else_reads_only_the_namespaces_they_administer(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo
) -> None:
    from server.identity.api.models_grants import GrantsPendingForMeInput

    async def _unread(*_: Any, **__: Any) -> list[PendingGrant]:
        raise AssertionError("only an org admin reads the namespaces with no admin")

    _wire_queues(monkeypatch, auth, unowned=[], admitted=set())
    monkeypatch.setattr(grants_repo, "pending_without_admin", _unread)
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [(r.namespace, r.subject, r.has_admin) for r in out.rows] == [("team", "carol", True)]


@pytest.mark.asyncio
async def test_pending_for_me_without_a_principal_is_empty(monkeypatch) -> None:
    import server.auth.context as ctx
    from server.identity.api.models_grants import GrantsPendingForMeInput

    monkeypatch.setattr(ctx, "current_auth", lambda: None)
    out = await grants_mod.handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert out.rows == []


def test_the_op_is_registered_org_level_and_not_listed_on_the_curated_toolsets() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import op_toolsets

    op = OPERATIONS_BY_NAME["grants.pending_for_me"]
    assert op.required_role == Role.VIEWER and op.idempotent
    # by-name only: the 14,000-token listing ceiling is untouched
    assert not ({"core", "coding", "atomic"} & set(op_toolsets("grants.pending_for_me")))
